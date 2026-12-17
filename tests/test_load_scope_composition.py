"""Composed hierarchical scope - per-file initial scope and ``[set_scope]``.

Covers the AnyCore FetchStage1 idiom::

    set CURRENT_SCOPE [set_scope btb]
    load_upf BTB.upf
    set_scope ${CURRENT_SCOPE}

``[set_scope X]`` enters ``X`` and returns the previous scope, so the child is
validated at ``btb`` and the parent returns to where it was. Two children that
each declare ``VDD``/``VSS`` at different scopes are therefore not duplicate
definitions. The project manifest carries the load scope of every composed
file, and a file listed twice at two scopes is processed at both. A flat
single file keeps its bare keys.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from upf_insight.engine.engine import validate
from upf_insight.project.manifest import load_manifest


def _write(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8", newline="\n")
    return str(path)


def _codes(result) -> set:
    return {f.rule for f in result.check.findings}


PARENT = """\
upf_version 3.0
set_scope /soc
set CURRENT_SCOPE [set_scope btb]
load_upf btb.upf
set_scope ${CURRENT_SCOPE}
set BLOCK bp
set CURRENT_SCOPE [set_scope $BLOCK]
load_upf bp.upf
set_scope ${CURRENT_SCOPE}
"""

BTB = """\
upf_version 3.0
create_power_domain BTB
create_supply_port VDD -domain BTB
create_supply_port VSS -domain BTB
"""

BP = """\
upf_version 3.0
create_power_domain BP
create_supply_port VDD -domain BP
create_supply_port VSS -domain BP
"""


def _compose(tmp_path: Path, files: dict) -> object:
    for name, text in files.items():
        _write(tmp_path / name, text)
    manifest_path = tmp_path / "design.json"
    manifest_path.write_text(
        json.dumps({"name": "soc", "files": ["top.upf"],
                    "resolve_loads": True}),
        encoding="utf-8")
    manifest = load_manifest(str(manifest_path))
    assert manifest.ok, manifest.errors
    return manifest


# ── [set_scope X] inside a command substitution ───────────────────────────

def test_fetchstage1_idiom_keys_ports_at_the_two_child_scopes(tmp_path):
    """Two children each defining VDD/VSS at different scopes: no UPF-013."""
    manifest = _compose(tmp_path, {"top.upf": PARENT,
                                   "btb.upf": BTB, "bp.upf": BP})

    result = validate(manifest.files, initial_scopes=manifest.file_scopes)

    assert "UPF-013" not in _codes(result), [
        f.message for f in result.check.findings if f.rule == "UPF-013"]
    model = result.check.model
    assert "/soc/btb/VDD" in model.supply_ports
    assert "/soc/btb/VSS" in model.supply_ports
    assert "/soc/bp/VDD" in model.supply_ports
    assert "/soc/bp/VSS" in model.supply_ports


def test_same_child_file_is_processed_at_each_initial_scope(tmp_path):
    """A module instantiated twice needs its power intent at both scopes."""
    child = _write(tmp_path / "child.upf", """\
        upf_version 3.0
        create_power_domain PD
        create_supply_port VDD -domain PD
        """)

    result = validate([child, child], initial_scopes=["/a", "/b"])

    assert "UPF-013" not in _codes(result), [
        f.message for f in result.check.findings if f.rule == "UPF-013"]
    model = result.check.model
    assert "/a/VDD" in model.supply_ports
    assert "/b/VDD" in model.supply_ports
    assert "/a/PD" in model.domains
    assert "/b/PD" in model.domains


def test_restoring_the_previous_scope(tmp_path):
    """``set_scope ${SAVED}`` returns to the scope ``[set_scope]`` left."""
    path = _write(tmp_path / "restore.upf", """\
        upf_version 3.0
        set_scope /soc
        set SAVED [set_scope child]
        create_supply_port VDD_IN_CHILD
        set_scope ${SAVED}
        create_supply_port VDD_AFTER
        """)

    model = validate([path]).check.model

    assert model.current_scope == "/soc"
    assert "/soc/child/VDD_IN_CHILD" in model.supply_ports
    assert "/soc/VDD_AFTER" in model.supply_ports
    assert [c["scope"] for c in model.scope_changes] == [
        "/soc", "/soc/child", "/soc"]


# ── manifest composition ──────────────────────────────────────────────────

def test_manifest_assigns_each_file_the_scope_it_is_loaded_into(tmp_path):
    manifest = _compose(tmp_path, {"top.upf": PARENT,
                                   "btb.upf": BTB, "bp.upf": BP})

    scopes = dict(manifest.scoped_files)

    assert scopes[str(tmp_path / "top.upf")] == "."
    assert scopes[str(tmp_path / "btb.upf")] == "/soc/btb"
    assert scopes[str(tmp_path / "bp.upf")] == "/soc/bp"
    assert len(manifest.file_scopes) == len(manifest.files)


def test_flat_single_file_is_unchanged(tmp_path):
    """No initial scope: a flat file keeps bare top-level keys."""
    path = _write(tmp_path / "flat.upf", """\
        upf_version 3.0
        create_power_domain PD
        create_supply_port VDD -domain PD
        connect_supply_net VDD -ports VDD
        """)

    model = validate([path]).check.model

    assert model.current_scope == "."
    assert "PD" in model.domains
    assert "VDD" in model.supply_ports
    assert not any(key.startswith("/") or "/" in key
                   for key in model.supply_ports)


# ── determinism ──────────────────────────────────────────────────────────

def test_two_runs_are_identical(tmp_path):
    manifest = _compose(tmp_path, {"top.upf": PARENT,
                                   "btb.upf": BTB, "bp.upf": BP})

    first = validate(manifest.files, initial_scopes=manifest.file_scopes)
    second = validate(manifest.files, initial_scopes=manifest.file_scopes)

    assert first.to_json() == second.to_json()
