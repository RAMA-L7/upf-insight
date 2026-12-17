# Project Manifests

> **Document kind:** CLI and composition reference. Applies to
> `upf-insight check --manifest`.

A manifest says **which files compose one design**. It turns a directory of
UPF files into a project: the declared files in load order, optionally plus
the `load_upf` children they reference.

This is not a netlist and not a proof of correctness. It only removes
ambiguity about *what was validated*: a clean run still means "no rule
violations on this composed input set", not "low-power closure".

---

## 1. Why a manifest instead of `check FILE [FILE...]`

Real corpora are rarely one flat set of files that all belong together:

- **Composition corpora** - a top-level UPF that pulls block UPFs in through
  `load_upf`. Validating only the top file leaves the children unresolved
  (UPF-100, plus cross-scope reference errors). Validating every file on the
  command line can work, but only if you list them in the right order.
- **Alternative / partitioned corpora** - several files that describe
  *different* configurations of the same design (e.g. `power_spec.upf` and
  `power_spec_alt.upf`, or per-partition files that each redeclare the
  top-level supplies). Passing all of them at once invents duplicate
  definitions and conflicts that do not exist in any single design.

A manifest records the composition decision once, next to the design, so
every engineer and every CI job validates the same set in the same order.

---

## 2. Schema

```json
{
  "name": "soc",
  "design_top": "soc_top",
  "files": ["top.upf", "blocks/cpu.upf", "blocks/sram.upf"],
  "resolve_loads": true
}
```

| Key | Required | Type | Meaning |
|---|---|---|---|
| `files` | yes | list of strings | UPF files composing the design, in load order. Non-empty. |
| `name` | no | string | Human label for the project (shown in output, default `""`). |
| `design_top` | no | string | Project-level design top. Overrides `set_design_top` declared inside the files. |
| `resolve_loads` | no | boolean | Append `load_upf` children recursively (default `false`). |

Rules:

- Paths are **relative to the manifest file**, not the current directory.
  Absolute paths are rejected so a manifest stays portable.
- Every declared file must exist and be a regular file.
- Declared order is preserved; duplicates are dropped keeping the **first**
  occurrence (`./a.upf` and `a.upf` are the same file).
- Unknown keys are errors, not silently ignored - a typo like `"file"`
  would otherwise compose nothing and look valid.
- Entries are plain strings. There is no per-entry metadata: a label or role
  that no analysis consumes would be decoration, not evidence.
- The file is UTF-8 (an optional BOM is accepted).

Malformed JSON, a missing declared file, a wrong type or an absolute path
makes the invocation invalid: the CLI prints every error and exits **2**.

---

## 3. `load_upf` resolution

With `"resolve_loads": true`, every `load_upf` reference found in the
composed files is followed:

1. The child path resolves **relative to the file that loads it** (IEEE 1801
   load semantics), not relative to the manifest or the working directory.
2. The child is appended after the files already in the set, in the order the
   `load_upf` commands appear. Each file is scanned exactly once.
3. A child that is already part of the set is reported as
   `already-loaded` and not added twice.
4. A child that is an ancestor of itself is reported as `cycle` and not
   followed - resolution always terminates.
5. Expansion is bounded: `MAX_LOAD_DEPTH` (16 nested loads) and
   `MAX_LOAD_FILES` (512 composed files). Hitting a bound is reported as
   `depth-limit` / `count-limit`, never a hang.
6. A child that does not exist is reported as `missing` and **not**
   invented. UPF-100 ("Loaded UPF file missing") remains the rule that
   reports it.
7. A `load_upf` argument that is a Tcl expression (`$child.upf`) rather than
   a literal path is reported as `unresolved` and not opened.

The resolution report is part of the command output:

```text
MANIFEST  soc design_top=soc_top: 4 file(s); loads: 3 resolved
```

Each entry carries `parent`, `requested`, `resolved`, `status` and `detail`
in JSON output. Statuses: `resolved`, `already-loaded`, `missing`, `cycle`,
`unresolved`, `depth-limit`, `count-limit`.

### Relationship to UPF-100

UPF-100 compares the `load_upf` argument *as written* against the basenames
of the validated input files. Resolving loads puts the children into the
input set, so a `load_upf child.upf` stays quiet. A `load_upf
blocks/child.upf` is still reported by the current rule even when the file
was resolved, because the rule matches basenames - the resolution report
shows the file *was* included, so the finding can be read as a naming
mismatch rather than a missing file.

---

## 4. CLI

```text
upf-insight check --manifest design.json [--format text|json|junit]
                                        [--netlist design.json]
                                        [--rule UPF-040] ...
```

`--manifest` composes the input set and **cannot be combined with FILE
arguments** - pass one or the other. Combining them is rejected with exit 2
rather than silently merging two different input sets.

Exit codes are unchanged:

| Code | Meaning |
|---|---|
| `0` | check passed (no errors) |
| `1` | check failed (errors, or a failing gate) |
| `2` | invalid invocation (bad manifest, missing file, bad flag) |
| `3` | engine failure |

Plain `upf-insight check FILE [FILE...]` behaves exactly as before.

---

## 5. Worked example

`tests/examples/hierarchical` is a small composed design: `top.upf` loads
`core_a.upf`, `core_b.upf` and `sram.upf`.

```json
{
  "name": "hierarchical",
  "design_top": "top",
  "files": ["top.upf"],
  "resolve_loads": true
}
```

```console
$ upf-insight check --manifest hierarchical/design.json
MANIFEST  hierarchical design_top=top: 4 file(s); loads: 3 resolved
UPF-Insight - deterministic power-intent validation
...
Summary: 0 error(s), 17 warning(s), 2 info(s) - PASS
```

Without `resolve_loads`, only `top.upf` is validated and UPF-100 appears
three times (one per unresolved child). With it, the four files are one
project and UPF-100 is silent for the resolved children.

The same JSON output (deterministic, no timestamps) adds the composition
report:

```json
"manifest": {
  "path": ".../design.json",
  "name": "hierarchical",
  "design_top": "top",
  "resolve_loads": true,
  "files": [".../top.upf", ".../core_a.upf", ".../core_b.upf", ".../sram.upf"],
  "loads": [{"parent": ".../top.upf", "requested": "core_a.upf",
             "resolved": ".../core_a.upf", "status": "resolved", "detail": ""}],
  "load_counts": {"resolved": 3},
  "errors": []
}
```

---

## 6. Non-goals

- A manifest does not merge alternative configurations - it selects one.
- It does not verify that the selected files describe the same design
  revision; that remains an engineering review.
- It does not replace a netlist: design-aware rules (UPF-080..084) still
  need `--netlist`.
