#!/usr/bin/env python
"""Adjudication workflow for external-corpus findings.

`validate_external.py` buckets findings into categories, but its largest bucket
is `ambiguous/needs-review`: no predicate claimed those findings, so they are
*unclassified*, not verified-correct. This script turns that bucket into
labeled, reproducible evidence through a human review loop:

    export -> review -> label -> merge -> report

* ``export``  run (or consume) the external harness JSON, dedupe findings by
  identity, sort deterministically, and write a JSONL review queue with counts
  per rule. It never assigns a label.
* ``triage``  propose ``ambiguous`` for findings whose disposition is provable
  from existing evidence (a support status that says the check was incomplete,
  or a per-file cross-file reference). Proposals are written to their own file,
  never to the canonical labels, and are never ``genuine``/``defect``.
* ``merge``   validate reviewed label records, merge them into the canonical
  labels file, and report duplicate / conflicting identities deterministically.
  Machine proposals are merged only when explicitly passed (``--from-proposals``)
  and only against the queue they were made from.
* ``report``  join labels with findings and print per-rule
  genuine/defect/ambiguous/accepted/unlabeled counts plus labeled precision.
  Unlabeled findings stay unlabeled - they are never counted as genuine.
  Proposals are counted in a separate ``proposed`` bucket, never as labels.

Identity is exactly ``(file, rule, message_sha256)``. The hash is SHA-256 over
the message string as the engine emitted it, encoded as UTF-8: no strip, no
case folding, no whitespace/number/identifier normalization. Identical findings
(same identity) collapse into one review item that carries an occurrence count;
different identities are never merged.

Labels are ``genuine``, ``defect``, ``ambiguous`` or ``accepted``. An absent
label is *unlabeled*: not a pass, not a failure. See
``docs/validation/ADJUDICATION.md`` for the full workflow and definitions.

Usage:
    python scripts/adjudicate_external.py export --corpus anycore -o queue.jsonl
    python scripts/adjudicate_external.py export --from-json report.json -o queue.jsonl
    python scripts/adjudicate_external.py triage --queue queue.jsonl --corpus anycore \
        -o docs/validation/external_labels.proposed.jsonl
    python scripts/adjudicate_external.py triage --queue queue.jsonl --support support.jsonl
    python scripts/adjudicate_external.py merge reviewed.jsonl --queue queue.jsonl
    python scripts/adjudicate_external.py merge --from-proposals --queue queue.jsonl
    python scripts/adjudicate_external.py report --from-json report.json \
        --proposals docs/validation/external_labels.proposed.jsonl
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "scripts" / "validate_external.py"
DEFAULT_LABELS = ROOT / "docs" / "validation" / "external_labels.jsonl"
DEFAULT_PROPOSED = ROOT / "docs" / "validation" / "external_labels.proposed.jsonl"

try:  # imported as scripts.adjudicate_external (repo root on sys.path)
    from scripts.validate_external import (
        CORPORA, classify, identity_key, load_labels, message_sha256,
        read_label_records, summarize_adjudication,
    )
except ImportError:  # executed as scripts/adjudicate_external.py
    from validate_external import (  # type: ignore[no-redef]
        CORPORA, classify, identity_key, load_labels, message_sha256,
        read_label_records, summarize_adjudication,
    )


# ---------------------------------------------------------------------------
# I/O helpers
# ---------------------------------------------------------------------------

def _read_json(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_jsonl(records: Iterable[dict], out: Optional[str]) -> None:
    """Write one sorted-keys JSON object per line (deterministic bytes)."""
    lines = [json.dumps(r, sort_keys=True, ensure_ascii=False) for r in records]
    payload = "\n".join(lines) + ("\n" if lines else "")
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Force LF: the canonical format must not depend on the host's
        # newline translation.
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
    else:
        sys.stdout.write(payload)


def harness_report(corpus: str) -> dict:
    """Run the external harness for one corpus and return its JSON report."""
    proc = subprocess.run(
        [sys.executable, str(HARNESS), "--corpus", corpus, "--json"],
        capture_output=True, text=True, cwd=str(ROOT),
    )
    if proc.returncode != 0:
        raise SystemExit("error: harness failed for %r:\n%s"
                         % (corpus, proc.stderr[-2000:]))
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise SystemExit("error: harness produced no JSON: %s" % exc)


def identities_from_report(report: dict) -> List[dict]:
    """Flatten per-file finding identities out of a harness JSON report."""
    if not isinstance(report, dict) or "corpora" not in report:
        raise ValueError("not a validate_external report (no 'corpora' key)")
    out: List[dict] = []
    available = [c for c in report["corpora"] if c.get("available")]
    for corpus in available:
        for pf in corpus.get("per_file", []):
            out.extend(pf.get("finding_identities") or [])
    findings = sum(int(c.get("total_findings", 0)) for c in available)
    if findings and not out:
        raise ValueError(
            "the report has findings but no finding identities; it predates "
            "identity capture. Re-run scripts/validate_external.py.")
    return out


def read_queue(path: Path) -> Dict[Tuple[str, str, str], dict]:
    """Read a review queue: JSONL identity records or a harness JSON report."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict) and "corpora" in data:
        records = identities_from_report(data)
    else:
        records = []
        for lineno, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise ValueError("%s:%d: invalid JSON: %s" % (path, lineno, exc))
            if not isinstance(record, dict) or not all(identity_key(record)):
                raise ValueError("%s:%d: not a finding identity record"
                                 % (path, lineno))
            records.append(record)
    return {identity_key(r): r for r in dedupe(records)}


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

def dedupe(records: Iterable[dict]) -> List[dict]:
    """Collapse identical identities, summing occurrences; sort by identity.

    Never merges different identities and never assigns a label. A record whose
    ``message`` does not hash to its ``message_sha256`` is rejected rather than
    trusted.
    """
    merged: Dict[Tuple[str, str, str], dict] = {}
    for record in records:
        key = identity_key(record)
        if not all(key):
            raise ValueError("finding record lacks file/rule/message_sha256: %r"
                             % (record,))
        message = str(record.get("message") or "")
        if message and message_sha256(message) != key[2]:
            raise ValueError(
                "message hash mismatch for %s / %s / %s: the record's message "
                "does not hash to its message_sha256" % key)
        try:
            count = int(record.get("count", 1))
        except (TypeError, ValueError):
            raise ValueError("finding record has an invalid count: %r"
                             % (record,))
        if count < 1:
            raise ValueError("finding record has a non-positive count: %r"
                             % (record,))
        entry = merged.get(key)
        if entry is None:
            merged[key] = {
                "file": key[0],
                "rule": key[1],
                "message_sha256": key[2],
                "message": message,
                "severity": str(record.get("severity") or ""),
                "category": classify(key[1], message),
                "count": count,
            }
        else:
            if message and entry["message"] and message != entry["message"]:
                raise ValueError("identity %s carries two different messages"
                                 % (key,))
            entry["count"] += count
    return [merged[k] for k in sorted(merged)]


def queue_summary(queue: Sequence[dict]) -> dict:
    by_rule: Dict[str, dict] = {}
    for record in queue:
        row = by_rule.setdefault(record["rule"],
                                 {"identities": 0, "occurrences": 0})
        row["identities"] += 1
        row["occurrences"] += record["count"]
    return {
        "identities": len(queue),
        "occurrences": sum(r["count"] for r in queue),
        "by_rule": {rule: by_rule[rule] for rule in sorted(by_rule)},
    }


def print_queue_summary(summary: dict) -> None:
    print("review queue: %d identities, %d finding occurrences"
          % (summary["identities"], summary["occurrences"]), file=sys.stderr)
    rules = sorted(summary["by_rule"],
                   key=lambda r: (-summary["by_rule"][r]["occurrences"], r))
    for rule in rules:
        row = summary["by_rule"][rule]
        print("  %-8s %5d identities  %5d occurrences"
              % (rule, row["identities"], row["occurrences"]), file=sys.stderr)


def cmd_export(args: argparse.Namespace) -> int:
    try:
        if args.from_json:
            report = _read_json(Path(args.from_json))
        else:
            report = harness_report(args.corpus)
        queue = dedupe(identities_from_report(report))
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    _write_jsonl(queue, args.out)
    print_queue_summary(queue_summary(queue))
    return 0


# ---------------------------------------------------------------------------
# triage: machine proposals from existing evidence
# ---------------------------------------------------------------------------

#: Reviewer id on every machine proposal. A proposal is not a label: it lives
#: in its own file until a human accepts it.
AUTO_REVIEWER = "auto-triage"

#: Support statuses that prove a finding cannot be decided from this input
#: alone. The value is the explanation written into the proposal note.
SUPPORT_REQUIRES_CONTEXT = {
    "NETLIST_REQUIRED": "netlist/RTL context is required",
    "TCL_EXECUTION_REQUIRED": "Tcl was not executed, so semantic checks were skipped",
    "PARTIAL": "advisory only without complete PST/switch semantics",
}

#: The support boundary spells the status ``PARTIALLY_VALIDATED``; a finding
#: spells it ``PARTIAL``. They mean the same thing for triage.
_SUPPORT_ALIASES = {"PARTIALLY_VALIDATED": "PARTIAL"}

_UPF024_TARGET = re.compile(r"unknown target '([^']*)'")


def _reason_note(reason: str) -> str:
    kind, _, value = reason.partition(":")
    if kind == "support":
        return "support %s: %s" % (value, SUPPORT_REQUIRES_CONTEXT[value])
    return ("per-file cross-file reference: hierarchical target without a "
            "brace literal; the child scope is declared by load_upf in "
            "another file")


def proposal_reasons(record: dict,
                     supports: Iterable[str] = ()) -> List[str]:
    """Evidence-provable reasons to propose ``ambiguous``, sorted.

    Only two classes qualify: a support status that says the check was
    incomplete, and UPF-024 on a hierarchical target with no brace literal
    (a per-file cross-file reference). Everything else needs a human.
    """
    reasons = set()
    for support in supports:
        status = _SUPPORT_ALIASES.get(str(support), str(support))
        if status in SUPPORT_REQUIRES_CONTEXT:
            reasons.add("support:%s" % status)
    if record.get("rule") == "UPF-024":
        message = str(record.get("message") or "")
        target = _UPF024_TARGET.search(message)
        if (target and "/" in target.group(1)
                and "{" not in message and "}" not in message):
            reasons.add("per-file-cross-file-reference")
    return sorted(reasons)


def _proposal_record(record: dict, reasons: Sequence[str]) -> dict:
    return {
        "file": str(record.get("file") or ""),
        "rule": str(record.get("rule") or ""),
        "message_sha256": str(record.get("message_sha256") or ""),
        "label": "ambiguous",
        "note": "; ".join(_reason_note(r) for r in reasons),
        "reviewer": AUTO_REVIEWER,
    }


def propose_label(record: dict,
                  supports: Iterable[str] = ()) -> Optional[dict]:
    """One proposed label record, or ``None`` when a human must decide.

    A proposal is always ``ambiguous``: the machine can prove that the
    available evidence cannot decide a finding, never that it is genuine or a
    defect.
    """
    reasons = proposal_reasons(record, supports)
    return _proposal_record(record, reasons) if reasons else None


def triage_records(
    queue: Sequence[dict],
    support_evidence: Optional[Dict[Tuple[str, str, str], Sequence[str]]] = None,
    labels: Optional[Dict[Tuple[str, str, str], dict]] = None,
) -> dict:
    """Propose labels for a queue; never touches the canonical label set.

    ``labels`` is the canonical set: an identity a reviewer already decided is
    skipped (a proposal must not second-guess a human verdict). Every proposal
    is counted under the ``+``-joined reason list that produced it.
    """
    support_evidence = support_evidence or {}
    labels = labels or {}
    proposed: List[dict] = []
    by_reason: Dict[str, int] = {}
    already = 0
    for record in sorted(queue, key=identity_key):
        key = identity_key(record)
        if key in labels:
            already += 1
            continue
        reasons = proposal_reasons(record, support_evidence.get(key, ()))
        if not reasons:
            continue
        group = "+".join(reasons)
        by_reason[group] = by_reason.get(group, 0) + 1
        proposed.append(_proposal_record(record, reasons))
    return {
        "total": len(queue),
        "proposed": proposed,
        "by_reason": {k: by_reason[k] for k in sorted(by_reason)},
        "already_labeled": already,
        "remaining": len(queue) - len(proposed) - already,
    }


def print_triage_summary(summary: dict) -> None:
    print("triage: %d identities; %d proposed (ambiguous only), %d left for "
          "human review, %d already labeled"
          % (summary["total"], len(summary["proposed"]),
             summary["remaining"], summary["already_labeled"]),
          file=sys.stderr)
    for reason, count in summary["by_reason"].items():
        print("  %-46s %5d" % (reason, count), file=sys.stderr)


def read_support_evidence(path: Path) -> Dict[Tuple[str, str, str], List[str]]:
    """Read identity -> support evidence from JSONL records.

    Each record needs ``file``, ``rule``, ``message_sha256`` and a non-empty
    ``support`` string. Nothing is inferred: a missing field is an error.
    """
    evidence: Dict[Tuple[str, str, str], set] = {}
    text = Path(path).read_text(encoding="utf-8-sig")
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise ValueError("%s:%d: invalid JSON: %s" % (path, lineno, exc))
        if not isinstance(record, dict):
            raise ValueError("%s:%d: not a JSON object" % (path, lineno))
        key = identity_key(record)
        support = str(record.get("support") or "")
        if not all(key) or not support:
            raise ValueError(
                "%s:%d: support evidence needs file, rule, message_sha256 "
                "and support" % (path, lineno))
        evidence.setdefault(key, set()).add(support)
    return {k: sorted(v) for k, v in evidence.items()}


def support_evidence_from_corpus(
        corpus: str) -> Dict[Tuple[str, str, str], List[str]]:
    """Re-run one corpus per file (read-only) and recover each finding's support.

    The harness report drops ``Finding.support``, so it is re-derived from the
    same engine, deterministically, instead of guessed from the rule code. A
    file whose support boundary reports TCL_EXECUTION_REQUIRED contributes that
    status to every finding in it: part of the script was never executed, so
    none of its semantic checks can be called complete.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    # Local import: the script stays importable without the package.
    from upf_insight.engine.engine import validate

    spec = CORPORA[corpus]
    root = Path(spec["root"])
    if not root.is_dir():
        raise ValueError("corpus root %s does not exist on this host" % root)
    files = sorted(root.glob(spec["glob"]))
    if not files:
        raise ValueError("no files matched %s under %s"
                         % (spec["glob"], root))
    evidence: Dict[Tuple[str, str, str], set] = {}
    for path in files:
        try:
            result = validate([str(path)])
        except Exception as exc:  # one bad file must not abort the whole triage
            print("warning: support recovery failed for %s: %s"
                  % (path.name, exc), file=sys.stderr)
            continue
        boundary = result.support.statuses if result.support else {}
        file_statuses = sorted(s for s, n in boundary.items()
                               if n and s == "TCL_EXECUTION_REQUIRED")
        for finding in result.check.findings:
            key = (path.name, finding.rule, message_sha256(finding.message))
            statuses = set(file_statuses)
            if finding.support and finding.support != "VALIDATED":
                statuses.add(finding.support)
            if statuses:
                evidence.setdefault(key, set()).update(statuses)
    return {k: sorted(v) for k, v in evidence.items()}


def cmd_triage(args: argparse.Namespace) -> int:
    labels_path = Path(args.labels) if args.labels else DEFAULT_LABELS
    try:
        queue = read_queue(Path(args.queue))
        if args.support:
            evidence = read_support_evidence(Path(args.support))
        elif args.corpus:
            print("triage: recovering support by re-running %r (read-only)..."
                  % args.corpus, file=sys.stderr)
            evidence = support_evidence_from_corpus(args.corpus)
        else:
            evidence = {}
        if labels_path.exists():
            labels = load_labels(labels_path)
        elif args.labels:
            raise ValueError("labels file does not exist: %s" % labels_path)
        else:
            labels = {}
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    summary = triage_records(list(queue.values()), evidence, labels)
    _write_jsonl(summary["proposed"], args.out)
    print_triage_summary(summary)
    return 0


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------

def _payload(record: dict) -> dict:
    return {k: record[k] for k in sorted(record)}


def merge_records(existing: Sequence[dict], incoming: Sequence[dict],
                  replace: bool = False,
                  queue: Optional[Dict[Tuple[str, str, str], dict]] = None
                  ) -> dict:
    """Merge label records without silently choosing between two verdicts.

    * exact duplicate identities collapse (reported with a multiplicity),
    * same identity with different content is a conflict: nothing is merged
      unless ``replace`` is set (then the incoming record wins),
    * identities absent from ``queue`` (or whose queued message does not hash
      to the label's ``message_sha256``) are rejected and reported.
    """
    merged: Dict[Tuple[str, str, str], dict] = {}
    for record in existing:
        merged[identity_key(record)] = record

    added = replaced = 0
    duplicates: Dict[Tuple[str, str, str], int] = {}
    conflicts: List[Tuple[Tuple[str, str, str], dict, dict]] = []
    rejected: List[Tuple[Tuple[str, str, str], dict, str]] = []
    queue_pairs = {(k[0], k[1]) for k in queue} if queue is not None else set()

    for record in incoming:
        key = identity_key(record)
        if queue is not None:
            finding = queue.get(key)
            if finding is None:
                reason = "identity not in the review queue"
                if (key[0], key[1]) in queue_pairs:
                    reason = "message_sha256 does not match the queued finding"
                rejected.append((key, record, reason))
                continue
            message = str(finding.get("message") or "")
            if message and message_sha256(message) != key[2]:
                rejected.append((key, record,
                                 "message_sha256 does not match the queued finding"))
                continue
        current = merged.get(key)
        if current is None:
            merged[key] = record
            added += 1
        elif _payload(current) == _payload(record):
            duplicates[key] = duplicates.get(key, 0) + 1
        elif replace:
            merged[key] = record
            replaced += 1
        else:
            conflicts.append((key, current, record))

    return {
        "records": [merged[k] for k in sorted(merged)],
        "added": added,
        "replaced": replaced,
        "duplicates": [
            {"file": k[0], "rule": k[1], "message_sha256": k[2],
             "count": duplicates[k]} for k in sorted(duplicates)
        ],
        "conflicts": [
            {"file": k[0], "rule": k[1], "message_sha256": k[2],
             "existing": cur, "incoming": inc}
            for k, cur, inc in sorted(conflicts)
        ],
        "rejected": [
            {"file": k[0], "rule": k[1], "message_sha256": k[2],
             "reason": reason, "record": record}
            for k, record, reason in sorted(rejected, key=lambda e: e[0])
        ],
    }


def cmd_merge(args: argparse.Namespace) -> int:
    labels_path = Path(args.labels) if args.labels else DEFAULT_LABELS
    inputs = list(args.inputs)
    if args.from_proposals is not None:
        if not args.queue:
            print("error: --from-proposals requires --queue: a proposal is "
                  "accepted only against the queue it was made from",
                  file=sys.stderr)
            return 2
        print("note: --from-proposals treats the proposal file as reviewed; "
              "merge does not review it", file=sys.stderr)
        inputs.append(args.from_proposals)
    if not inputs:
        print("error: no label files given (pass JSONL files or "
              "--from-proposals)", file=sys.stderr)
        return 2
    try:
        existing = read_label_records(labels_path) if labels_path.exists() else []
        incoming: List[dict] = []
        for name in inputs:
            incoming.extend(read_label_records(Path(name)))
        queue = read_queue(Path(args.queue)) if args.queue else None
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    result = merge_records(existing, incoming, replace=args.replace, queue=queue)

    for dup in result["duplicates"]:
        print("duplicate identity (collapsed, x%d): %s  %s  %s"
              % (dup["count"], dup["file"] or "(no file)", dup["rule"],
                 dup["message_sha256"]))
    for conflict in result["conflicts"]:
        print("CONFLICT %s  %s  %s: existing label %r, incoming label %r"
              % (conflict["file"] or "(no file)", conflict["rule"],
                 conflict["message_sha256"],
                 conflict["existing"].get("label"),
                 conflict["incoming"].get("label")), file=sys.stderr)
    for rejected in result["rejected"]:
        print("REJECTED %s  %s  %s: %s"
              % (rejected["file"] or "(no file)", rejected["rule"],
                 rejected["message_sha256"], rejected["reason"]),
              file=sys.stderr)

    if result["conflicts"]:
        print("error: %d conflicting identities; nothing written "
              "(pass --replace to let incoming labels win)"
              % len(result["conflicts"]), file=sys.stderr)
        return 1

    if args.dry_run:
        print("dry run: %d added, %d replaced, %d rejected; %d records would "
              "be written to %s"
              % (result["added"], result["replaced"], len(result["rejected"]),
                 len(result["records"]), labels_path))
    elif labels_path.exists() or result["records"]:
        _write_jsonl(result["records"], str(labels_path))
        print("merged into %s: %d added, %d replaced, %d total"
              % (labels_path, result["added"], result["replaced"],
                 len(result["records"])))
    else:
        print("nothing to merge into %s" % labels_path)
    return 1 if result["rejected"] else 0


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

def apply_proposals(summary: dict, queue: Sequence[dict],
                    labels: Dict[Tuple[str, str, str], dict],
                    proposals: Dict[Tuple[str, str, str], dict]) -> dict:
    """Split the unlabeled bucket into proposed vs still-unlabeled.

    A proposal is never a label: it fills only the slot a real label would
    occupy, is excluded from ``by_label`` and labeled precision, and is
    counted in its own ``proposed`` bucket. A proposal whose identity already
    carries a canonical label is superseded and reported, not counted.
    """
    result = copy.deepcopy(summary)
    proposed_by_label: Dict[str, int] = {}
    matched = set()
    proposed = 0
    superseded: List[dict] = []
    for record in sorted(queue, key=identity_key):
        key = identity_key(record)
        proposal = proposals.get(key)
        if proposal is None:
            continue
        matched.add(key)
        if key in labels:
            superseded.append(proposal)
            continue
        count = int(record.get("count", 1))
        proposed += count
        label = str(proposal.get("label") or "")
        proposed_by_label[label] = proposed_by_label.get(label, 0) + count
        row = result["per_rule"].get(record["rule"])
        if row is not None:
            row["unlabeled"] -= count
            row["proposed"] = row.get("proposed", 0) + count
    result["unlabeled"] -= proposed
    result["by_label"]["unlabeled"] -= proposed
    result["proposed"] = proposed
    result["proposed_by_label"] = {k: proposed_by_label[k]
                                  for k in sorted(proposed_by_label)}
    result["proposals_matching_no_finding"] = [
        {"file": k[0], "rule": k[1], "message_sha256": k[2]}
        for k in sorted(set(proposals) - matched)
    ]
    result["proposals_superseded_by_label"] = [
        {"file": identity_key(p)[0], "rule": identity_key(p)[1],
         "message_sha256": identity_key(p)[2], "label": p.get("label")}
        for p in sorted(superseded, key=identity_key)
    ]
    return result


def print_report(report: dict, labels_path: str,
                 proposals_path: Optional[str] = None) -> None:
    print("== adjudication report  (labels: %s)" % labels_path)
    if proposals_path:
        print("   proposals: %s  (proposals are NOT labels)" % proposals_path)
    print("%-10s %7s %8s %7s %10s %9s %10s %9s"
          % ("RULE", "TOTAL", "GENUINE", "DEFECT", "AMBIGUOUS", "ACCEPTED",
             "UNLABELED", "PROPOSED"))
    for rule, row in report["per_rule"].items():
        print("%-10s %7d %8d %7d %10d %9d %10d %9d"
              % (rule, row["total"], row["genuine"], row["defect"],
                 row["ambiguous"], row["accepted"], row["unlabeled"],
                 row.get("proposed", 0)))
    b = report["by_label"]
    print("%-10s %7d %8d %7d %10d %9d %10d %9d"
          % ("TOTAL", report["total"], b["genuine"], b["defect"],
             b["ambiguous"], b["accepted"], report["unlabeled"],
             report.get("proposed", 0)))

    p = report["labeled_precision"]
    if p["decidable"]:
        print("labeled precision: %.1f%% (%d genuine / %d decidable = "
              "genuine+defect)" % (p["percent"], p["genuine"], p["decidable"]))
    else:
        print("labeled precision: n/a (no genuine/defect labels yet)")
    coverage = (report["labeled"] / report["total"] * 100
                if report["total"] else 0.0)
    print("coverage: %d of %d findings labeled (%.1f%%); %d unlabeled are NOT "
          "counted as genuine"
          % (report["labeled"], report["total"], coverage,
             report["unlabeled"]))
    proposed = report.get("proposed", 0)
    if proposed:
        detail = ", ".join("%s %d" % (k, v) for k, v in
                           report["proposed_by_label"].items())
        print("proposed: %d awaiting review (%s) - never counted as labels; "
              "%d finding(s) have no evidence-based proposal"
              % (proposed, detail, report["unlabeled"]))
    else:
        print("proposed: 0 - %d finding(s) have no evidence-based proposal"
              % report["unlabeled"])
    orphans = report["labels_matching_no_finding"]
    if orphans:
        print("labels matching no current finding: %d" % len(orphans))
        for orphan in orphans:
            print("  %s  %s  %s"
                  % (orphan["file"] or "(no file)", orphan["rule"],
                     orphan["message_sha256"]))
    stale = report.get("proposals_matching_no_finding") or []
    if stale:
        print("proposals matching no current finding: %d" % len(stale))
        for proposal in stale:
            print("  %s  %s  %s"
                  % (proposal["file"] or "(no file)", proposal["rule"],
                     proposal["message_sha256"]))
    superseded = report.get("proposals_superseded_by_label") or []
    if superseded:
        print("proposals superseded by an accepted label: %d"
              % len(superseded))
        for proposal in superseded:
            print("  %s  %s  %s  (proposed %r)"
                  % (proposal["file"] or "(no file)", proposal["rule"],
                     proposal["message_sha256"], proposal["label"]))


def cmd_report(args: argparse.Namespace) -> int:
    labels_path = Path(args.labels) if args.labels else DEFAULT_LABELS
    proposals_path = Path(args.proposals) if args.proposals else DEFAULT_PROPOSED
    try:
        if args.from_json:
            report = _read_json(Path(args.from_json))
        else:
            report = harness_report(args.corpus)
        queue = dedupe(identities_from_report(report))
        if labels_path.exists():
            labels = load_labels(labels_path)
        elif args.labels:
            raise ValueError("labels file does not exist: %s" % labels_path)
        else:
            labels = {}
        if proposals_path.exists():
            proposals = load_labels(proposals_path)
        elif args.proposals:
            raise ValueError("proposal file does not exist: %s"
                             % proposals_path)
        else:
            proposals = {}
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    result = summarize_adjudication(queue, labels)
    result = apply_proposals(result, queue, labels, proposals)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print_report(result, str(labels_path),
                     str(proposals_path) if proposals_path.exists() else None)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    ex = sub.add_parser("export", help="write the deduped review queue (JSONL)")
    src = ex.add_mutually_exclusive_group(required=True)
    src.add_argument("--from-json", metavar="PATH",
                     help="consume an existing harness JSON report")
    src.add_argument("--corpus", choices=list(CORPORA),
                     help="run the harness for this corpus")
    ex.add_argument("-o", "--out",
                    help="write the queue here (default: stdout)")
    ex.set_defaults(func=cmd_export)

    tr = sub.add_parser(
        "triage",
        help="propose labels from existing evidence (never merges them)")
    tr.add_argument("--queue", required=True, metavar="PATH",
                    help="review queue (JSONL or harness JSON)")
    support = tr.add_mutually_exclusive_group()
    support.add_argument("--corpus", choices=list(CORPORA),
                         help="recover support by re-running this corpus "
                              "in-process (read-only)")
    support.add_argument("--support", metavar="PATH",
                         help="precomputed support evidence JSONL "
                              "(file, rule, message_sha256, support)")
    tr.add_argument("--labels", metavar="PATH",
                    help="canonical labels; already-labeled identities are "
                         "skipped (default: %s)"
                         % (DEFAULT_LABELS.relative_to(ROOT).as_posix()))
    tr.add_argument("-o", "--out",
                    help="write proposals here (default: stdout; canonical: %s)"
                         % (DEFAULT_PROPOSED.relative_to(ROOT).as_posix()))
    tr.set_defaults(func=cmd_triage)

    mg = sub.add_parser("merge",
                        help="merge reviewed labels into the canonical file")
    mg.add_argument("inputs", nargs="*", help="reviewed JSONL label files")
    mg.add_argument("--from-proposals", nargs="?", const=str(DEFAULT_PROPOSED),
                    metavar="PATH",
                    help="explicitly accept the (reviewed) proposal file, "
                         "default %s; requires --queue"
                         % (DEFAULT_PROPOSED.relative_to(ROOT).as_posix()))
    mg.add_argument("--labels", metavar="PATH",
                    help="canonical labels file (default: %s)"
                         % (DEFAULT_LABELS.relative_to(ROOT).as_posix()))
    mg.add_argument("--queue", metavar="PATH",
                    help="review queue (JSONL or harness JSON); labels whose "
                         "identity or message hash is not in it are rejected")
    mg.add_argument("--replace", action="store_true",
                    help="let an incoming record override a conflicting one")
    mg.add_argument("--dry-run", action="store_true",
                    help="report what would change without writing")
    mg.set_defaults(func=cmd_merge)

    rp = sub.add_parser("report", help="join labels with findings")
    src = rp.add_mutually_exclusive_group(required=True)
    src.add_argument("--from-json", metavar="PATH",
                     help="consume an existing harness JSON report")
    src.add_argument("--corpus", choices=list(CORPORA),
                     help="run the harness for this corpus")
    rp.add_argument("--labels", metavar="PATH",
                    help="labels file (default: %s)"
                         % (DEFAULT_LABELS.relative_to(ROOT).as_posix()))
    rp.add_argument("--proposals", metavar="PATH",
                    help="proposal file, shown separately and never counted "
                         "as labels (default: %s when it exists)"
                         % (DEFAULT_PROPOSED.relative_to(ROOT).as_posix()))
    rp.add_argument("--json", action="store_true",
                    help="emit the report as JSON")
    rp.set_defaults(func=cmd_report)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
