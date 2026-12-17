"""Product-level polish regressions.

Covers four rough edges found in real-design testing:

1. ``batch check`` summary wording: pass/fail by exit status plus totals,
   never "files clean" when files merely have warnings.
2. Generator/validator interlock: a switch output that does not power its
   domain would fail the generator's own validator (UPF-073).
3. ``model`` command shape: the model object graph by default, the full
   analysis payload behind ``--full``.
4. ``lint --profile foreign``: grouped, prioritised issues with pure style
   differences advisory while structural problems still fail.
"""

from __future__ import annotations

import json
from pathlib import Path

from upf_insight.cli.cli import main
from upf_insight.engine.engine import validate_records
from upf_insight.generate.generator import (
    UPFParams,
    DomainParam,
    SwitchParam,
    generate_upf,
    switch_domain_warnings,
)
from upf_insight.preprocess.upf_preprocess import preprocess
from upf_insight.tools.batch_runner import batch_check

GOOD_UPF = """\
upf_version 2.1
set_design_top top
create_power_domain PD_TOP -include_scope
create_supply_net VDD -domain PD_TOP
connect_supply_net VDD -ports {top.u1.P}
"""

#: Truly clean input (the default generated design round-trips with no errors).
CLEAN_UPF = generate_upf(UPFParams())

BAD_UPF = """\
upf_version 2.1
set_design_top top
create_power_domain PD_CORE -include_scope
set_isolation ISO_CORE -domain PD_MISSING \\
    -isolation_power_net NOPE -isolation_ground_net NOGND \\
    -elements {r1}
"""

#: Style-only differences an external UPF commonly has.
DIRTY_UPF = (
    "\tCreate_Power_Domain PD_TOP -include_scope   \n"
    "set_design_top top,a\n"
    "\n"
    "\n"
)


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _check(text: str):
    return validate_records(preprocess(text, file="<generated>"))


class TestBatchSummaryWording:
    def test_warnings_are_reported_as_passed_with_totals(
            self, tmp_path: Path, capsys) -> None:
        # A 3-file scratch dir: one clean file, two warning-only files.
        example = (Path(__file__).parent / "examples"
                   / "example.soc.upf").read_text(encoding="utf-8")
        _write(tmp_path, "a_clean.upf", CLEAN_UPF)
        _write(tmp_path, "b_warn.upf", example)
        _write(tmp_path, "c_warn.upf", example)
        expected = batch_check(tmp_path)
        assert expected.total_files == 3
        assert expected.passed == 3  # warnings never fail a file
        assert expected.warnings > 0

        code = main(["batch", "check", str(tmp_path)])
        out = capsys.readouterr().out

        assert code == 0
        assert "files clean" not in out
        assert f"{expected.passed}/{expected.total_files} files passed" in out
        assert (f"({expected.errors} errors; {expected.warnings} warnings; "
                f"{expected.infos} infos)") in out
        # per-file lines are kept
        assert "a_clean.upf" in out and "b_warn.upf" in out

    def test_failed_files_are_counted_by_exit_status(
            self, tmp_path: Path, capsys) -> None:
        _write(tmp_path, "good.upf", CLEAN_UPF)
        _write(tmp_path, "bad.upf", BAD_UPF)
        code = main(["batch", "check", str(tmp_path)])
        out = capsys.readouterr().out
        assert code == 1
        assert "1/2 files passed" in out
        assert "errors;" in out


class TestGeneratorValidatorInterlock:
    def test_unset_domain_power_is_auto_wired_and_passes(
            self, tmp_path: Path, capsys) -> None:
        out = tmp_path / "generated.upf"
        code = main([
            "generate", "--domains", "core,io",
            "--switch", "sw_core:core:vdd_sw_in:vdd_sw_out:iso_ctrl",
            "-o", str(out),
        ])
        captured = capsys.readouterr()
        assert code == 0
        assert "auto-wiring" in captured.err

        text = out.read_text(encoding="utf-8")
        assert "-primary_power_net vdd_sw_out" in text
        codes = {f.rule for f in _check(text).check.findings}
        assert "UPF-073" not in codes
        assert main(["check", str(out)]) == 0

    def test_explicit_domain_power_is_never_rewritten(
            self, tmp_path: Path, capsys) -> None:
        out = tmp_path / "generated.upf"
        code = main([
            "generate", "--domains", "core,io",
            "--domain-power", "core:vdd",
            "--switch", "sw_core:core:vdd_sw_in:vdd_sw_out:iso_ctrl",
            "-o", str(out),
        ])
        captured = capsys.readouterr()
        assert code == 0
        assert "WARNING:" in captured.err
        assert "UPF-073" in captured.err

        text = out.read_text(encoding="utf-8")
        assert "-primary_power_net vdd " in text
        codes = {f.rule for f in _check(text).check.findings}
        assert "UPF-073" in codes
        assert main(["check", str(out)]) == 1

    def test_helper_wires_only_unset_domains(self) -> None:
        unset = UPFParams(
            domains=[DomainParam("core", primary_power="")],
            switches=[SwitchParam("sw", "core", "vdd_in", "vdd_out", "en")],
        )
        text = generate_upf(unset)
        assert "-primary_power_net vdd_out" in text
        assert switch_domain_warnings(unset) == []

        explicit = UPFParams(
            domains=[DomainParam("core", primary_power="vdd")],
            switches=[SwitchParam("sw", "core", "vdd_in", "vdd_out", "en")],
        )
        warnings = switch_domain_warnings(explicit)
        assert len(warnings) == 1
        assert "UPF-073" in warnings[0]
        assert "-primary_power_net vdd " in generate_upf(explicit)


class TestModelCommandShape:
    def test_default_output_is_model_only(self, tmp_path: Path,
                                          capsys) -> None:
        p = _write(tmp_path, "design.upf", GOOD_UPF)
        assert main(["model", str(p)]) == 0
        payload = json.loads(capsys.readouterr().out)

        assert payload["design_top"] == "top"
        assert "domains" in payload and "supply_nets" in payload
        for section in ("check", "support", "pst", "readiness", "coverage",
                        "relations", "interactions", "wildcards",
                        "design_coverage", "stages"):
            assert section not in payload

    def test_full_flag_keeps_the_complete_payload(self, tmp_path: Path,
                                                  capsys) -> None:
        p = _write(tmp_path, "design.upf", GOOD_UPF)
        assert main(["model", str(p), "--full"]) == 0
        payload = json.loads(capsys.readouterr().out)

        for section in ("check", "support", "pst", "readiness", "coverage",
                        "relations", "interactions", "wildcards",
                        "design_coverage", "stages", "model"):
            assert section in payload

    def test_output_file_gets_model_only(self, tmp_path: Path) -> None:
        p = _write(tmp_path, "design.upf", GOOD_UPF)
        out = tmp_path / "model.json"
        assert main(["model", str(p), "-o", str(out)]) == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert "domains" in payload
        assert "check" not in payload


class TestLintProfiles:
    def test_strict_is_unchanged_and_fails_on_style(self, tmp_path: Path,
                                                    capsys) -> None:
        p = _write(tmp_path, "dirty.upf", DIRTY_UPF)
        assert main(["lint", str(p), "--check"]) == 1
        out = capsys.readouterr().out
        assert "tab-character" in out
        assert "lint:" in out

    def test_foreign_groups_style_as_advisory(self, tmp_path: Path,
                                             capsys) -> None:
        p = _write(tmp_path, "dirty.upf", DIRTY_UPF)
        assert main(["lint", str(p), "--check", "--profile", "foreign"]) == 0
        out = capsys.readouterr().out
        assert "formatting (advisory)" in out
        assert "style (advisory)" in out
        # one summary per category instead of every issue line
        assert ": tab-character:" not in out

    def test_foreign_still_fails_structural_problems(self, tmp_path: Path,
                                                     capsys) -> None:
        p = _write(tmp_path, "broken.upf",
                   "create_power_domain D -elements {a\n")
        assert main(["lint", str(p), "--check", "--profile", "foreign"]) == 1
        out = capsys.readouterr().out
        assert "structure (error)" in out
        assert "unbalanced-brace" in out

    def test_fix_output_is_identical_across_profiles(
            self, tmp_path: Path) -> None:
        strict = _write(tmp_path, "strict.upf", DIRTY_UPF)
        foreign = _write(tmp_path, "foreign.upf", DIRTY_UPF)
        assert main(["lint", str(strict), "--fix"]) == 0
        assert main(["lint", str(foreign), "--fix",
                     "--profile", "foreign"]) == 0
        assert (strict.read_text(encoding="utf-8")
                == foreign.read_text(encoding="utf-8"))
