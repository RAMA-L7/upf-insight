#!/usr/bin/env python
"""Validate UPF-Insight against external, production-style UPF corpora.

`validate_corpus.py` measures the *shipped* corpus, whose grammar-coverage file
this project authored. That cannot prove the parser handles UPF written by
somebody else. This harness closes that gap against real open-source power
intent, and is the procedure referenced by
`docs/validation/REAL_WORLD_REPORT.md` for re-measuring the historical
AnyCore / Tenstorrent numbers.

Design constraints (from the validation charter):

* **Read-only.** External files are never modified. A SHA-256 manifest is
  taken before and after the run and compared, so an accidental write is
  caught rather than assumed absent.
* **Deterministic.** No timestamps, no hash-order dependence, sorted output.
  Two runs must be byte-identical; `--verify-determinism` checks that.
* **No silent reclassification.** Every finding lands in exactly one of five
  categories (parser failure / normalization failure / genuine semantic /
  ambiguous / validator defect). Anything not matched by an explicit predicate
  is reported as `ambiguous/needs-review` with its raw rule and message, so a
  new failure mode surfaces instead of being quietly scored as genuine.

Usage:
    python scripts/validate_external.py --corpus anycore
    python scripts/validate_external.py --corpus tenstorrent
    python scripts/validate_external.py --corpus all --json -o report.json
    python scripts/validate_external.py --corpus anycore --verify-determinism
    python scripts/validate_external.py --corpus anycore --labels docs/validation/external_labels.jsonl
    python scripts/validate_external.py --corpus anycore --mode closure
    python scripts/validate_external.py --mode manifest --manifest design.json

Modes (``--mode``):
    files     Each file alone. The default; output is unchanged from before
              project modes existed.
    closure   Derive roots from the corpus's own ``load_upf`` edges and
              validate each root plus its transitive closure as one project.
              Per-file and project numbers are both reported, side by side.
    manifest  Validate exactly the files composed by ``--manifest`` (declared
              order, de-duplicated, optional recursive load expansion).

A corpus that is absent is reported as `unavailable` with the reason, never
skipped silently.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# The harness is run as a script (`python scripts/validate_external.py`), so
# the repository root is not on sys.path by default; project-mode composition
# imports the manifest loader from the package.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from upf_insight.project.manifest import (  # noqa: E402
    MAX_LOAD_DEPTH,
    MAX_LOAD_FILES,
    Manifest,
    load_manifest,
    resolve_loads,
)

#: Known external corpora. ``root`` is a local checkout; ``repo`` records
#: provenance so a reader can re-acquire the exact revision independently.
CORPORA: Dict[str, dict] = {
    "anycore": {
        "root": r"D:\upf-bench\anycore-riscv-src",
        "glob": "power_spec/*.upf",
        "repo": "https://github.com/anycore/anycore-riscv-src",
        "commit": "419cc6cd1e709018de91b32285e79441c1c8c560",
        "license": "NCSU copyright (see LICENSE)",
        "baseline": {"files": 37, "findings": 4012, "fp_rate": 65.0},
    },
    "tenstorrent": {
        "root": r"D:\upf-bench\tt",
        "glob": "*.upf",
        "repo": "https://github.com/tenstorrent/tt-metal (local copy)",
        "commit": "local snapshot",
        "license": "Apache-2.0 (SPDX header in file)",
        "baseline": {"files": 1, "findings": 1, "fp_rate": 100.0},
    },
}

# --------------------------------------------------------------------------
# Classification vocabulary.
#
# Each predicate returns a category, or None to fall through. Categories are
# prefixed so the FP total is a prefix match on the parser/normalization/
# validator buckets — genuine and ambiguous never count as false positives.
# --------------------------------------------------------------------------

#: Commands the engine models. Anything else reported by UPF-001 is either a
#: genuine unknown command or a standard command we lack.
_MODELLED = {
    "upf_version", "set_design_top", "create_power_domain", "set_scope",
    "load_upf", "create_supply_net", "create_supply_port", "create_supply_set",
    "connect_supply_net", "create_power_switch", "add_port_state",
    "add_supply_state", "add_power_state", "create_pst", "add_pst_state",
    "add_state_transition", "set_isolation", "set_isolation_control",
    "map_isolation_cell", "set_level_shifter", "set_level_shifter_control",
    "map_level_shifter_cell", "set_retention", "set_retention_control",
    "map_retention_cell", "set_repeater", "set_repeater_control",
    "set_domain_supply_net", "set_port_attributes", "set_equivalent",
    "update_supply_net", "update_supply_set", "map_power_switch",
    "upf_promote", "upf_demote",
}

#: A command token that is really a brace/fragment artifact: a stray closer, a
#: bare `{`, or a continuation line. UPF-001 on one of these is the parser
#: splitting a multi-line construct (defect D4).
_FRAGMENT_CMD = re.compile(r"^(\}|\{|\]|\s*)$")

#: An unexpanded Tcl list reaching a semantic rule: '{a b}' compared as one
#: literal name. Defect class D3/D5.
_BRACE_LITERAL = re.compile(r"'\{[^}]*\s[^}]*\}'")

_QUOTED = re.compile(r"'([^']*)'")


def _first_quoted(message: str) -> str:
    m = _QUOTED.search(message)
    return m.group(1) if m else ""


def classify(rule: str, message: str) -> str:
    """Bucket one finding into exactly one category. Never raises."""
    # --- parser failure: the input was split incorrectly -------------------
    if rule == "UPF-001":
        cmd = _first_quoted(message).split(" ")[0]
        if _FRAGMENT_CMD.match(cmd):
            return "parser-failure:brace-fragment-as-command"
        if cmd in _MODELLED:
            return "parser-failure:modelled-command-rejected"
        return "parser-failure:unsupported-command"

    if rule == "UPF-006":
        return "parser-failure:unbalanced-tcl"

    # --- normalization failure: legal UPF, literal reached a rule -----------
    if rule == "UPF-002":
        return "normalization-failure:legal-option-rejected"
    if rule == "UPF-003":
        return "normalization-failure:required-arg-alias-missing"
    if rule == "UPF-024":
        # A brace group that reaches a rule as one literal is a normalization
        # defect. A target that is merely a hierarchical instance path (no
        # brace literal) is a per-file cross-file reference: the child scope is
        # declared by load_upf in another file, not by this run. Counting the
        # latter as a brace defect made the FP rate meaningless.
        if "{" in message and "}" in message:
            return "normalization-failure:brace-group-not-split"
        return "ambiguous/per-file-cross-file-reference"

    # A rule reporting a name that still carries its braces means the pair/list
    # was never split before lookup.
    if _BRACE_LITERAL.search(message):
        return "normalization-failure:brace-literal-reaches-rule"

    # --- cascade: a rule that can only fire because parsing failed ---------
    if rule == "UPF-076":
        return "parser-failure:cascade-switch-unparsed"

    # --- genuinely semantic, or ambiguous ----------------------------------
    if rule.startswith("UPF-0") or rule.startswith("UPF-1"):
        return "ambiguous/needs-review"

    return "ambiguous/needs-review"


def _fp(categories: Counter) -> int:
    """False positives = parser, normalization, and validator buckets."""
    return sum(n for k, n in categories.items()
               if k.startswith(("parser-failure", "normalization-failure",
                                "validator-defect")))


# --------------------------------------------------------------------------
# Finding identity and the adjudication label vocabulary.
#
# A finding's identity is exactly (file, rule, message_sha256). The hash is
# taken over the message string as the engine emitted it, encoded as UTF-8:
# no strip, no case folding, no whitespace, number or identifier
# normalization. Two findings are the same review item only when all three
# parts match; anything else is a different identity and is never merged
# automatically.
#
# A label is a human verdict, never an inference:
#   genuine   - the finding reports a real issue in the UPF
#   defect    - the finding is wrong (an engine/rule defect)
#   ambiguous - reviewed, but the evidence cannot decide
#   accepted  - known limitation / advisory accepted as-is (not "genuine")
# An absent label means *unlabeled*, which is not a pass.
# --------------------------------------------------------------------------

LABELS = ("genuine", "defect", "ambiguous", "accepted")

_LABEL_FIELDS = frozenset({"file", "rule", "message_sha256", "label",
                          "note", "reviewer", "date"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_RULE_CODE = re.compile(r"^UPF-\d{3}$")


def message_sha256(message: str) -> str:
    """SHA-256 of the exact message string (UTF-8, no normalization)."""
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def identity_key(record: dict) -> Tuple[str, str, str]:
    """The (file, rule, message_sha256) identity of a finding or label."""
    return (str(record.get("file") or ""), str(record.get("rule") or ""),
            str(record.get("message_sha256") or ""))


def validate_label_record(record: dict) -> List[str]:
    """Return the schema violations of one label record (empty = valid)."""
    if not isinstance(record, dict):
        return ["record must be a JSON object"]
    errors: List[str] = []
    for field in ("file", "rule", "message_sha256", "label"):
        if field not in record:
            errors.append("missing required field %r" % field)
    extra = sorted(set(record) - _LABEL_FIELDS)
    if extra:
        errors.append("unknown field(s): %s" % ", ".join(extra))
    if "file" in record and not isinstance(record["file"], str):
        errors.append("field 'file' must be a string")
    rule = record.get("rule")
    if "rule" in record and not (isinstance(rule, str) and _RULE_CODE.match(rule)):
        errors.append("field 'rule' must look like UPF-000")
    digest = record.get("message_sha256")
    if "message_sha256" in record and not (isinstance(digest, str)
                                           and _HEX64.match(digest)):
        errors.append("field 'message_sha256' must be 64 lowercase hex characters")
    label = record.get("label")
    if "label" in record and label not in LABELS:
        errors.append("unknown label %r (expected one of: %s)"
                      % (label, ", ".join(LABELS)))
    for field in ("note", "reviewer"):
        if field in record and not isinstance(record[field], str):
            errors.append("field %r must be a string" % field)
    if "date" in record:
        try:
            datetime.date.fromisoformat(str(record["date"]))
        except ValueError:
            errors.append("field 'date' must be YYYY-MM-DD")
    return errors


def read_label_records(path: Path) -> List[dict]:
    """Parse and validate a JSONL labels file, in file order.

    Raises ``ValueError`` on the first malformed or invalid record, naming the
    line. Duplicates are *not* collapsed here; ``load_labels`` rejects them and
    the adjudication workflow reports them explicitly.
    """
    records: List[dict] = []
    # utf-8-sig: tolerate a leading BOM from Windows editors; the canonical
    # writer never emits one.
    text = Path(path).read_text(encoding="utf-8-sig")
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise ValueError("%s:%d: invalid JSON: %s" % (path, lineno, exc))
        errors = validate_label_record(record)
        if errors:
            raise ValueError("%s:%d: %s" % (path, lineno, "; ".join(errors)))
        records.append(record)
    return records


def load_labels(path: Path) -> Dict[Tuple[str, str, str], dict]:
    """Identity -> label record. A duplicate identity is an error."""
    labels: Dict[Tuple[str, str, str], dict] = {}
    for record in read_label_records(path):
        key = identity_key(record)
        if key in labels:
            raise ValueError("%s: duplicate identity %s" % (path, key))
        labels[key] = record
    return labels


def summarize_adjudication(identities: List[dict],
                           labels: Dict[Tuple[str, str, str], dict]) -> dict:
    """Join finding identities with labels; unlabeled stays unlabeled.

    Counts are finding *occurrences* (an identity may stand for several
    identical findings), so they line up with the harness totals. The labeled
    precision is ``genuine / (genuine + defect)``: ambiguous, accepted and
    unlabeled findings are excluded from that denominator and remain visible.
    """
    merged: Dict[Tuple[str, str, str], dict] = {}
    for record in identities:
        key = identity_key(record)
        entry = merged.get(key)
        if entry is None:
            merged[key] = {"file": key[0], "rule": key[1],
                           "message_sha256": key[2],
                           "count": int(record.get("count", 1))}
        else:
            entry["count"] += int(record.get("count", 1))

    keys = ("total", *LABELS, "unlabeled")
    per_rule: Dict[str, Dict[str, int]] = {}
    totals = {k: 0 for k in keys}
    for key in sorted(merged):
        record = merged[key]
        n = record["count"]
        row = per_rule.setdefault(record["rule"], {k: 0 for k in keys})
        label = (labels.get(key) or {}).get("label", "unlabeled")
        if label not in (*LABELS, "unlabeled"):
            raise ValueError("unknown label %r for identity %s (expected one "
                             "of: %s)" % (label, key, ", ".join(LABELS)))
        row["total"] += n
        row[label] += n
        totals["total"] += n
        totals[label] += n

    genuine, defect = totals["genuine"], totals["defect"]
    decidable = genuine + defect
    orphans = sorted(set(labels) - set(merged))
    return {
        "total": totals["total"],
        "labeled": totals["total"] - totals["unlabeled"],
        "unlabeled": totals["unlabeled"],
        "by_label": {k: totals[k] for k in (*LABELS, "unlabeled")},
        "labeled_precision": {
            "genuine": genuine,
            "defect": defect,
            "decidable": decidable,
            "percent": round(genuine / decidable * 100, 1) if decidable else None,
        },
        "per_rule": {rule: per_rule[rule] for rule in sorted(per_rule)},
        "labels_matching_no_finding": [
            {"file": k[0], "rule": k[1], "message_sha256": k[2]} for k in orphans
        ],
    }


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest(files: List[Path]) -> Dict[str, str]:
    return {str(p): sha256(p) for p in files}


def run_one(path: Path) -> dict:
    """Run the CLI over one file and bucket its findings."""
    proc = subprocess.run(
        [sys.executable, "-m", "upf_insight.cli.cli", "check", str(path),
         "--format", "json"],
        capture_output=True, text=True, timeout=300, cwd=str(Path(__file__).resolve().parent.parent),
    )
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return {"file": path.name, "error": "no JSON output",
                "stderr": proc.stderr[-400:], "findings": 0,
                "false_positives": 0, "categories": {}, "blocked": True}

    cats = Counter()
    by_rule = Counter()
    by_severity = Counter()
    identities: Dict[tuple, dict] = {}
    for f in data["check"]["findings"]:
        cats[classify(f["rule"], f["message"])] += 1
        by_rule[f["rule"]] += 1
        by_severity[f["severity"]] += 1
        key = (path.name, f["rule"], message_sha256(f["message"]))
        entry = identities.get(key)
        if entry is None:
            identities[key] = {
                "file": path.name, "rule": f["rule"],
                "message_sha256": key[2], "message": f["message"],
                "severity": f["severity"], "count": 1,
            }
        else:
            entry["count"] += 1

    domains = (data.get("model") or {}).get("domains") or {}
    return {
        "file": path.name,
        "lines": sum(1 for _ in open(path, encoding="utf-8", errors="replace")),
        "commands": data.get("command_count", 0),
        "counts": data["check"]["counts"],
        "readiness": data["readiness"]["overall"],
        "findings": sum(cats.values()),
        "false_positives": _fp(cats),
        "by_rule": dict(sorted(by_rule.items())),
        "by_severity": dict(sorted(by_severity.items())),
        "categories": dict(sorted(cats.items())),
        "finding_identities": [identities[k] for k in sorted(identities)],
        "domains_parsed": len(domains),
        "elements_total": sum(len(d.get("elements") or []) for d in domains.values()),
        "domain_names": sorted(domains),
        "blocked": False,
    }


def collect(name: str) -> tuple:
    """Return (files, provenance-or-reason). Read-only."""
    spec = CORPORA[name]
    root = Path(spec["root"])
    if not root.is_dir():
        return [], ("corpus root %s does not exist on this host" % root)
    files = sorted(root.glob(spec["glob"]))
    if not files:
        return [], ("no files matched %s under %s" % (spec["glob"], root))
    return files, spec


def run_project(files: List[Path]) -> dict:
    """Validate one composed project in a subprocess and bucket its findings.

    The files are handed to the engine together, in load order, so cross-file
    references resolve and ``load_upf`` children are part of the validated
    input set. Same isolation as the per-file pass (a crash is contained to
    one project) and the same JSON shape.
    """
    here = Path(__file__).resolve().parent.parent
    code = (
        "import sys,json,collections\n"
        "sys.path.insert(0, %r)\n"
        "from upf_insight.engine.engine import validate\n"
        "r = validate(%r)\n"
        "cats = collections.Counter()\n"
        "by_rule = collections.Counter(); by_sev = collections.Counter()\n"
        "sys.path.insert(0, %r)\n"
        "from scripts.validate_external import classify, message_sha256\n"
        "ids = {}\n"
        "for f in r.check.findings:\n"
        "    cats[classify(f.rule, f.message)] += 1\n"
        "    by_rule[f.rule] += 1; by_sev[f.severity] += 1\n"
        "    key = (f.file or '', f.rule, message_sha256(f.message))\n"
        "    rec = ids.get(key)\n"
        "    if rec is None:\n"
        "        ids[key] = {'file': key[0], 'rule': f.rule, 'message_sha256': key[2], 'message': f.message, 'severity': f.severity, 'count': 1}\n"
        "    else:\n"
        "        rec['count'] += 1\n"
        "m = r.check.model\n"
        "print(json.dumps({\n"
        "  'findings': sum(cats.values()),\n"
        "  'categories': dict(cats), 'by_rule': dict(by_rule),\n"
        "  'by_severity': dict(by_sev),\n"
        "  'finding_identities': [ids[k] for k in sorted(ids)],\n"
        "  'domains': len(m.domains), 'nets': len(m.supply_nets),\n"
        "  'elements': sum(len(d.elements) for d in m.domains.values()),\n"
        "  'unsupported_commands': len(m.unsupported_commands),\n"
        "}))\n"
    ) % (str(here), [str(f) for f in files], str(here))
    proc = subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True, timeout=900)
    try:
        d = json.loads(proc.stdout)
    except ValueError:
        return {"error": "project run produced no JSON",
                "stderr": proc.stderr[-400:]}
    d["false_positives"] = _fp(Counter(d["categories"]))
    d["false_positive_rate"] = (
        round(d["false_positives"] / d["findings"] * 100, 1) if d["findings"] else 0.0)
    return d


def run_load_set(files: List[Path]) -> dict:
    """Validate the whole corpus as ONE load set, in filename order.

    Hierarchical UPF is not a set of independent files: a top file ``load_upf``s
    children into named scopes, and a supply declared in a child is referenced
    by the parent. Validating each file alone therefore under-reports the model
    and manufactures cross-file "unknown target" findings that do not exist in
    the real flow. This runs the realistic configuration - but bluntly: every
    file at once, including alternative configurations that do not belong
    together. Closure mode is the project-aware alternative.
    """
    return run_project(files)


# --------------------------------------------------------------------------
# Project-aware validation: closure and manifest modes.
#
# A corpus of UPF files is not a flat set: a top file load_upf's children into
# named scopes. Validating each file alone therefore manufactures cross-file
# findings (UPF-024/097/100) that do not exist in the real flow. Closure mode
# derives the projects from the files' own load_upf edges - it invents no
# composition - and reports per-file and project numbers side by side so the
# delta stays visible. Manifest mode validates exactly the files a team
# declared, for alternative/partitioned configurations.
# --------------------------------------------------------------------------


def _identity(path) -> str:
    """Case/normalization-insensitive file identity (matches the loader)."""
    return os.path.normcase(os.path.abspath(str(path)))


def _display(path, base: Optional[Path]) -> str:
    """Corpus-relative display path with POSIX separators (deterministic)."""
    text = str(path)
    if base is not None:
        try:
            text = os.path.relpath(text, str(base))
        except ValueError:  # different drive on Windows
            pass
    return Path(text).as_posix()


def plan_projects(files: List[Path]) -> dict:
    """Derive root projects from the corpus's own ``load_upf`` edges.

    One bounded expansion over the whole corpus yields every edge (the loader
    scans each file exactly once), so a root is a file with no incoming edge
    from another file. Each root's project is the root plus its transitive
    closure, resolved relative to the loading file and de-duplicated.

    A file no root reaches (a pure load cycle, or a cycle component beside
    normal roots) still gets validated exactly once: the first uncovered file
    becomes an extra project root. No project is ever invented from a guessed
    file set.
    """
    expansion = resolve_loads([str(f) for f in files])
    loaded_by: Dict[str, set] = {}
    for entry in expansion.loads:
        if entry.resolved is None:
            continue
        parent, child = _identity(entry.parent), _identity(entry.resolved)
        if parent != child:  # a self-load is not "loaded by another file"
            loaded_by.setdefault(child, set()).add(parent)

    roots = [f for f in files if not loaded_by.get(_identity(f))]
    projects: List[dict] = []
    covered = set()

    def add(root: Path, kind: str) -> None:
        composition = resolve_loads([str(root)])
        projects.append({"root": root, "kind": kind,
                         "composition": composition})
        covered.update(_identity(p) for p in composition.files)

    for root in roots:
        add(root, "root")
    for path in files:
        if _identity(path) not in covered:
            add(path, "uncovered")

    return {"expansion": expansion, "roots": roots, "projects": projects}


def _project_record(project: dict, base: Path) -> dict:
    """Compose and validate one project; return its report record."""
    composition: Manifest = project["composition"]
    files = [Path(p) for p in composition.files]
    result = run_project(files)
    record = {
        "project": "%s:%s" % (project["kind"],
                              _display(project["root"], base)),
        "kind": project["kind"],
        "root": _display(project["root"], base),
        "file_count": len(files),
        "files": [_display(p, base) for p in files],
        "load_counts": composition.load_counts(),
        "loads": [
            {
                "parent": _display(Path(entry.parent), base),
                "requested": entry.requested,
                "resolved": (_display(Path(entry.resolved), base)
                             if entry.resolved else None),
                "status": entry.status,
                "detail": entry.detail,
            }
            for entry in composition.loads
        ],
        "composition_errors": list(composition.errors),
    }
    record.update(result)
    return record


def _merge_identities(records: List[dict]) -> List[dict]:
    """One entry per (file, rule, message) across projects.

    A file shared by two project closures is validated in both, so raw project
    totals can count it twice. The merged view keeps the largest occurrence
    count per identity: a comparison aid, never a replacement for the raw
    totals (which stay in the report).
    """
    merged: Dict[tuple, dict] = {}
    for record in records:
        for rec in record.get("finding_identities") or []:
            key = (rec.get("file", ""), rec.get("rule", ""),
                   rec.get("message_sha256", ""))
            current = merged.get(key)
            count = int(rec.get("count", 1))
            if current is None:
                merged[key] = {
                    "file": key[0], "rule": key[1], "message_sha256": key[2],
                    "message": rec.get("message", ""),
                    "severity": rec.get("severity", ""), "count": count,
                }
            else:
                current["count"] = max(current["count"], count)
    return [merged[k] for k in sorted(merged)]


def summarize_projects(records: List[dict], per_file_total: int,
                       per_file_fp: int,
                       per_file_by_rule: Counter) -> dict:
    """Aggregate project records: raw totals plus a de-duplicated view."""
    cats: Counter = Counter()
    by_rule: Counter = Counter()
    by_sev: Counter = Counter()
    tot = fp = 0
    for record in records:
        cats.update(record.get("categories") or {})
        by_rule.update(record.get("by_rule") or {})
        by_sev.update(record.get("by_severity") or {})
        tot += int(record.get("findings", 0))
        fp += int(record.get("false_positives", 0))

    unique_records = _merge_identities(records)
    unique_cats: Counter = Counter()
    unique_by_rule: Counter = Counter()
    for rec in unique_records:
        unique_cats[classify(rec["rule"], rec["message"])] += rec["count"]
        unique_by_rule[rec["rule"]] += rec["count"]
    unique_total = sum(unique_cats.values())
    unique_fp = _fp(unique_cats)

    rules = sorted(set(per_file_by_rule) | set(by_rule) | set(unique_by_rule))
    comparison = {
        rule: {
            "per_file": per_file_by_rule.get(rule, 0),
            "project_raw": by_rule.get(rule, 0),
            "project_unique": unique_by_rule.get(rule, 0),
            "delta_unique": (unique_by_rule.get(rule, 0)
                             - per_file_by_rule.get(rule, 0)),
        }
        for rule in rules
    }
    files_covered = set()
    for record in records:
        files_covered.update(record.get("files") or [])

    return {
        "projects": len(records),
        "projects_with_errors": sum(1 for r in records if r.get("error")),
        "files_covered": len(files_covered),
        "files_in_closures": sum(int(r.get("file_count", 0)) for r in records),
        "findings": tot,
        "false_positives": fp,
        "false_positive_rate": round(fp / tot * 100, 1) if tot else 0.0,
        "categories": dict(sorted(cats.items())),
        "by_rule": dict(sorted(by_rule.items())),
        "by_severity": dict(sorted(by_sev.items())),
        "unique": {
            "findings": unique_total,
            "false_positives": unique_fp,
            "false_positive_rate": (round(unique_fp / unique_total * 100, 1)
                                    if unique_total else 0.0),
            "categories": dict(sorted(unique_cats.items())),
            "by_rule": dict(sorted(unique_by_rule.items())),
            "finding_identities": unique_records,
        },
        "per_file_vs_project": {
            "findings": {"per_file": per_file_total, "project_raw": tot,
                         "project_unique": unique_total},
            "false_positives": {"per_file": per_file_fp, "project_raw": fp,
                                "project_unique": unique_fp},
            "by_rule": comparison,
        },
    }


def run_manifest_mode(manifest_path: str,
                      verify_determinism: bool = False) -> dict:
    """Validate exactly the files a project manifest declares.

    The manifest loader owns composition (declared order, de-duplication,
    optional recursive ``load_upf`` expansion, bounded and cycle-safe); this
    function only hashes the composed sources, validates them once as a
    project, and re-hashes them afterwards.
    """
    m = load_manifest(manifest_path)
    out: dict = {
        "manifest": m.to_dict(),
        "bounds": {"max_load_depth": MAX_LOAD_DEPTH,
                   "max_load_files": MAX_LOAD_FILES},
    }
    if not m.ok:
        out["error"] = "invalid manifest: " + "; ".join(m.errors)
        return out

    files = [Path(p) for p in m.files]
    base = Path(m.path).resolve().parent if m.path else None
    before = manifest(files)
    first = run_project(files)
    second = run_project(files) if verify_determinism else None
    after = {k: sha256(Path(k)) for k in before}
    out.update({
        "files": [_display(p, base) for p in files],
        "file_count": len(files),
        "source_integrity": {
            "unmodified": before == after,
            "files_hashed": len(before),
            "digest_of_digests": hashlib.sha256(
                "".join(f"{k}:{v}" for k, v in sorted(before.items())).encode()
            ).hexdigest(),
        },
        "project": first,
    })
    if verify_determinism:
        out["determinism"] = {
            "identical": (json.dumps(first, sort_keys=True)
                          == json.dumps(second, sort_keys=True)),
            "method": "two full project passes compared",
        }
    return out


def run_corpus(name: str, verify_determinism: bool = False,
               load_set: bool = False, mode: str = "files",
               manifest_path: Optional[str] = None) -> dict:
    if mode == "manifest":
        # A manifest is corpus-independent: --corpus only supplies provenance
        # when one corpus is named. The manifest still runs if that corpus is
        # absent from this host.
        spec = CORPORA.get(name)
        out = {
            "corpus": name,
            "available": True,
            "corpus_available": bool(
                spec and Path(spec["root"]).is_dir()),
            "mode": "project-manifest",
        }
        if spec is not None:
            out["provenance"] = {k: spec[k]
                                 for k in ("repo", "commit", "license")}
            out["baseline"] = spec["baseline"]
        out["project_manifest"] = run_manifest_mode(manifest_path,
                                                    verify_determinism)
        return out

    files, prov = collect(name)
    if not files:
        return {"corpus": name, "available": False, "reason": prov}

    before = manifest(files)
    plan = plan_projects(files) if mode == "closure" else None
    base = Path(prov["root"])
    if plan is not None:
        touched = list(files)
        seen = {_identity(f) for f in files}
        for project in plan["projects"]:
            for path in project["composition"].files:
                if _identity(path) not in seen:
                    seen.add(_identity(path))
                    touched.append(Path(path))
        before.update(manifest(touched))

    results = [run_one(f) for f in files]
    project_records = ([_project_record(p, base) for p in plan["projects"]]
                       if plan is not None else [])
    load_set_result = run_load_set(files) if load_set else None

    second = second_projects = None
    if verify_determinism:
        second = [run_one(f) for f in files]
        if plan is not None:
            second_projects = [_project_record(p, base)
                               for p in plan["projects"]]

    # After the last read of every touched source, so a write in any pass is
    # caught rather than assumed absent.
    after = {k: sha256(Path(k)) for k in before}
    integrity = {
        "unmodified": before == after,
        "files_hashed": len(before),
        "digest_of_digests": hashlib.sha256(
            "".join(f"{k}:{v}" for k, v in sorted(before.items())).encode()
        ).hexdigest(),
    }

    cats: Counter = Counter()
    by_rule: Counter = Counter()
    by_sev: Counter = Counter()
    tot = fp = blocked = 0
    for r in results:
        cats.update(r.get("categories", {}))
        by_rule.update(r.get("by_rule", {}))
        by_sev.update(r.get("by_severity", {}))
        tot += r["findings"]
        fp += r["false_positives"]
        blocked += 1 if r.get("blocked") else 0

    mode_label = "per-file"
    if plan is not None:
        mode_label += " +project-closure"
    if load_set:
        mode_label += " +load-set"

    out = {
        "corpus": name,
        "available": True,
        "provenance": {k: prov[k] for k in ("repo", "commit", "license")},
        "baseline": prov["baseline"],
        "files": len(files),
        "mode": mode_label,
        "total_findings": tot,
        "false_positives": fp,
        "false_positive_rate": round(fp / tot * 100, 1) if tot else 0.0,
        "blocked_files": blocked,
        "by_rule": dict(sorted(by_rule.items())),
        "by_severity": dict(sorted(by_sev.items())),
        "categories": dict(sorted(cats.items())),
        "semantic_findings": sum(
            n for k, n in cats.items()
            if not k.startswith(("parser-failure", "normalization-failure"))
        ),
        "domains_parsed": sum(r.get("domains_parsed", 0) for r in results),
        "elements_total": sum(r.get("elements_total", 0) for r in results),
        "source_integrity": integrity,
        "per_file": results,
    }
    if load_set_result is not None:
        out["as_load_set"] = load_set_result
    if plan is not None:
        out["project_closure"] = {
            "roots": [_display(r, base) for r in plan["roots"]],
            "projects": project_records,
            "aggregate": summarize_projects(project_records, tot, fp,
                                            Counter(by_rule)),
            "bounds": {"max_load_depth": MAX_LOAD_DEPTH,
                       "max_load_files": MAX_LOAD_FILES},
        }

    if verify_determinism:
        a = json.dumps([{k: v for k, v in r.items() if k != "file"}
                        for r in results], sort_keys=True)
        b = json.dumps([{k: v for k, v in r.items() if k != "file"}
                        for r in second], sort_keys=True)
        identical = a == b
        method = "two full passes, per-file results compared"
        if plan is not None:
            identical = identical and (
                json.dumps(project_records, sort_keys=True)
                == json.dumps(second_projects, sort_keys=True))
            method = ("two full passes, per-file and per-project results "
                      "compared")
        out["determinism"] = {"identical": identical, "method": method}
    return out


def print_adjudication(adj: dict, labels_path: str) -> None:
    """The labeled breakdown, printed only when --labels was passed."""
    print("   adjudication (labels: %s)" % labels_path)
    coverage = (adj["labeled"] / adj["total"] * 100) if adj["total"] else 0.0
    print("     labeled: %d of %d (%.1f%%), unlabeled: %d (not counted as "
          "genuine)" % (adj["labeled"], adj["total"], coverage,
                        adj["unlabeled"]))
    b = adj["by_label"]
    print("     genuine: %d  defect: %d  ambiguous: %d  accepted: %d"
          % (b["genuine"], b["defect"], b["ambiguous"], b["accepted"]))
    p = adj["labeled_precision"]
    if p["decidable"]:
        print("     labeled precision: %.1f%% (%d genuine / %d decidable)"
              % (p["percent"], p["genuine"], p["decidable"]))
    else:
        print("     labeled precision: n/a (no genuine/defect labels yet)")
    if adj["labels_matching_no_finding"]:
        print("     labels matching no current finding: %d"
              % len(adj["labels_matching_no_finding"]))
    print("     per-rule detail: python scripts/adjudicate_external.py report "
          "--from-json <harness.json> --labels <labels.jsonl>")


def print_project_closure(pc: dict, per_file_findings: int,
                          per_file_fp: int, per_file_rate: float,
                          labels_path: Optional[str] = None) -> None:
    """Per-file and project numbers side by side - the delta stays visible."""
    agg = pc["aggregate"]
    cmp = agg["per_file_vs_project"]
    print("   -- project-aware closure (derived from the files' own "
          "load_upf edges) --")
    print("   roots: %d  projects: %d  files covered: %d (file-slots in "
          "closures: %d)"
          % (len(pc["roots"]), agg["projects"], agg["files_covered"],
             agg["files_in_closures"]))
    print("   per-file: %d findings, %d FP (%.1f%%)"
          % (per_file_findings, per_file_fp, per_file_rate))
    print("   project : %d findings, %d FP (%.1f%%)  [raw; a shared child "
          "counts in each project]"
          % (agg["findings"], agg["false_positives"],
             agg["false_positive_rate"]))
    print("   project : %d findings, %d FP (%.1f%%)  [unique by (file, rule, "
          "message)]"
          % (agg["unique"]["findings"], agg["unique"]["false_positives"],
             agg["unique"]["false_positive_rate"]))
    print("   per-file vs project unique:")
    for rule in ("UPF-024", "UPF-097", "UPF-100"):
        row = cmp["by_rule"].get(rule)
        if row is None:
            continue
        print("     %s: %d -> %d (%+d)"
              % (rule, row["per_file"], row["project_unique"],
                 row["delta_unique"]))
    print("     findings: %d -> %d (%+d)"
          % (cmp["findings"]["per_file"], cmp["findings"]["project_unique"],
             cmp["findings"]["project_unique"]
             - cmp["findings"]["per_file"]))
    print("     FP:       %d -> %d (%+d)"
          % (cmp["false_positives"]["per_file"],
             cmp["false_positives"]["project_unique"],
             cmp["false_positives"]["project_unique"]
             - cmp["false_positives"]["per_file"]))
    for record in pc["projects"]:
        if record.get("error"):
            print("   project %-38s ERROR: %s"
                  % (record["project"], record["error"]))
            continue
        print("   project %-38s %2d file(s)  %5d findings  %4d FP  %d domains"
              % (record["project"], record["file_count"],
                 record["findings"], record["false_positives"],
                 record.get("domains", 0)))
    if labels_path and agg.get("adjudication"):
        print("   -- closure adjudication (unique findings) --")
        print_adjudication(agg["adjudication"], labels_path)


def print_manifest_mode(c: dict, labels_path: Optional[str] = None) -> None:
    pm = c["project_manifest"]
    print("\n== %s  (mode: manifest)" % c["corpus"])
    if c.get("provenance"):
        print("   provenance: %s @ %s"
              % (c["provenance"]["repo"], c["provenance"]["commit"]))
    if c["corpus"] in CORPORA and not c.get("corpus_available"):
        print("   corpus checkout not present; the manifest is validated "
              "anyway")
    m = pm["manifest"]
    label = m.get("name") or os.path.basename(m.get("path") or "") or "manifest"
    print("   manifest: %s  %d file(s); loads: %s"
          % (label, len(m.get("files") or []), m.get("load_counts") or {}))
    for load in m.get("loads") or []:
        print("     %-13s %s -> %s"
              % (load["status"], os.path.basename(load["parent"]),
                 load["requested"]))
    if pm.get("error"):
        print("   ERROR: %s" % pm["error"])
        return
    integrity = pm["source_integrity"]
    print("   source unmodified: %s (%d files hashed)"
          % (integrity["unmodified"], integrity["files_hashed"]))
    project = pm["project"]
    if project.get("error"):
        print("   project run failed: %s" % project["error"])
        return
    print("   measured: %d findings, %d FP (%.1f%%), %d domains, %d nets, "
          "%d elements"
          % (project["findings"], project["false_positives"],
             project["false_positive_rate"], project["domains"],
             project["nets"], project["elements"]))
    print("   categories: %s" % project["categories"])
    print("   by rule: %s" % project["by_rule"])
    if "determinism" in pm:
        print("   deterministic across two runs: %s"
              % pm["determinism"]["identical"])
    if labels_path and project.get("adjudication"):
        print_adjudication(project["adjudication"], labels_path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", default="all",
                    choices=[*CORPORA, "all"])
    ap.add_argument("--json", action="store_true", help="emit JSON")
    ap.add_argument("-o", "--out", help="write JSON to this path")
    ap.add_argument("--verify-determinism", action="store_true",
                    help="run every file twice and compare")
    ap.add_argument("--mode", choices=("files", "closure", "manifest"),
                    default="files",
                    help="validation mode. files (default): each file alone, "
                         "output unchanged. closure: derive project roots "
                         "from the files' own load_upf edges and validate "
                         "each root's transitive closure; per-file and "
                         "project numbers are reported side by side. "
                         "manifest: validate exactly the files composed by "
                         "--manifest")
    ap.add_argument("--manifest", metavar="PATH",
                    help="project manifest JSON for --mode manifest")
    ap.add_argument("--load-set", action="store_true",
                    help="also validate the whole corpus as one load set. "
                         "Resolves cross-file references but collides "
                         "same-named objects from independent fragments; "
                         "neither mode is faithful — see the validation report")
    ap.add_argument("--labels", metavar="PATH",
                    help="JSONL adjudication labels (see "
                         "docs/validation/ADJUDICATION.md). Adds a labeled "
                         "breakdown next to the category-based FP rate; the "
                         "output is unchanged when this is not passed")
    args = ap.parse_args()

    if args.mode == "manifest" and not args.manifest:
        ap.error("--mode manifest requires --manifest PATH")
    if args.manifest and args.mode != "manifest":
        ap.error("--manifest is only valid together with --mode manifest")

    labels = None
    if args.labels:
        try:
            labels = load_labels(Path(args.labels))
        except (OSError, ValueError) as exc:
            print("error: cannot read labels: %s" % exc, file=sys.stderr)
            return 2

    names = list(CORPORA) if args.corpus == "all" else [args.corpus]
    if args.mode == "manifest" and len(names) > 1:
        # A manifest is corpus-independent; one run is the honest report.
        names = ["manifest"]
    report = {"corpora": [run_corpus(n, args.verify_determinism,
                                     args.load_set, args.mode, args.manifest)
                          for n in names]}

    if labels is not None:
        for c in report["corpora"]:
            if not c.get("available"):
                continue
            identities: List[dict] = []
            for pf in c.get("per_file", []):
                identities.extend(pf.get("finding_identities") or [])
            if identities:
                c["adjudication"] = summarize_adjudication(identities,
                                                           labels)
            ls = c.get("as_load_set")
            if isinstance(ls, dict) and ls.get("finding_identities"):
                ls["adjudication"] = summarize_adjudication(
                    ls["finding_identities"], labels)
            pc = c.get("project_closure")
            if isinstance(pc, dict):
                pc["aggregate"]["adjudication"] = summarize_adjudication(
                    pc["aggregate"]["unique"]["finding_identities"], labels)
            pm = c.get("project_manifest")
            if isinstance(pm, dict) and isinstance(pm.get("project"), dict):
                project = pm["project"]
                if project.get("finding_identities"):
                    project["adjudication"] = summarize_adjudication(
                        project["finding_identities"], labels)

    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True),
                                  encoding="utf-8")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    for c in report["corpora"]:
        if not c["available"]:
            print("\n== %s: UNAVAILABLE — %s" % (c["corpus"], c["reason"]))
            continue
        if "project_manifest" in c:
            print_manifest_mode(c, args.labels)
            continue
        b = c["baseline"]
        print("\n== %s  (%d files, %s)" % (c["corpus"], c["files"],
                                            c["provenance"]["repo"]))
        print("   baseline: %d files, %d findings, %.0f%% FP"
              % (b["files"], b["findings"], b["fp_rate"]))
        print("   measured: %d findings, %d FP (%.1f%%), %d blocked, "
              "%d domains, %d elements"
              % (c["total_findings"], c["false_positives"],
                 c["false_positive_rate"], c["blocked_files"],
                 c["domains_parsed"], c["elements_total"]))
        print("   source unmodified: %s (%d files hashed)"
              % (c["source_integrity"]["unmodified"],
                 c["source_integrity"]["files_hashed"]))
        print("   by severity: %s" % c["by_severity"])
        print("   categories:")
        for k, n in sorted(c["categories"].items(), key=lambda kv: -kv[1]):
            print("     %5d  %s" % (n, k))
        print("   by rule:")
        for k, n in sorted(c["by_rule"].items(), key=lambda kv: -kv[1]):
            print("     %5d  %s" % (n, k))
        if "project_closure" in c:
            print_project_closure(c["project_closure"], c["total_findings"],
                                  c["false_positives"],
                                  c["false_positive_rate"], args.labels)
        if "adjudication" in c:
            print_adjudication(c["adjudication"], args.labels)
        if "determinism" in c:
            print("   deterministic across two runs: %s"
                  % c["determinism"]["identical"])
        ls = c.get("as_load_set")
        if ls and "error" not in ls:
            print("   -- as one load set (NOT a faithful flow; see report) --")
            print("   measured: %d findings, %d FP (%.1f%%), %d domains, "
                  "%d nets, %d elements"
                  % (ls["findings"], ls["false_positives"],
                     ls["false_positive_rate"], ls["domains"], ls["nets"],
                     ls["elements"]))
            print("   categories: %s" % ls["categories"])
            if "adjudication" in ls:
                print("   -- load-set adjudication --")
                print_adjudication(ls["adjudication"], args.labels)
        elif ls:
            print("   load-set run failed: %s" % ls["error"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())