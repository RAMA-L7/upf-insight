# Project-Aware External Validation

> **Document kind:** validation method. Applies to
> `scripts/validate_external.py --mode files|closure|manifest`.
> Companions: `REAL_WORLD_REPORT.md` (measured numbers),
> `docs/upf/PROJECT_MANIFEST.md` (manifest schema).

A corpus of UPF files is not a pile of independent documents. A top file
`load_upf`s children into named scopes, a child declares supplies the parent
connects, and a design may ship several *alternative* tops that must never be
validated together. Validating each file alone measures the files; it does not
measure the project. These modes make the distinction explicit instead of
silently mixing the two.

---

## 1. The three modes

### `files` (default, unchanged)

Each file is validated alone, exactly as before project modes existed. The
JSON/text output is byte-identical to the previous harness.

Use it when you want per-file localization: a parse failure, a brace artifact
or a malformed command is reported against the file that contains it, and
every file is covered even if no top-level file reaches it.

Its blind spot is composition: a file that references a scope or supply
declared by a `load_upf` child sees an incomplete model, so cross-file
findings are manufactured.

### `closure`

For each **root** file - a file no other file in the corpus loads - the root
and its transitive `load_upf` closure are composed and validated **once as a
project**. Projects are derived from the files' own `load_upf` edges; no
composition is guessed or hand-written.

The per-file pass still runs, and both sets of numbers are reported side by
side. Use it to measure how much of a corpus's finding count is a per-file
artifact and how much survives real composition.

### `manifest`

Exactly the files composed by `--manifest PATH` are validated as one project.
The manifest loader owns composition: paths relative to the manifest, declared
order preserved, duplicates dropped, optional recursive `load_upf` expansion
(`resolve_loads`), bounded and cycle-safe. See
`docs/upf/PROJECT_MANIFEST.md` for the schema.

Use it when the composition is a team decision rather than something derivable
from the files: alternative configurations (`power_spec.upf` vs
`power_spec_alt.upf`), partitioned per-block sets, or a design whose top file
does not load every block. A manifest is corpus-independent; `--corpus` then
only supplies provenance when one corpus is named.

```bash
python scripts/validate_external.py --corpus anycore                  # files
python scripts/validate_external.py --corpus anycore --mode closure   # closure
python scripts/validate_external.py --mode manifest --manifest design.json
```

`--load-set` is still available: it validates the whole corpus as one blunt
load set, alternatives included. It is kept for historical comparability, not
as the recommended mode.

---

## 2. What closure derives, and its bounds

1. The corpus is scanned with the same bounded loader the manifest uses
   (`MAX_LOAD_DEPTH` = 16, `MAX_LOAD_FILES` = 512), each file exactly once.
2. A `load_upf` child resolves **relative to the file that loads it**. A
   repeated load is de-duplicated; a missing child is reported and left to
   UPF-100, never invented; a Tcl-expression argument (`$child.upf`) is
   recorded as `unresolved` and not opened.
3. A root is a file with no incoming edge from another file. A self-load is
   not an incoming edge.
4. Cycles terminate: expansion is bounded and an ancestor is reported as
   `cycle`, never followed forever. In a pure cycle there is no root, so the
   first uncovered file becomes the root of an extra project. Every corpus
   file is validated at least once.
5. `files_covered` counts each file **once**. `files_in_closures` counts file
   slots, so a child shared by two projects is visible as validated twice
   rather than hidden.
6. Two aggregates are reported: **raw** (sum over projects - a shared child
   contributes in each) and **unique** (one entry per `(file, rule, message)`,
   keeping the largest occurrence count). The unique view is a comparison aid
   for the per-file delta; it never replaces the raw totals.

---

## 3. Read-only and determinism

- Every UPF file touched - corpus files and closure children outside the
  corpus glob - is SHA-256 hashed before and after the whole run (including
  the determinism second pass). `source_integrity.unmodified` is the verdict;
  `files_hashed` and a digest-of-digests identify the input set.
- Output is sorted and carries no timestamps or hash-order dependence.
- `--verify-determinism` runs the full pass twice and compares per-file
  results, and per-project results in closure mode.

---

## 4. Honesty rules

These are part of the method, not advice:

1. **A project run is not a license to ignore per-file resolution
   problems.** If a finding disappears only because the whole project was
   loaded, say which composition resolved it. If it persists, the project did
   not resolve it - do not reclassify it as genuine just because the mode is
   "project".
2. **Never hide the per-file numbers.** Closure mode always reports both;
   a project figure alone is not a result.
3. **Never fabricate a manifest.** Closure is derived from the files' own
   edges. A manifest is a declared composition and must be authored and
   reviewed by the team that owns the design.
4. **Do not compare raw project totals to per-file totals as if the
   denominators matched.** Shared children can be counted in several
   projects; use the unique view for that comparison and label it.
5. **A finding that survives composition is not automatically a true
   positive.** It may still be a rule defect, or need a netlist. The category
   classifier is unchanged by mode.

### Measured example (AnyCore, 37 files, 2026-12-17)

| Mode | Findings | FP | UPF-024 | UPF-097 | UPF-100 |
|---|---|---|---|---|---|
| files (37 runs) | 331 | 0 | 118 | 14 | 30 |
| closure (12 projects) | 335 raw / 335 unique | 0 | 100 | 2 | 0 |

- **UPF-100** is the pure per-file artifact: 30 -> 0, because the loaded child
  is finally part of the validated input set.
- **UPF-097** drops 14 -> 2, but part of that drop is the unique view, not
  resolution: composed-run findings carry no file, so identical messages from
  different projects merge there. The raw totals are authoritative.
- **UPF-024** drops 118 -> 100. The remaining targets are hierarchical
  instance-port paths (`renDis/PIPEREG[1].renDisReg/VDD`) that need a netlist,
  not another UPF file. Only the genuinely cross-file ones vanished.
- Total findings rise slightly (331 -> 335): other rules inspect cross-file
  structure that a single file cannot show. Project mode is not a way to make
  the count smaller.

---

## 5. Limitations

- Only literal `load_upf` paths are followed. Tcl-generated paths are
  `unresolved` by design and are not opened.
- Closure order is the root followed by breadth-first discovered children -
  not the exact textual position of each `load_upf` command. Scope mapping is
  still established before a child's content is entered, but a design whose
  semantics depend on interleaving parent and child commands may not be
  reproduced exactly.
- A shared child is validated in each project that loads it; its findings
  appear once per project in the raw aggregate.
- Without a netlist, UPF-097 and the design-aware rules remain
  NETLIST_REQUIRED in every mode.
- A manifest is only as honest as its author: a stale manifest validates a
  design that no longer exists. The report prints the composed file list so
  that can be checked.
