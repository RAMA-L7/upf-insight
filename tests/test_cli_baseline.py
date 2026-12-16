"""Tests for the baseline review workflow: run -> review -> accept -> gate.

Covers the CLI contract layered on the existing --save-baseline / --baseline /
--gate flags: a deterministic NEW/FIXED/UNCHANGED review diff, an explicit
--update-baseline accept step (never implicit), the 0/1/2 exit contract,
malformed baselines and diff determinism.
"""

import json
import re
from pathlib import Path

from upf_insight.cli.cli import main

EXAMPLES = Path(__file__).resolve().parents[1] / "tests" / "examples"
V1 = str(EXAMPLES / "cpu_subsys" / "cpu_subsys_v1.upf")   # clean
V2 = str(EXAMPLES / "cpu_subsys" / "cpu_subsys_v2.upf")   # UPF-061 regression
CLEAN = str(EXAMPLES / "example.soc.upf")


def _save_baseline(path: Path, upf: str) -> int:
    return main(["check", upf, "--save-baseline", str(path)])


def _lines(out: str, kind: str) -> list:
    prefix = f"BASELINE  {kind}"
    return [line for line in out.splitlines() if line.startswith(prefix)]


def _summary(out: str) -> tuple:
    m = re.search(r"BASELINE  summary: (\d+) NEW, (\d+) FIXED, "
                  r"(\d+) UNCHANGED", out)
    assert m, f"no baseline summary in output:\n{out}"
    return tuple(int(g) for g in m.groups())


# ── NEW: regression is reviewable and the gate blocks ──────────────────────

def test_new_finding_shown_and_gate_blocks(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    assert _save_baseline(baseline, V1) == 0
    capsys.readouterr()

    code = main(["check", V2, "--baseline", str(baseline),
                 "--gate", "STRICT"])
    out = capsys.readouterr().out

    assert code == 1
    new = _lines(out, "NEW")
    assert new and any("UPF-061" in line for line in new)
    assert _summary(out)[0] == len(new)
    assert _summary(out)[1] == 0
    assert "GATE  result: FAIL" in out


# ── FIXED: the fix is visible and the gate passes ───────────────────────────

def test_fixed_finding_shown_and_gate_passes(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    assert _save_baseline(baseline, V2) == 1  # V2 is not clean
    capsys.readouterr()

    code = main(["check", V1, "--baseline", str(baseline),
                 "--gate", "STRICT"])
    out = capsys.readouterr().out

    assert code == 0
    fixed = _lines(out, "FIXED")
    assert fixed and any("UPF-061" in line for line in fixed)
    assert _summary(out)[1] == len(fixed)
    assert _summary(out)[0] == 0
    assert "GATE  result: PASS" in out


# ── accept: only --update-baseline writes the baseline ─────────────────────

def test_update_baseline_accepts_current_result(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    _save_baseline(baseline, V1)
    capsys.readouterr()

    code = main(["check", V2, "--baseline", str(baseline),
                 "--update-baseline"])
    out = capsys.readouterr().out

    # Accepting does not hide that V2 still fails the check itself.
    assert code == 1
    assert "BASELINE  updated:" in out
    data = json.loads(baseline.read_text(encoding="utf-8"))
    assert any(f["rule"] == "UPF-061" for f in data["check"]["findings"])

    code = main(["check", V2, "--baseline", str(baseline)])
    out = capsys.readouterr().out
    assert code == 1
    assert _summary(out)[:2] == (0, 0)
    assert "BASELINE  no new or fixed findings" in out


def test_update_baseline_requires_baseline(capsys):
    assert main(["check", CLEAN, "--update-baseline"]) == 2
    err = capsys.readouterr().err
    assert "--update-baseline requires --baseline" in err


# ── --baseline without --gate never invents a gate ─────────────────────────

def test_baseline_without_gate_exits_on_check_result(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    _save_baseline(baseline, V2)
    capsys.readouterr()

    code = main(["check", V1, "--baseline", str(baseline)])
    out = capsys.readouterr().out

    assert code == 0          # V1 is clean
    assert "GATE" not in out   # no implicit BLOCKERS_ONLY gate
    assert "BASELINE  summary" in out


# ── malformed baselines are invalid invocations (2), never engine failures ─

def test_malformed_baseline_json_exits_2(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{ this is not json", encoding="utf-8")

    assert main(["check", CLEAN, "--baseline", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "invalid baseline JSON" in err
    assert str(bad) in err


def test_baseline_with_wrong_shape_exits_2(tmp_path, capsys):
    bad = tmp_path / "list.json"
    bad.write_text(json.dumps([1, 2, 3]), encoding="utf-8")

    assert main(["check", CLEAN, "--baseline", str(bad)]) == 2
    assert "invalid baseline" in capsys.readouterr().err


# ── determinism ────────────────────────────────────────────────────────────

def test_diff_output_is_deterministic(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    _save_baseline(baseline, V1)
    capsys.readouterr()

    runs = []
    for _ in range(2):
        main(["check", V2, "--baseline", str(baseline)])
        runs.append(capsys.readouterr().out)

    assert runs[0] == runs[1]
    new = _lines(runs[0], "NEW")
    assert new == sorted(new)


def test_json_diff_is_deterministic_and_sorted(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    _save_baseline(baseline, V1)
    capsys.readouterr()

    payloads = []
    for _ in range(2):
        main(["check", V2, "--baseline", str(baseline), "--format", "json"])
        payloads.append(json.loads(capsys.readouterr().out))

    assert payloads[0] == payloads[1]
    diff = payloads[0]["baseline_diff"]
    assert diff["baseline"] == str(baseline)
    assert diff["counts"] == {"new": len(diff["new"]),
                              "fixed": len(diff["fixed"]),
                              "unchanged": len(diff["unchanged"])}
    key = lambda f: (f["rule"], f["severity"], f["subject"], f["message"])
    assert diff["new"] == sorted(diff["new"], key=key)
    assert diff["fixed"] == sorted(diff["fixed"], key=key)
