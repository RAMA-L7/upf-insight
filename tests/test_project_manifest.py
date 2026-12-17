"""Project manifest composition - one design from many UPF files.

Covers the manifest contract end to end: declared order and de-duplication,
existence validation, load_upf auto-resolution (and UPF-100 staying quiet only
when the child is really part of the input set), missing children, cycles,
bounds, CLI exit codes and deterministic JSON output.
"""

from __future__ import annotations

import json
from pathlib import Path

from upf_insight.cli.cli import main
from upf_insight.project.manifest import load_manifest

EXAMPLES = Path(__file__).resolve().parents[1] / "tests" / "examples"
CLEAN = str(EXAMPLES / "example.soc.upf")

TOP = """\
upf_version 3.0
set_design_top soc_top
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
connect_supply_net vdd -ports vdd
load_upf child.upf -scope child
"""

CHILD = """\
upf_version 3.0
set_scope child
create_power_domain PD_CHILD -elements {u_child}
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
connect_supply_net vdd -ports vdd
set_domain_supply_net PD_CHILD -primary_power_net vdd
"""


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _manifest(tmp_path: Path, data, name: str = "design.json") -> Path:
    return _write(tmp_path / name, json.dumps(data))


def _check_json(capsys, argv):
    code = main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def _rules(payload, code: str):
    return [f for f in payload["check"]["findings"] if f["rule"] == code]


# ── manifest parsing: order, dedupe, existence ─────────────────────────────

def test_manifest_preserves_declared_order_and_dedupes(tmp_path):
    a = _write(tmp_path / "a.upf", "upf_version 3.0\n")
    b = _write(tmp_path / "b.upf", "upf_version 3.0\n")
    path = _manifest(tmp_path, {"files": ["b.upf", "a.upf", "b.upf",
                                         "./b.upf"]})

    manifest = load_manifest(str(path))

    assert manifest.ok, manifest.errors
    # Declared order, first occurrence kept - never sorted, never repeated.
    assert manifest.files == [str(b), str(a)]


def test_manifest_missing_file_is_exit_2(tmp_path, capsys):
    path = _manifest(tmp_path, {"files": ["nope.upf"]})

    assert main(["check", "--manifest", str(path)]) == 2
    err = capsys.readouterr().err
    assert "nope.upf" in err
    assert "not found" in err


def test_manifest_malformed_json_is_exit_2(tmp_path, capsys):
    bad = _write(tmp_path / "bad.json", "{ this is not json")

    assert main(["check", "--manifest", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "invalid manifest JSON" in err
    assert str(bad) in err


def test_manifest_unknown_key_is_exit_2(tmp_path, capsys):
    _write(tmp_path / "a.upf", "upf_version 3.0\n")
    path = _manifest(tmp_path, {"files": ["a.upf"], "file": ["a.upf"]})

    assert main(["check", "--manifest", str(path)]) == 2
    assert "unknown manifest key 'file'" in capsys.readouterr().err


def test_manifest_rejects_absolute_paths(tmp_path):
    absolute = str(tmp_path / "a.upf")
    _write(tmp_path / "a.upf", "upf_version 3.0\n")
    path = _manifest(tmp_path, {"files": [absolute]})

    manifest = load_manifest(str(path))

    assert not manifest.ok
    assert any("is absolute" in e for e in manifest.errors)


def test_manifest_wrong_types_are_errors_not_exceptions(tmp_path):
    path = _manifest(tmp_path, {"files": "top.upf", "resolve_loads": "yes"})

    manifest = load_manifest(str(path))

    assert not manifest.ok
    assert any("'files' must be a list" in e for e in manifest.errors)
    assert any("'resolve_loads' must be true or false" in e
               for e in manifest.errors)


# ── load_upf auto-resolution ───────────────────────────────────────────────

def test_resolve_loads_includes_child_and_silences_upf100(tmp_path, capsys):
    top = _write(tmp_path / "top.upf", TOP)
    child = _write(tmp_path / "child.upf", CHILD)
    path = _manifest(tmp_path, {"files": ["top.upf"], "resolve_loads": True})

    code, payload = _check_json(capsys, ["check", "--manifest", str(path),
                                        "--format", "json"])

    assert payload["manifest"]["files"] == [str(top), str(child)]
    assert payload["manifest"]["load_counts"] == {"resolved": 1}
    assert not _rules(payload, "UPF-100")
    assert code in (0, 1)  # other findings may exist; UPF-100 must not


def test_without_resolve_loads_upf100_still_reports_child(tmp_path, capsys):
    _write(tmp_path / "top.upf", TOP)
    _write(tmp_path / "child.upf", CHILD)
    path = _manifest(tmp_path, {"files": ["top.upf"]})

    _, payload = _check_json(capsys, ["check", "--manifest", str(path),
                                     "--format", "json"])

    assert payload["manifest"]["load_counts"] == {}
    findings = _rules(payload, "UPF-100")
    assert findings and any("child.upf" in f["message"] for f in findings)


def test_missing_child_is_reported_but_still_flagged_by_upf100(tmp_path,
                                                              capsys):
    _write(tmp_path / "top.upf", TOP)
    path = _manifest(tmp_path, {"files": ["top.upf"], "resolve_loads": True})

    manifest = load_manifest(str(path))
    assert manifest.ok  # a missing child is UPF-100's verdict, not ours
    assert manifest.load_counts() == {"missing": 1}
    assert manifest.loads[0].resolved == str(tmp_path / "child.upf")

    _, payload = _check_json(capsys, ["check", "--manifest", str(path),
                                     "--format", "json"])
    findings = _rules(payload, "UPF-100")
    assert findings and any("child.upf" in f["message"] for f in findings)


def test_load_child_resolves_relative_to_loading_file(tmp_path):
    _write(tmp_path / "top.upf", "upf_version 3.0\n"
                                 "load_upf blocks/cpu.upf -scope cpu\n")
    cpu = _write(tmp_path / "blocks" / "cpu.upf", "upf_version 3.0\n"
                                               "set_scope cpu\n")
    path = _manifest(tmp_path, {"files": ["top.upf"], "resolve_loads": True})

    manifest = load_manifest(str(path))

    assert manifest.ok, manifest.errors
    assert manifest.files == [str(tmp_path / "top.upf"), str(cpu)]
    assert manifest.loads[0].status == "resolved"


def test_load_cycle_is_reported_and_terminates(tmp_path):
    a = _write(tmp_path / "a.upf", "upf_version 3.0\nload_upf b.upf\n")
    b = _write(tmp_path / "b.upf", "upf_version 3.0\nload_upf a.upf\n")
    path = _manifest(tmp_path, {"files": ["a.upf"], "resolve_loads": True})

    manifest = load_manifest(str(path))

    assert manifest.ok, manifest.errors
    assert manifest.files == [str(a), str(b)]
    assert [e.status for e in manifest.loads] == ["resolved", "cycle"]


def test_self_load_is_a_cycle(tmp_path):
    a = _write(tmp_path / "a.upf", "upf_version 3.0\nload_upf a.upf\n")
    path = _manifest(tmp_path, {"files": ["a.upf"], "resolve_loads": True})

    manifest = load_manifest(str(path))

    assert manifest.files == [str(a)]
    assert manifest.loads[0].status == "cycle"


def test_load_depth_is_bounded(tmp_path):
    for name, child in (("a.upf", "b.upf"), ("b.upf", "c.upf"),
                        ("c.upf", "d.upf"), ("d.upf", "")):
        text = "upf_version 3.0\n" + (f"load_upf {child}\n" if child else "")
        _write(tmp_path / name, text)
    path = _manifest(tmp_path, {"files": ["a.upf"], "resolve_loads": True})

    manifest = load_manifest(str(path), max_depth=2)

    assert [Path(p).name for p in manifest.files] == ["a.upf", "b.upf", "c.upf"]
    assert [e.status for e in manifest.loads] == [
        "resolved", "resolved", "depth-limit"]


def test_load_count_is_bounded(tmp_path):
    for name, child in (("a.upf", "b.upf"), ("b.upf", "c.upf"),
                        ("c.upf", "")):
        text = "upf_version 3.0\n" + (f"load_upf {child}\n" if child else "")
        _write(tmp_path / name, text)
    path = _manifest(tmp_path, {"files": ["a.upf"], "resolve_loads": True})

    manifest = load_manifest(str(path), max_files=2)

    assert [Path(p).name for p in manifest.files] == ["a.upf", "b.upf"]
    assert [e.status for e in manifest.loads] == ["resolved", "count-limit"]


def test_non_literal_load_argument_is_unresolved(tmp_path):
    _write(tmp_path / "top.upf", "upf_version 3.0\nload_upf $child.upf\n")
    path = _manifest(tmp_path, {"files": ["top.upf"], "resolve_loads": True})

    manifest = load_manifest(str(path))

    assert manifest.files == [str(tmp_path / "top.upf")]
    assert manifest.loads[0].status == "unresolved"
    assert manifest.loads[0].resolved is None


# ── design_top override ────────────────────────────────────────────────────

def test_design_top_override_wins_over_file_declaration(tmp_path, capsys):
    _write(tmp_path / "block.upf", "upf_version 3.0\n"
                                   "set_design_top old_top\n"
                                   "set_scope block_a\n")
    plain = _manifest(tmp_path, {"files": ["block.upf"]}, "plain.json")
    override = _manifest(tmp_path, {"files": ["block.upf"],
                                    "design_top": "block_a"}, "top.json")

    _, without = _check_json(capsys, ["check", "--manifest", str(plain),
                                     "--format", "json"])
    _, with_top = _check_json(capsys, ["check", "--manifest", str(override),
                                      "--format", "json"])

    assert _rules(without, "UPF-016")
    assert not _rules(with_top, "UPF-016")
    assert with_top["manifest"]["design_top"] == "block_a"


# ── CLI contract ───────────────────────────────────────────────────────────

def test_manifest_combined_with_file_is_rejected(tmp_path, capsys):
    _write(tmp_path / "a.upf", "upf_version 3.0\n")
    path = _manifest(tmp_path, {"files": ["a.upf"]})

    assert main(["check", CLEAN, "--manifest", str(path)]) == 2
    err = capsys.readouterr().err
    assert "--manifest composes the input set" in err


def test_check_without_files_or_manifest_is_exit_2(capsys):
    assert main(["check"]) == 2
    assert "at least one FILE" in capsys.readouterr().err


def test_plain_file_arguments_unchanged():
    assert main(["check", CLEAN]) == 0


def test_manifest_json_output_is_deterministic(tmp_path, capsys):
    _write(tmp_path / "top.upf", TOP)
    _write(tmp_path / "child.upf", CHILD)
    path = _manifest(tmp_path, {"name": "soc", "files": ["top.upf"],
                                "resolve_loads": True})

    outputs = []
    for _ in range(2):
        main(["check", "--manifest", str(path), "--format", "json"])
        outputs.append(capsys.readouterr().out)

    assert outputs[0] == outputs[1]
    payload = json.loads(outputs[0])
    assert payload["manifest"]["name"] == "soc"
    assert [Path(p).name for p in payload["manifest"]["files"]] == [
        "top.upf", "child.upf"]
    assert payload["manifest"]["loads"] == [
        {"parent": str(tmp_path / "top.upf"),
         "requested": "child.upf",
         "resolved": str(tmp_path / "child.upf"),
         "status": "resolved",
         "detail": ""}]
