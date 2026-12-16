"""File-aware provenance precision tests.

``PowerIntentModel.record_locations`` indexes commands by file -> lines, so a
line number shared by two files is reported as ambiguous instead of being
attributed to whichever file happened to be indexed first. Objects that carry
their own ``declared_file`` still resolve when the line index cannot.
"""

from upf_insight.preprocess.upf_preprocess import preprocess
from upf_insight.engine.engine import validate_records


# Same command on line 1 of both files: line 1 is genuinely ambiguous.
SHARED = "create_supply_port vdd -bogus x\n"


def _records(*files):
    return [rec for name, text in files for rec in preprocess(text, file=name)]


def _model(records):
    return validate_records(records).check.model


def test_files_for_line_returns_every_file_on_a_shared_line():
    model = _model(_records(("a.upf", SHARED), ("b.upf", SHARED)))
    assert model.files_for_line(1) == ["a.upf", "b.upf"]
    assert model.files_for_line(99) == []


def test_shared_line_finding_without_subject_stays_unattributed():
    res = validate_records(_records(("a.upf", SHARED), ("b.upf", SHARED)))
    line_findings = [f for f in res.check.findings if f.line == 1]
    assert line_findings  # the fixture must actually produce findings
    for f in line_findings:
        if not f.subject:
            assert f.file == ""


def test_unique_line_resolves_to_its_file():
    recs = _records(
        ("a.upf", "create_supply_port vdd -bogus x\n"),
        ("b.upf", "\n" * 9 + "create_supply_port vss -bogus y\n"),
    )
    model = _model(recs)
    assert model.files_for_line(1) == ["a.upf"]
    assert model.files_for_line(10) == ["b.upf"]
    res = validate_records(recs)
    for f in res.check.findings:
        if f.line == 1:
            assert f.file == "a.upf"
        elif f.line == 10:
            assert f.file == "b.upf"


def test_subject_declared_in_b_wins_when_line_also_exists_in_a():
    recs = _records(
        ("a.upf", "create_supply_port vdd -direction in\n"),
        ("b.upf", "set_isolation iso -domain NOPE -isolation_supply missing "
                  "-clamp_value 0\n"),
    )
    model = _model(recs)
    assert model.files_for_line(1) == ["a.upf", "b.upf"]  # ambiguous by line
    res = validate_records(recs)
    iso_findings = [f for f in res.check.findings
                    if f.subject == "NOPE" and f.line == 1]
    assert iso_findings
    for f in iso_findings:
        assert f.file == "b.upf"
    # A finding with no line has nothing to resolve against: it stays empty.
    for f in res.check.findings:
        if f.subject == "NOPE" and not f.line:
            assert f.file == ""


def test_relations_files_contains_every_input_file_once():
    recs = _records(
        ("top.upf", "set_design_top top\n"),
        ("core_a.upf", "create_power_domain PD_A\n"),
        ("core_b.upf", "create_power_domain PD_B\n"),
    )
    res = validate_records(recs)
    files = res.relations.files
    assert files == ["core_a.upf", "core_b.upf", "top.upf"]
    assert len(files) == len(set(files)) == 3


def test_record_locations_dedupes_repeated_file_line():
    recs = _records(("a.upf", "create_supply_port vdd -bogus x\n"))
    model = _model(recs + recs)  # the same command record twice
    assert model.record_locations == {"a.upf": [1]}


def test_record_files_view_is_derived_not_a_second_source_of_truth():
    model = _model(_records(("a.upf", SHARED), ("b.upf", SHARED)))
    assert model.record_files == {1: ["a.upf", "b.upf"]}
    # Mutating the authoritative index is reflected by the view immediately.
    model.record_locations["c.upf"] = [7]
    assert model.record_files[7] == ["c.upf"]
