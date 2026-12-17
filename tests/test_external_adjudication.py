"""Tests for the external-corpus adjudication workflow (P2-7).

Pins the properties the workflow depends on:

* finding identity and the message hash are stable and exact,
* export dedupes by identity and is byte-deterministic, and never labels,
* triage proposes only provable classes (support NETLIST_REQUIRED /
  TCL_EXECUTION_REQUIRED / PARTIAL, UPF-024 hierarchical cross-file), never
  genuine/defect, into a file separate from the canonical labels,
* unknown label values / malformed hashes / duplicate identities are rejected,
* merge collapses exact duplicates, blocks conflicts, and rejects labels whose
  identity (or message hash) is not in the review queue; proposals are merged
  only explicitly (``--from-proposals``) and only against the queue,
* report arithmetic keeps unlabeled findings unlabeled - they are never folded
  into genuine - and counts proposals in their own bucket, never as labels,
* ``validate_external.py`` output is unchanged when ``--labels`` is not passed.

No external corpus is required: harness reports are synthesized here.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from scripts import adjudicate_external as adj  # noqa: E402
from scripts import validate_external as ve  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _identity(file="a.upf", rule="UPF-041", message="m", count=1,
              severity="warning"):
    return {"file": file, "rule": rule,
            "message_sha256": ve.message_sha256(message),
            "message": message, "severity": severity, "count": count}


def _label(file="a.upf", rule="UPF-041", message="m", label="genuine",
           note="", reviewer="rev", date="2026-12-16"):
    return {"file": file, "rule": rule,
            "message_sha256": ve.message_sha256(message),
            "label": label, "note": note, "reviewer": reviewer, "date": date}


def _harness_report(*identities):
    return {"corpora": [{
        "corpus": "fake",
        "available": True,
        "total_findings": sum(i.get("count", 1) for i in identities),
        "per_file": [{"file": "a.upf",
                      "finding_identities": list(identities)}],
    }]}


def _write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return path


def _corpus_report():
    """Minimal validate_external corpus dict for the CLI tests."""
    identities = [_identity(message="m1", count=2),
                  _identity(message="m2")]
    return {
        "corpus": "anycore", "available": True,
        "baseline": {"files": 1, "findings": 3, "fp_rate": 0.0},
        "provenance": {"repo": "repo", "commit": "commit", "license": "license"},
        "files": 1, "mode": "per-file",
        "total_findings": 3, "false_positives": 0, "false_positive_rate": 0.0,
        "blocked_files": 0,
        "by_rule": {"UPF-041": 3}, "by_severity": {"warning": 3},
        "categories": {"ambiguous/needs-review": 3},
        "semantic_findings": 3, "domains_parsed": 1, "elements_total": 2,
        "source_integrity": {"unmodified": True, "files_hashed": 1,
                             "digest_of_digests": "d"},
        "per_file": [{"file": "a.upf", "finding_identities": identities}],
    }


def _run_validate_external(monkeypatch, capsys, argv):
    monkeypatch.setattr(ve, "run_corpus", lambda *a, **k: _corpus_report())
    monkeypatch.setattr(sys, "argv", ["validate_external.py", *argv])
    rc = ve.main()
    return rc, capsys.readouterr().out


# ---------------------------------------------------------------------------
# Identity and hash
# ---------------------------------------------------------------------------

def test_message_hash_is_exact_and_stable():
    assert ve.message_sha256("m") == hashlib.sha256(b"m").hexdigest()
    # Known vector: the empty message.
    assert ve.message_sha256("") == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
    # Nothing is normalized: whitespace and case are part of the identity.
    assert ve.message_sha256("m") != ve.message_sha256("m ")
    assert ve.message_sha256("m") != ve.message_sha256("M")
    assert ve.message_sha256("  m\n") != ve.message_sha256("m")


def test_identity_is_file_rule_and_message_hash():
    record = _identity()
    assert ve.identity_key(record) == (
        "a.upf", "UPF-041", ve.message_sha256("m"))
    # Same message, different file -> different identity.
    assert ve.identity_key(_identity(file="b.upf")) != ve.identity_key(record)
    # Same file, different rule -> different identity.
    assert ve.identity_key(_identity(rule="UPF-042")) != ve.identity_key(record)


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def test_dedupe_collapses_identical_identities():
    queue = adj.dedupe([_identity(count=2), _identity(count=3),
                        _identity(rule="UPF-022", message="other")])
    assert len(queue) == 2
    by_rule = {r["rule"]: r for r in queue}
    assert by_rule["UPF-041"]["count"] == 5
    assert by_rule["UPF-022"]["count"] == 1
    keys = [(r["file"], r["rule"], r["message_sha256"]) for r in queue]
    assert keys == sorted(keys)


def test_dedupe_is_order_independent():
    records = [_identity(message="b"), _identity(file="b.upf"),
                _identity(message="a")]
    assert adj.dedupe(records) == adj.dedupe(list(reversed(records)))


def test_dedupe_rejects_mismatched_message_hash():
    bad = _identity()
    bad["message_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="hash mismatch"):
        adj.dedupe([bad])


def test_export_is_byte_deterministic_and_never_labels(tmp_path, capsys):
    src = tmp_path / "report.json"
    src.write_text(json.dumps(_harness_report(
        _identity(message="b", count=2), _identity(message="a"))),
        encoding="utf-8")
    out1, out2 = tmp_path / "q1.jsonl", tmp_path / "q2.jsonl"
    assert adj.main(["export", "--from-json", str(src), "-o", str(out1)]) == 0
    assert adj.main(["export", "--from-json", str(src), "-o", str(out2)]) == 0
    capsys.readouterr()
    assert out1.read_bytes() == out2.read_bytes()
    records = [json.loads(line) for line in
               out1.read_text(encoding="utf-8").splitlines()]
    keys = [(r["file"], r["rule"], r["message_sha256"]) for r in records]
    assert keys == sorted(keys)
    # Export is not an adjudicator: no label field is ever invented.
    assert all("label" not in r for r in records)
    assert [r["count"] for r in records if r["message"] == "b"] == [2]


def test_export_rejects_report_without_identities():
    report = {"corpora": [{"available": True, "total_findings": 1,
                           "per_file": [{"file": "a.upf"}]}]}
    with pytest.raises(ValueError, match="no finding identities"):
        adj.identities_from_report(report)


def test_export_summary_counts_per_rule():
    report = _harness_report(_identity(message="a", count=2),
                             _identity(message="b"),
                             _identity(rule="UPF-022", message="c"))
    summary = adj.queue_summary(adj.dedupe(adj.identities_from_report(report)))
    assert summary["identities"] == 3
    assert summary["occurrences"] == 4
    assert summary["by_rule"]["UPF-041"] == {"identities": 2,
                                            "occurrences": 3}
    assert summary["by_rule"]["UPF-022"] == {"identities": 1,
                                            "occurrences": 1}


# ---------------------------------------------------------------------------
# Label schema
# ---------------------------------------------------------------------------

def test_unknown_label_is_rejected(tmp_path):
    bad = _label(label="maybe")
    errors = ve.validate_label_record(bad)
    assert any("unknown label" in e for e in errors)
    path = _write(tmp_path / "labels.jsonl", [bad])
    with pytest.raises(ValueError, match="unknown label"):
        ve.read_label_records(path)


@pytest.mark.parametrize("digest", ["not-a-hash", "A" * 64, "a" * 63])
def test_malformed_hash_is_rejected(digest):
    record = _label()
    record["message_sha256"] = digest
    errors = ve.validate_label_record(record)
    assert any("message_sha256" in e for e in errors), digest


def test_label_file_must_not_repeat_an_identity(tmp_path):
    record = _label()
    path = _write(tmp_path / "labels.jsonl", [record, record])
    with pytest.raises(ValueError, match="duplicate identity"):
        ve.load_labels(path)


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------

def test_merge_adds_records_in_sorted_order():
    existing = [_label(file="b.upf", message="mb")]
    incoming = [_label(file="a.upf", message="ma")]
    result = adj.merge_records(existing, incoming)
    assert result["added"] == 1
    assert [r["file"] for r in result["records"]] == ["a.upf", "b.upf"]


def test_merge_collapses_exact_duplicates():
    record = _label()
    result = adj.merge_records([record], [dict(record), dict(record)])
    assert result["added"] == 0
    assert result["duplicates"] == [
        {"file": "a.upf", "rule": "UPF-041",
         "message_sha256": record["message_sha256"], "count": 2}
    ]


def test_merge_conflict_blocks_unless_replace():
    existing = [_label(label="genuine")]
    incoming = [_label(label="defect")]

    blocked = adj.merge_records(existing, incoming)
    assert len(blocked["conflicts"]) == 1
    assert blocked["records"][0]["label"] == "genuine"  # never silently replaced

    replaced = adj.merge_records(existing, incoming, replace=True)
    assert replaced["replaced"] == 1
    assert replaced["records"][0]["label"] == "defect"


def test_merge_cli_conflict_writes_nothing(tmp_path):
    labels = _write(tmp_path / "labels.jsonl", [_label(label="genuine")])
    incoming = _write(tmp_path / "incoming.jsonl", [_label(label="defect")])
    before = labels.read_bytes()
    assert adj.main(["merge", str(incoming), "--labels", str(labels)]) == 1
    assert labels.read_bytes() == before


def test_merge_rejects_identity_not_in_queue():
    queue = {ve.identity_key(_identity()): _identity()}
    result = adj.merge_records([], [_label(file="stale.upf")], queue=queue)
    assert result["records"] == []
    assert result["rejected"][0]["reason"] == "identity not in the review queue"


def test_merge_rejects_mismatched_hash():
    queue = {ve.identity_key(_identity(message="m")): _identity(message="m")}
    wrong = _label(message="different")
    result = adj.merge_records([], [wrong], queue=queue)
    assert result["records"] == []
    assert result["rejected"][0]["reason"] == (
        "message_sha256 does not match the queued finding")


# ---------------------------------------------------------------------------
# Report arithmetic
# ---------------------------------------------------------------------------

def test_report_arithmetic_keeps_unlabeled_unlabeled():
    queue = adj.dedupe([
        _identity(message="g", count=2),   # genuine
        _identity(message="d"),           # defect
        _identity(message="a"),           # ambiguous
        _identity(message="x"),           # accepted
        _identity(message="u"),           # unlabeled
    ])
    labels = {
        ve.identity_key(_identity(message="g")): _label(message="g",
                                                        label="genuine"),
        ve.identity_key(_identity(message="d")): _label(message="d",
                                                        label="defect"),
        ve.identity_key(_identity(message="a")): _label(message="a",
                                                        label="ambiguous"),
        ve.identity_key(_identity(message="x")): _label(message="x",
                                                        label="accepted"),
    }
    report = ve.summarize_adjudication(queue, labels)
    assert report["total"] == 6
    assert report["labeled"] == 5
    assert report["unlabeled"] == 1
    assert report["by_label"] == {"genuine": 2, "defect": 1, "ambiguous": 1,
                                  "accepted": 1, "unlabeled": 1}
    assert report["labeled_precision"] == {"genuine": 2, "defect": 1,
                                           "decidable": 3, "percent": 66.7}
    assert report["per_rule"]["UPF-041"]["unlabeled"] == 1


def test_report_precision_is_none_without_decidable_labels():
    queue = adj.dedupe([_identity(message="a")])
    labels = {ve.identity_key(_identity(message="a")):
              _label(message="a", label="ambiguous")}
    report = ve.summarize_adjudication(queue, labels)
    assert report["labeled_precision"]["percent"] is None
    assert report["by_label"]["genuine"] == 0


def test_report_cli_prints_unlabeled_warning(tmp_path, capsys):
    src = tmp_path / "report.json"
    src.write_text(json.dumps(_harness_report(
        _identity(message="m", count=2), _identity(message="other"))),
        encoding="utf-8")
    labels = _write(tmp_path / "labels.jsonl",
                    [_label(message="m", label="genuine")])
    proposals = _write(tmp_path / "proposed.jsonl", [])
    assert adj.main(["report", "--from-json", str(src),
                     "--labels", str(labels),
                     "--proposals", str(proposals)]) == 0
    out = capsys.readouterr().out
    assert "TOTAL" in out
    assert "100.0%" in out  # 2 genuine / 2 decidable
    assert "NOT counted as genuine" in out


# ---------------------------------------------------------------------------
# validate_external.py backward compatibility and --labels
# ---------------------------------------------------------------------------

def test_validate_external_without_labels_is_backward_compatible(monkeypatch,
                                                                 capsys):
    rc, out = _run_validate_external(monkeypatch, capsys,
                                     ["--corpus", "anycore"])
    assert rc == 0
    assert "adjudication" not in out


def test_json_without_labels_has_no_adjudication_key(monkeypatch, capsys):
    rc, out = _run_validate_external(monkeypatch, capsys,
                                     ["--corpus", "anycore", "--json"])
    assert rc == 0
    assert "adjudication" not in json.loads(out)["corpora"][0]


def test_labels_add_breakdown_without_touching_fp_rate(monkeypatch, capsys,
                                                       tmp_path):
    labels = _write(tmp_path / "labels.jsonl",
                    [_label(message="m1", label="genuine")])
    rc, out = _run_validate_external(
        monkeypatch, capsys,
        ["--corpus", "anycore", "--json", "--labels", str(labels)])
    assert rc == 0
    corpus = json.loads(out)["corpora"][0]
    assert corpus["false_positive_rate"] == 0.0  # the category-based rate is kept
    adjudication = corpus["adjudication"]
    assert adjudication["total"] == 3
    assert adjudication["labeled"] == 2
    assert adjudication["unlabeled"] == 1
    assert adjudication["by_label"]["genuine"] == 2
    assert adjudication["labeled_precision"]["percent"] == 100.0


def test_labels_text_output_reports_precision(monkeypatch, capsys, tmp_path):
    labels = _write(tmp_path / "labels.jsonl",
                    [_label(message="m1", label="genuine")])
    rc, out = _run_validate_external(
        monkeypatch, capsys,
        ["--corpus", "anycore", "--labels", str(labels)])
    assert rc == 0
    assert "adjudication (labels:" in out
    assert "labeled precision: 100.0%" in out
    assert "not counted as genuine" in out


def test_missing_labels_file_is_an_error(monkeypatch, capsys, tmp_path):
    rc, _ = _run_validate_external(
        monkeypatch, capsys,
        ["--corpus", "anycore", "--labels", str(tmp_path / "absent.jsonl")])
    assert rc == 2


# ---------------------------------------------------------------------------
# Triage: machine proposals are evidence-bound and never labels
# ---------------------------------------------------------------------------

def _support_for(identity, support):
    return {"file": identity["file"], "rule": identity["rule"],
            "message_sha256": identity["message_sha256"],
            "support": support}


def test_triage_proposes_only_support_classes():
    net = _identity(rule="UPF-016", message="net")
    part = _identity(rule="UPF-047", message="part")
    tcl = _identity(rule="UPF-042", message="tcl")
    ok = _identity(rule="UPF-030", message="ok")
    queue = adj.dedupe([net, part, tcl, ok])
    evidence = {
        ve.identity_key(net): ["NETLIST_REQUIRED"],
        ve.identity_key(part): ["PARTIAL"],
        ve.identity_key(tcl): ["TCL_EXECUTION_REQUIRED"],
    }
    summary = adj.triage_records(queue, evidence)
    assert {p["rule"] for p in summary["proposed"]} == {
        "UPF-016", "UPF-047", "UPF-042"}
    assert summary["remaining"] == 1
    notes = {p["rule"]: p["note"] for p in summary["proposed"]}
    assert "NETLIST_REQUIRED" in notes["UPF-016"]
    assert "PARTIAL" in notes["UPF-047"]
    assert "TCL_EXECUTION_REQUIRED" in notes["UPF-042"]
    assert all(p["label"] == "ambiguous" for p in summary["proposed"])
    assert all(p["reviewer"] == "auto-triage" for p in summary["proposed"])
    assert summary["by_reason"] == {
        "support:NETLIST_REQUIRED": 1,
        "support:PARTIAL": 1,
        "support:TCL_EXECUTION_REQUIRED": 1,
    }


def test_triage_normalizes_partially_validated_to_partial():
    record = _identity(message="m")
    summary = adj.triage_records(
        [record], {ve.identity_key(record): ["PARTIALLY_VALIDATED"]})
    assert summary["by_reason"] == {"support:PARTIAL": 1}


@pytest.mark.parametrize("supports", [["NETLIST_REQUIRED"], ["PARTIAL"],
                                      ["TCL_EXECUTION_REQUIRED"],
                                      ["NETLIST_REQUIRED", "PARTIAL"]])
def test_triage_never_proposes_genuine_or_defect(supports):
    record = _identity(message="m")
    summary = adj.triage_records([record],
                                 {ve.identity_key(record): supports})
    assert summary["proposed"]
    assert {p["label"] for p in summary["proposed"]} == {"ambiguous"}


def test_triage_leaves_validated_support_for_a_human():
    record = _identity(message="m")
    summary = adj.triage_records([record],
                                 {ve.identity_key(record): ["VALIDATED"]})
    assert summary["proposed"] == []
    assert summary["remaining"] == 1


def test_triage_upf024_only_for_hierarchical_target_without_braces():
    hier = _identity(rule="UPF-024", message=(
        "Supply net 'VDD' is connected to unknown target 'exePipe2/VDD' "
        "(not a declared port/net/set)."))
    flat = _identity(rule="UPF-024", message=(
        "Supply net 'VDD' is connected to unknown target 'VDDX' "
        "(not a declared port/net/set)."))
    braced = _identity(rule="UPF-024", message=(
        "Supply net 'VDD' is connected to unknown target '{a b}/VDD' "
        "(not a declared port/net/set)."))
    summary = adj.triage_records(adj.dedupe([hier, flat, braced]))
    assert [p["message_sha256"] for p in summary["proposed"]] == [
        hier["message_sha256"]]
    assert "per-file cross-file reference" in summary["proposed"][0]["note"]


def test_triage_skips_already_labeled_identities():
    decided = _identity(message="decided")
    open_ = _identity(message="open")
    queue = adj.dedupe([decided, open_])
    labels = {ve.identity_key(decided): _label(message="decided")}
    evidence = {ve.identity_key(decided): ["NETLIST_REQUIRED"],
                ve.identity_key(open_): ["NETLIST_REQUIRED"]}
    summary = adj.triage_records(queue, evidence, labels)
    assert [p["message_sha256"] for p in summary["proposed"]] == [
        open_["message_sha256"]]
    assert summary["already_labeled"] == 1


def test_triage_cli_is_deterministic_and_leaves_labels_untouched(tmp_path,
                                                                 capsys):
    records = [_identity(message="b"), _identity(message="a")]
    queue = _write(tmp_path / "queue.jsonl", adj.dedupe(records))
    support = _write(tmp_path / "support.jsonl",
                     [_support_for(records[0], "PARTIAL")])
    labels = _write(tmp_path / "labels.jsonl", [])
    out1, out2 = tmp_path / "p1.jsonl", tmp_path / "p2.jsonl"
    argv = ["triage", "--queue", str(queue), "--support", str(support),
            "--labels", str(labels)]
    assert adj.main(argv + ["-o", str(out1)]) == 0
    assert adj.main(argv + ["-o", str(out2)]) == 0
    capsys.readouterr()
    assert out1.read_bytes() == out2.read_bytes()
    # A proposal is never written into the canonical labels file.
    assert labels.read_text(encoding="utf-8") == ""
    proposals = [json.loads(line) for line in
                 out1.read_text(encoding="utf-8").splitlines()]
    assert len(proposals) == 1
    assert proposals[0]["reviewer"] == "auto-triage"
    assert proposals[0]["label"] == "ambiguous"


def test_triage_without_support_evidence_uses_only_the_queue(tmp_path, capsys):
    hier = _identity(rule="UPF-024", message=(
        "Supply net 'VDD' is connected to unknown target 'exePipe2/VDD' "
        "(not a declared port/net/set)."))
    other = _identity(rule="UPF-016", message="needs a netlist")
    queue = _write(tmp_path / "queue.jsonl", adj.dedupe([hier, other]))
    labels = _write(tmp_path / "labels.jsonl", [])
    out = tmp_path / "proposed.jsonl"
    assert adj.main(["triage", "--queue", str(queue), "--labels", str(labels),
                     "-o", str(out)]) == 0
    capsys.readouterr()
    proposals = [json.loads(line) for line in
                 out.read_text(encoding="utf-8").splitlines()]
    assert [p["rule"] for p in proposals] == ["UPF-024"]


def test_support_evidence_reader_is_strict(tmp_path):
    identity = _identity(message="m")
    good = _write(tmp_path / "support.jsonl",
                  [_support_for(identity, "NETLIST_REQUIRED")])
    assert adj.read_support_evidence(good) == {
        ve.identity_key(identity): ["NETLIST_REQUIRED"]}
    bad = _write(tmp_path / "bad.jsonl", [{"file": "a.upf", "rule": "UPF-041"}])
    with pytest.raises(ValueError, match="support"):
        adj.read_support_evidence(bad)


# ---------------------------------------------------------------------------
# Report: proposed is a separate bucket, never a label
# ---------------------------------------------------------------------------

def test_report_counts_proposed_separately_from_labels():
    genuine = _identity(message="g")
    proposal = _identity(message="p")
    unlabeled = _identity(message="u")
    queue = adj.dedupe([genuine, proposal, unlabeled])
    labels = {ve.identity_key(genuine): _label(message="g", label="genuine")}
    proposals = {ve.identity_key(proposal): _label(
        message="p", label="ambiguous", reviewer="auto-triage")}
    report = adj.apply_proposals(
        ve.summarize_adjudication(queue, labels), queue, labels, proposals)
    assert report["by_label"] == {"genuine": 1, "defect": 0, "ambiguous": 0,
                                  "accepted": 0, "unlabeled": 1}
    assert report["proposed"] == 1
    assert report["proposed_by_label"] == {"ambiguous": 1}
    assert report["unlabeled"] == 1
    assert report["labeled"] == 1


def test_report_proposal_on_labeled_identity_is_superseded():
    record = _identity(message="m")
    queue = adj.dedupe([record])
    labels = {ve.identity_key(record): _label(message="m", label="defect")}
    proposals = {ve.identity_key(record): _label(
        message="m", label="ambiguous", reviewer="auto-triage")}
    report = adj.apply_proposals(
        ve.summarize_adjudication(queue, labels), queue, labels, proposals)
    assert report["proposed"] == 0
    assert report["by_label"]["defect"] == 1
    assert [p["message_sha256"]
            for p in report["proposals_superseded_by_label"]] == [
        record["message_sha256"]]


def test_report_cli_shows_proposed_column(tmp_path, capsys):
    queue = [_identity(message="p"), _identity(message="u")]
    src = tmp_path / "report.json"
    src.write_text(json.dumps(_harness_report(*queue)), encoding="utf-8")
    labels = _write(tmp_path / "labels.jsonl", [])
    proposals = _write(tmp_path / "proposed.jsonl",
                       [_label(message="p", label="ambiguous",
                               reviewer="auto-triage")])
    assert adj.main(["report", "--from-json", str(src),
                     "--labels", str(labels),
                     "--proposals", str(proposals)]) == 0
    out = capsys.readouterr().out
    assert "PROPOSED" in out
    assert "proposed: 1" in out
    assert "ambiguous 1" in out


# ---------------------------------------------------------------------------
# Merge: proposals are accepted only explicitly and only against the queue
# ---------------------------------------------------------------------------

def test_merge_from_proposals_requires_the_queue(tmp_path):
    proposals = _write(tmp_path / "proposed.jsonl",
                       [_label(label="ambiguous", reviewer="auto-triage")])
    labels = tmp_path / "labels.jsonl"
    assert adj.main(["merge", "--from-proposals", str(proposals),
                     "--labels", str(labels)]) == 2
    assert not labels.exists()


def test_merge_accepts_proposals_only_explicitly(tmp_path, capsys):
    record = _identity(message="m")
    queue = _write(tmp_path / "queue.jsonl", adj.dedupe([record]))
    proposal = _label(message="m", label="ambiguous", reviewer="auto-triage")
    proposals = _write(tmp_path / "proposed.jsonl", [proposal])
    labels = tmp_path / "labels.jsonl"
    # Without the flag the proposal file is not consulted at all.
    reviewed = _write(tmp_path / "reviewed.jsonl", [])
    assert adj.main(["merge", str(reviewed), "--queue", str(queue),
                     "--labels", str(labels)]) == 0
    assert not labels.exists()
    # With the flag (and the queue) the reviewed proposal is accepted.
    assert adj.main(["merge", "--from-proposals", str(proposals),
                     "--queue", str(queue), "--labels", str(labels)]) == 0
    accepted = [json.loads(line) for line in
                labels.read_text(encoding="utf-8").splitlines()]
    assert accepted == [proposal]


def test_merge_without_inputs_is_an_error(tmp_path):
    queue = _write(tmp_path / "queue.jsonl", adj.dedupe([_identity()]))
    assert adj.main(["merge", "--queue", str(queue),
                     "--labels", str(tmp_path / "labels.jsonl")]) == 2
