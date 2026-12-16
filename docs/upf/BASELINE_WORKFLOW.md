# Baseline Review Workflow

> **Document kind:** CLI workflow reference. Applies to `upf-insight check`.

A baseline turns "is this file clean?" into "did this change make it worse?".
This document describes the reviewable loop: **run -> review diff -> accept ->
save -> gate**.

A baseline is a *reviewed snapshot*, not proof of correctness. It records the
findings an engineer already saw and accepted; it never makes a power intent
safe. The same honesty rules as the rest of UPF-Insight apply: a passing gate
means "no unaccepted regression per policy", not "low-power closure".

---

## 1. The loop

```text
1. run     upf-insight check design.upf --save-baseline baseline.json
2. review  upf-insight check design.upf --baseline baseline.json
3. accept  upf-insight check design.upf --baseline baseline.json --update-baseline
4. gate    upf-insight check design.upf --baseline baseline.json --gate STRICT
```

Steps 2 and 3 are deliberately separate. Nothing overwrites a baseline unless
`--update-baseline` (or `--save-baseline`) is given explicitly.

---

## 2. What a baseline is

`--save-baseline JSON` writes the full `ValidateResult` payload of a run:
check findings, support boundary, PST, readiness, coverage and relations. The
same file is consumed by `--baseline`, and the API/MCP gate endpoints accept
the same payload.

Snapshots are written deterministically:

- JSON keys are sorted and indented by 2;
- line endings are LF and the file ends with a newline;
- no timestamps are embedded, so re-running on unchanged input is byte-stable.

Commit the baseline next to the UPF it describes and review changes to it like
code.

### Finding identity

The review diff matches findings by:

```text
rule code + severity + subject + message
```

`file` and `line` are shown in JSON but are **not** part of the identity, so
moving a file or shifting a line does not churn the baseline. The message
disambiguates two findings that share a rule, severity and subject.

---

## 3. Command reference

| Flag | Meaning |
|---|---|
| `--save-baseline JSON` | Write the current result as a baseline snapshot. |
| `--baseline JSON` | Compare against a saved snapshot and print the NEW / FIXED / UNCHANGED review summary. |
| `--update-baseline` | Accept the current result: overwrite the `--baseline` file. Requires `--baseline`. |
| `--gate POLICY` | Evaluate a gate policy (`BLOCKERS_ONLY`, `NO_READINESS_REGRESSION`, `STRICT`, or a policy JSON file). |

`--baseline` without `--gate` only reviews: the exit code follows the check
result (0 clean, 1 findings). No gate is invented.

`--save-baseline` writes unconditionally - it is the first-snapshot path.
`--update-baseline` is the reviewed accept path and requires `--baseline`.
Neither runs implicitly. When `--update-baseline` and `--gate` are combined,
the gate evaluates the baseline that was just reviewed, before the file is
rewritten.

---

## 4. Worked example

Using the CPU-subsystem fixture (`tests/examples/cpu_subsys/`): `v1` is the
known-good intent, `v2` is the same design with a 1.8 V level shifter removed.

### Step 1 - first run, save the baseline

```console
$ upf-insight check cpu_subsys_v1.upf --save-baseline baseline.json
...
Summary: 0 error(s), 11 warning(s), 0 info(s) - PASS
$ echo $?
0
```

### Step 2 - review the change

```console
$ upf-insight check cpu_subsys_v2.upf --baseline baseline.json
...
BASELINE  baseline.json
BASELINE  summary: 3 NEW, 0 FIXED, 11 UNCHANGED
BASELINE  NEW      UPF-061  error   PD_AO     Domains 'PD_AO' (1.0V) and 'PD_IO' (1.8V) differ in voltage but neither declares a level shifter.
BASELINE  NEW      UPF-061  error   PD_CPU    Domains 'PD_CPU' (1.0V) and 'PD_IO' (1.8V) differ in voltage but neither declares a level shifter.
BASELINE  NEW      UPF-061  error   PD_IO     Domains 'PD_IO' (1.8V) and 'PD_SRAM' (1.0V) differ in voltage but neither declares a level shifter.
$ echo $?
1
```

Messages are abbreviated above; the real output prints them in full. Exit 1
here is the check result (V2 is not clean), not a gate.

### Step 3 - accept

After reviewing the three new findings and deciding they are intended:

```console
$ upf-insight check cpu_subsys_v2.upf --baseline baseline.json --update-baseline
...
BASELINE  summary: 3 NEW, 0 FIXED, 11 UNCHANGED
BASELINE  NEW      UPF-061  error   PD_AO     ...
BASELINE  updated: baseline.json
$ echo $?
1
```

`--update-baseline` writes the file but does not mask the check result: the
command still exits 1 because V2 still has findings. The accepted state is now
in `baseline.json` and should be committed with a review note.

### Step 4 - gate future runs

```console
$ upf-insight check cpu_subsys_v2.upf --baseline baseline.json --gate NO_READINESS_REGRESSION
...
BASELINE  summary: 0 NEW, 0 FIXED, 14 UNCHANGED
BASELINE  no new or fixed findings
GATE  result: PASS
$ echo $?
0
```

A later regression against the accepted state adds a NEW line and fails the
gate (exit 1).

### Seeing a fix

With the V2 snapshot as baseline, running V1 reports the repair:

```console
$ upf-insight check cpu_subsys_v1.upf --baseline baseline.json --gate STRICT
...
BASELINE  summary: 0 NEW, 3 FIXED, 11 UNCHANGED
BASELINE  FIXED    UPF-061  error   PD_AO     ...
BASELINE  FIXED    UPF-061  error   PD_CPU    ...
BASELINE  FIXED    UPF-061  error   PD_IO     ...
GATE  result: PASS
$ echo $?
0
```

---

## 5. Output

### Text

```text
BASELINE  <path>
BASELINE  summary: N NEW, N FIXED, N UNCHANGED
BASELINE  NEW      <rule> <severity> <subject> <message>
BASELINE  FIXED    <rule> <severity> <subject> <message>
BASELINE  no new or fixed findings      # only when both are empty
BASELINE  updated: <path>               # only with --update-baseline
GATE  [POLICY] <reason>                 # only with --gate
GATE  result: PASS|FAIL
```

NEW and FIXED entries are sorted; UNCHANGED findings are counted, not listed.

### JSON (`--format json`)

The normal payload gains:

```json
"baseline_diff": {
  "baseline": "baseline.json",
  "new":       [{"rule": "UPF-061", "severity": "error", "subject": "PD_AO",
                 "message": "...", "file": "...", "line": 38}],
  "fixed":     [],
  "unchanged": [{"...": "..."}],
  "counts":    {"new": 3, "fixed": 0, "unchanged": 11}
},
"gate": {"policy": "STRICT", "passed": false, "exit_code": 1,
         "reasons": ["3 new blocker(s) vs baseline"]},
"baseline_updated": "baseline.json"
```

`gate` appears only with `--gate`; `baseline_updated` only with
`--update-baseline`.

JUnit output stays a pure XML report - the review diff is text/JSON only.

---

## 6. Exit codes

The CI contract is unchanged: **0 pass, 1 gate failed, 2 invalid invocation,
3 engine failure.**

| Situation | Exit |
|---|---|
| `check` on a clean file | 0 |
| `check` on a file with findings, no `--gate` | 1 |
| `--gate` with a passing verdict | 0 |
| `--gate` with a failing verdict | 1 |
| `--baseline` alone (review mode) | check result: 0 or 1 |
| `--update-baseline` | check result: 0 or 1 (the write never changes it) |
| `--update-baseline` without `--baseline` | 2 |
| baseline file missing / malformed JSON / wrong shape | 2 |
| unknown gate policy | 2 |
| unexpected engine exception | 3 |

`--baseline` alone never gates, and `--update-baseline` never hides a failing
check behind exit 0.

---

## 7. CI usage

Generate or commit the baseline once, review it, then gate every change:

```yaml
- name: UPF regression gate
  run: |
    upf-insight check design.upf \
      --baseline baseline.json \
      --gate NO_READINESS_REGRESSION
```

Keep `--update-baseline` out of CI. Regenerating the baseline automatically
would accept every regression silently; accepting is a human review step.
`--save-baseline` in CI is only appropriate when the baseline is a build
artifact for a later job in the same pipeline.

---

## 8. Limits

- A baseline only covers what the engine detects. Rules requiring a netlist,
  Tcl execution or unsupported semantics stay outside the boundary (see
  [TRUST_MODEL.md](TRUST_MODEL.md)).
- New advisories (info-level findings) are shown as NEW but allowed by the
  built-in policies by default.
- A baseline accepted without review is just a silenced finding. The diff is
  the review artifact - read it before running `--update-baseline`.
