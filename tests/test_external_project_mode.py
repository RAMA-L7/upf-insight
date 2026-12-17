"""External-corpus project modes - closure and manifest composition.

Synthetic mini-corpora in tmp: no external corpus is required. Each
composition property is checked directly - loaded children included, cycles
bounded, roots identified, repeated loads de-duplicated, missing children
reported, manifest order/de-duplication, determinism - and the default mode is
pinned to its exact output shape so adding project modes cannot change it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import validate_external as ve  # noqa: E402
from upf_insight.project.manifest import resolve_loads  # noqa: E402


TOP = """\
upf_version 3.0
set_design_top soc_top
create_power_domain PD_TOP
load_upf child.upf -scope child
"""

CHILD = """\
upf_version 3.0
set_scope child
create_power_domain PD_CHILD
"""

GRANDCHILD = """\
upf_version 3.0
set_scope grand
create_power_domain PD_GRAND
"""

FLAT = """\
upf_version 3.0
set_design_top flat_top
create_power_domain PD_FLAT
"""


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


# ── closure planning ───────────────────────────────────────────────────────

def test_closure_includes_transitive_children(tmp_path):
    top = _write(tmp_path / "top.upf", TOP)
    child = _write(tmp_path / "child.upf",
                   CHILD + "load_upf grand.upf -scope grand\n")
    grand = _write(tmp_path / "grand.upf", GRANDCHILD)

    plan = ve.plan_projects([top, child, grand])

    assert [p["root"].name for p in plan["projects"]] == ["top.upf"]
    assert [Path(p).name for p in plan["projects"][0]["composition"].files] == [
        "top.upf", "child.upf", "grand.upf"]


def test_child_resolves_relative_to_the_loader(tmp_path):
    top = _write(tmp_path / "top.upf",
                 "upf_version 3.0\nload_upf blocks/child.upf -scope c\n")
    child = _write(tmp_path / "blocks" / "child.upf",
                   "upf_version 3.0\nload_upf grand.upf\n")
    grand = _write(tmp_path / "blocks" / "grand.upf", GRANDCHILD)

    plan = ve.plan_projects([top, child, grand])

    files = [Path(p).name for p in plan["projects"][0]["composition"].files]
    assert files == ["top.upf", "child.upf", "grand.upf"]


def test_roots_are_files_no_other_file_loads(tmp_path):
    top = _write(tmp_path / "top.upf", TOP)
    child = _write(tmp_path / "child.upf", CHILD)
    flat = _write(tmp_path / "flat.upf", FLAT)

    plan = ve.plan_projects([top, child, flat])

    assert [p.name for p in plan["roots"]] == ["top.upf", "flat.upf"]
    assert [Path(p["root"]).name for p in plan["projects"]] == [
        "top.upf", "flat.upf"]


def test_repeated_load_is_deduplicated(tmp_path):
    top = _write(tmp_path / "top.upf",
                 TOP + "load_upf child.upf -scope child_again\n")
    _write(tmp_path / "child.upf", CHILD)

    composition = resolve_loads([str(top)])

    assert [Path(p).name for p in composition.files] == [
        "top.upf", "child.upf"]
    assert composition.load_counts() == {"resolved": 1, "already-loaded": 1}


def test_cycle_is_bounded_and_still_validated(tmp_path):
    a = _write(tmp_path / "a.upf", "upf_version 3.0\nload_upf b.upf\n")
    b = _write(tmp_path / "b.upf", "upf_version 3.0\nload_upf a.upf\n")

    plan = ve.plan_projects([a, b])

    # No root exists in a pure cycle; the fallback project still validates
    # every file exactly once and the expansion terminates.
    assert plan["roots"] == []
    assert len(plan["projects"]) == 1
    assert plan["projects"][0]["kind"] == "uncovered"
    names = sorted(Path(p).name
                   for p in plan["projects"][0]["composition"].files)
    assert names == ["a.upf", "b.upf"]
    assert plan["projects"][0]["composition"].load_counts() == {
        "resolved": 1, "cycle": 1}


def test_missing_child_is_reported_not_invented(tmp_path):
    top = _write(tmp_path / "top.upf",
                 "upf_version 3.0\nload_upf absent.upf\n")

    plan = ve.plan_projects([top])

    composition = plan["projects"][0]["composition"]
    assert [Path(p).name for p in composition.files] == ["top.upf"]
    assert composition.load_counts() == {"missing": 1}
    missing = [e for e in composition.loads if e.status == "missing"]
    assert missing and missing[0].requested == "absent.upf"


# ── aggregation ───────────────────────────────────────────────────────────

def test_merge_identities_collapses_across_projects():
    records = [
        {"finding_identities": [
            {"file": "a.upf", "rule": "UPF-024", "message_sha256": "x" * 64,
             "message": "m", "severity": "error", "count": 2}]},
        {"finding_identities": [
            {"file": "a.upf", "rule": "UPF-024", "message_sha256": "x" * 64,
             "message": "m", "severity": "error", "count": 3},
            {"file": "b.upf", "rule": "UPF-100", "message_sha256": "y" * 64,
             "message": "n", "severity": "warning", "count": 1}]},
    ]

    merged = ve._merge_identities(records)

    assert [(r["file"], r["rule"], r["count"]) for r in merged] == [
        ("a.upf", "UPF-024", 3), ("b.upf", "UPF-100", 1)]


# ── manifest mode ─────────────────────────────────────────────────────────

def test_manifest_mode_preserves_order_and_dedupes(tmp_path):
    _write(tmp_path / "a.upf", FLAT)
    _write(tmp_path / "b.upf", FLAT.replace("flat_top", "other_top"))
    manifest = _write(tmp_path / "design.json", json.dumps(
        {"name": "mini", "files": ["b.upf", "a.upf", "b.upf", "./a.upf"]}))

    out = ve.run_manifest_mode(str(manifest))

    assert "error" not in out, out.get("error")
    assert out["files"] == ["b.upf", "a.upf"]
    assert out["file_count"] == 2
    assert out["source_integrity"]["unmodified"] is True
    assert out["project"]["findings"] >= 0


def test_manifest_mode_reports_invalid_manifest(tmp_path):
    manifest = _write(tmp_path / "design.json",
                      json.dumps({"files": ["nope.upf"]}))

    out = ve.run_manifest_mode(str(manifest))

    assert "error" in out
    assert "nope.upf" in out["error"]


def test_manifest_mode_verifies_determinism(tmp_path):
    _write(tmp_path / "a.upf", FLAT)
    manifest = _write(tmp_path / "design.json", json.dumps({"files": ["a.upf"]}))

    out = ve.run_manifest_mode(str(manifest), verify_determinism=True)

    assert out["determinism"]["identical"] is True


# ── corpus-level modes ───────────────────────────────────────────────────

@pytest.fixture
def mini_corpus(tmp_path, monkeypatch):
    root = tmp_path / "corpus"
    _write(root / "top.upf", TOP)
    _write(root / "child.upf", CHILD)
    monkeypatch.setitem(ve.CORPORA, "mini", {
        "root": str(root),
        "glob": "*.upf",
        "repo": "synthetic",
        "commit": "n/a",
        "license": "n/a",
        "baseline": {"files": 2, "findings": 0, "fp_rate": 0.0},
    })
    return root


def test_default_mode_output_is_unchanged(mini_corpus):
    out = ve.run_corpus("mini")

    # The exact pre-project-mode key set: nothing added, nothing renamed.
    assert set(out) == {
        "corpus", "available", "provenance", "baseline", "files", "mode",
        "total_findings", "false_positives", "false_positive_rate",
        "blocked_files", "by_rule", "by_severity", "categories",
        "semantic_findings", "domains_parsed", "elements_total",
        "source_integrity", "per_file"}
    assert out["mode"] == "per-file"
    assert [r["file"] for r in out["per_file"]] == ["child.upf", "top.upf"]


def test_closure_mode_reports_both_and_is_deterministic(mini_corpus):
    out = ve.run_corpus("mini", verify_determinism=True, mode="closure")

    assert out["mode"] == "per-file +project-closure"
    pc = out["project_closure"]
    assert pc["roots"] == ["top.upf"]
    assert len(pc["projects"]) == 1
    assert pc["projects"][0]["files"] == ["top.upf", "child.upf"]
    agg = pc["aggregate"]
    assert agg["files_covered"] == 2
    assert agg["files_in_closures"] == 2
    # The per-file numbers stay visible next to the project ones.
    assert agg["per_file_vs_project"]["findings"]["per_file"] == \
        out["total_findings"]
    assert out["source_integrity"]["unmodified"] is True
    assert out["determinism"]["identical"] is True
