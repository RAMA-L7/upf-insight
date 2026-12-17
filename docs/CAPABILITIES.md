# UPF-Insight — Capabilities

> **Version:** v0.4.0 · (see `pyproject.toml`)
> (The per-release commit is the one the tag points at; this line names the
> tag rather than a hash so it cannot go stale between releases.)
> **Read with:** [`docs/validation/REAL_WORLD_REPORT.md`](validation/REAL_WORLD_REPORT.md)
> — the limits below are measured, not aspirational.

---

## What it is

A deterministic, local-first validator for IEEE 1801 (UPF) power-intent files.
No EDA tool, no LLM, no network. It parses UPF, builds an object graph, runs 77
rules, and reports findings that each trace to a rule, with `file:line`
provenance whenever the source declaration is known.

It is the **power-intent sibling** of Ṛta / sdc-tools (the SDC validator).

## What it does well

### Semantic power-intent checks — the core value

These fire correctly on real-world UPF and catch the failures industry
low-power checklists call "silently lethal":

| Area | Rules | What it catches |
|---|---|---|
| Isolation | UPF-040…047 | Crossing coverage, missing `-applies_to inout`, clamp values, control-signal always-on |
| Level shifter | UPF-060…064 | Shifters where voltages match, missing ones where they differ, always-on control |
| Retention | UPF-050…054 | Retention supply, save/restore control, always-on confirmation |
| Repeater | UPF-090…094 | Repeater supply, control, location, domain placement |
| PST | UPF-030…038 | Missing tables, unreachable states, switch/PST contradictions, strategies with nothing to condition them on |
| Power state cross-checks | UPF-037 | Domain powers down while a receiver stays on, with no active isolation |
| Wildcard risk | UPF-087 | Low-specificity `reg*`-style element patterns that mask real elements |

Each finding carries a **support status** — `VALIDATED`,
`PARTIALLY_VALIDATED`, `NETLIST_REQUIRED`, `TCL_EXECUTION_REQUIRED`,
`UNSUPPORTED`, `NOT_VALIDATED` — so a check that could not be completed never
reads as a pass. This is the project's central discipline: *"no errors" ≠
"power proven correct."*

### Structural analysis

- **Model** — 77 rule-backed entities across 7 layers (STRATEGY 36, PST 10,
  REFERENCE 10, DESIGN 8, SYNTAX 6, SUPPLY_DOMAIN 6, SUPPLY 1)
- **Semantic diff** — compares two built models, ignoring provenance fields, so
  reformatting never produces a false MODIFY
- **Readiness** — aggregate verdict (READY / READY+ / REVIEW_REQUIRED /
  BLOCKED / INSUFFICIENT_CONTEXT) across seven power-intent dimensions
- **Domain relation graph** — supply sharing, switch mapping, crossing matrix
- **Coverage & interactions** — strategy-vs-PST coverage, strategy conflicts
- **Multi-PST analysis** — `analyze_pst` analyzes every PST and exposes
  `pst_names` / `per_pst` with aggregated state coverage
- **Power states** — `add_power_state` is modeled into `supply_states` (it
  remains deprecated in IEEE 1801 and UPF-005 still flags it)
- **Supply options** — `create_supply_net -resolve`, `create_supply_port
  -domain` and `create_pst -supplies` are read into the model
- **Generator** — flat and hierarchical UPF skeletons, round-trip tested
- **Bounded local API + web UI** — stdlib-only HTTP server, loopback-bound

### Determinism

Same input → byte-identical output. Verified: rule ordering is sorted by code,
hash-order is never allowed to leak into results, and `check` run twice
produces identical JSON. The registry/handler join is asserted exactly equal
(77/77) by an audit test.

## What it does not do — measured limits

### 1. Real-world UPF: parsed, with a measured ambiguity floor

The engine reads UPF it did not write. On 37 production AnyCore files it
reports 0 blocked files, 0 errors and 0 confirmed false positives
(category-based); the shipped corpus has 0 false positives (0 of 21), and
legal IEEE 1801 option forms are no longer rejected.

The honest limit: **210 findings remain `ambiguous/needs-review`** and 118
are per-file cross-file references. "No known false positive" is a floor, not
adjudicated ground truth - the labels file is empty, so precision beyond that
floor is unproven. The adjudication workflow (`scripts/adjudicate_external.py`)
exists to close it.

**Practical consequence:** a clean run means no rule fired on hard evidence,
not that power intent is proven. Gate on the policy you chose, and read the
support boundary in every report.

### 2. No netlist = no crossing verification

Isolation/LS/retention checks are **declared-strategy vs domain**. Without a
netlist the engine cannot know which signals actually cross, so it cannot say
*"these 14 signals reach PD_AON with no strategy"* - only *"you declared
isolation for PD_CPU."*

With `--netlist` the design-aware layer runs, including endpoint-based
crossing coverage (UPF-082) and retention coverage (UPF-083); without one those
checks report `NETLIST_REQUIRED` honestly. The structural Verilog reader is
pragmatic, not a full SystemVerilog elaborator (see the known gaps below).

### 3. Tcl is bounded, never executed arbitrarily

A deterministic subset runs in the preprocessor: `set`/`unset`, `$NAME` /
`${NAME}`, `foreach`, `incr`, integer `expr`, `if/elseif/else`, a fixed safe
command-substitution set, and common list/string subcommands - all under
documented iteration, record, size and depth caps.

Everything else (`exec`, `source`, `proc`, unknown variables, UPF command
substitution) is **reported as `TCL_EXECUTION_REQUIRED`, not resolved**. This
is deliberate - deterministic and sandboxed - and remains a ceiling on input
variety for flow-generated UPF.

### 4. No physical, timing, or power analysis

Out of scope by design: no IR drop, EM, STA, DRC, LVS, LEC, or power
estimation. UPF-Insight validates **declared intent**, never implemented
behavior.

### 5. Known modelling gaps

Verified and recorded rather than hidden:

- SystemVerilog is parsed structurally, not elaborated: generate loops are not
  unrolled, package/interface/program bodies are masked, and parameter or macro
  widths are not evaluated. Every skipped construct is reported.
- Conditional compilation with a genuinely unknown macro keeps both branches
  (reported), because guessing the define would be worse.
- Many modeled option values are carried on the model but not yet consumed by
  a rule (e.g. `-include_scope`, `-source`/`-sink`, `map_*` payloads,
  `add_pst_state -is_directed`/`-complete`).
- `add_power_state` is deprecated in IEEE 1801 and still flagged by UPF-005;
  it is modeled into `supply_states`, not given full PST semantics.

## Command surface

```
upf-insight check FILE...        # validate; --format text|json|junit
upf-insight model FILE...        # emit the object graph
upf-insight pst FILE...          # power-state table analysis
upf-insight coverage FILE...     # coverage gaps
upf-insight relations FILE...    # domain relation matrix
upf-insight analyze FILE...      # one-shot end-to-end + HTML report
upf-insight diff OLD NEW         # semantic diff
upf-insight generate             # scaffold flat or hierarchical UPF
upf-insight rules list|show|audit# rule registry
upf-insight quality              # mutation corpus self-check
upf-insight batch check DIR      # directory sweep
upf-insight lint|convert FILE    # style + format conversion
upf-insight web                  # local workspace UI
```

Exit codes: `0` pass · `1` gate failed · `2` invalid invocation · `3` engine
failure. `--gate`/`--baseline` apply policy to CI pipelines.

## Evidence quality

| Property | Status |
|---|---|
| Test suite | 836 passing |
| Regression fixtures | 10 named UPF files, one per real-world defect found |
| Mutation corpus | 42/42 seeded defects detected (100% recall) |
| Mutation precision | **0.57** — the engine fires on 43% of its own findings |
| Shipped-corpus FP rate | **0%** (0 of 21 findings) |
| Parse-stage findings (AnyCore) | **0** — grammar layer attributable, not asserted |
| Confirmed FP (AnyCore, per-file) | **0 of 328** (0.0%); 210 ambiguous/needs-review + 118 cross-file refs remain |
| Findings adjudicated | **0%** - labels file is empty; the adjudication workflow ships but no ground-truth labels exist yet |
| Cascade / duplicate rate | 35.4% of findings share a subject |
| Registry/handler parity | exact, audit-clean |
| Determinism | byte-identical on repeat runs, incl. both external corpora |
| Design-aware layer | exercised against a Yosys-synthesized netlist |
| Stage attribution + evidence | every finding carries `stage` and `evidence` |

**There is deliberately no single accuracy or precision number.** Nearly half of
the corpus findings are UNRESOLVED — adjudicated as neither true nor false —
and no independent UPF oracle exists in this environment (OpenSTA and Surelog
are absent). A rate computed by folding unresolved findings into either class
would be meaningless, so none is published.

What *is* established: the grammar layer no longer invents findings (PARSE
stage = 0 on 37 files of production UPF), output is byte-identical across runs,
and the source corpora are provably unmodified. What is not: whether the
surviving semantic findings are correct. That is the open work.

## Who should use it

**Yes, for:** exploring a UPF file quickly; learning what a power intent
actually declares; finding semantic issues (crossing coverage, always-on
controls, PST contradictions) in a file you control; CI reporting once the
parser gaps are closed.

**Not yet, for:** gating a real project; any flow where a false error costs a
designer's trust; design-aware verification requiring netlist crossing
analysis.