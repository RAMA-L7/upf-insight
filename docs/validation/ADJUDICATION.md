# External-corpus adjudication

How the `ambiguous/needs-review` bucket from `scripts/validate_external.py`
becomes labeled, reproducible evidence. Tool:
`scripts/adjudicate_external.py`.

## Why this exists

`validate_external.py` puts every finding in exactly one category. The
category-based false-positive rate counts only the buckets that are *known*
false positives (parser failure, normalization failure, validator defect).
Everything no predicate claimed lands in `ambiguous/needs-review`.

That bucket is **unclassified**, not verified-correct. AnyCore currently
reports **328 findings**: 0 confirmed false positives, 210
`ambiguous/needs-review` and 118 `ambiguous/per-file-cross-file-reference`.
The 0% FP rate is therefore a floor on the error rate, not a measure of
correctness: nothing is known about those 328 findings.

Adjudication is the human review loop that closes that gap. A machine may
sort, dedupe, join and count, and `triage` may *propose* a label when the
evidence proves a finding cannot be decided - but only a reviewer assigns a
label, and a proposal is never counted as one.

## Finding identity

A finding's identity is exactly:

```
(file, rule, message_sha256)
```

| Part | Value |
|---|---|
| `file` | exactly as the finding reports it (file name in per-file mode; the engine-attributed path in load-set mode; `""` when there is no provenance) |
| `rule` | the rule code, e.g. `UPF-041` |
| `message_sha256` | SHA-256 of the message string, hex, lowercase |

**What is hashed.** Exactly the `message` string as the engine emitted it,
encoded as UTF-8, with no transformation:

```python
hashlib.sha256(message.encode("utf-8")).hexdigest()
```

No strip, no case folding, no whitespace collapsing, no number or identifier
normalization, no trailing newline. `"m"`, `"m "` and `"M"` are three different
messages and therefore three different identities.

**What is not part of the identity.** Line numbers (they move when unrelated
source shifts), severity (it is calibrated separately), and occurrence count.
Identical findings collapse into one review item that carries an occurrence
`count`, so 40 copies of the same message in one file are one thing to review,
not 40.

**Consequence.** Two findings that share file, rule and message are
indistinguishable evidence: a reviewer cannot label one without labeling the
other. That is why they are one identity; it is a property of the data, not a
shortcut.

## Labels file format

JSON Lines (JSONL): one JSON object per line, UTF-8. The canonical file is
`docs/validation/external_labels.jsonl`. The writer emits sorted keys with no
BOM; a leading BOM is tolerated when reading files edited on Windows.

Machine proposals use the same schema in a separate file,
`docs/validation/external_labels.proposed.jsonl`, with
`reviewer: "auto-triage"` (see [Triage](#2-triage-machine-proposals)).

```json
{"date": "2026-12-16", "file": "ActiveList.upf", "label": "genuine", "message_sha256": "59bb9704cd3a76e0288ec9ec88183acaf4d0af9a3907f5e80c529e08b618a731", "note": "isolation supply is switchable; PST confirms it powers down", "reviewer": "reviewer-id", "rule": "UPF-010"}
```

| Field | Required | Meaning |
|---|---|---|
| `file` | yes | identity file, exactly as the finding reported it (may be `""`) |
| `rule` | yes | identity rule code (`UPF-NNN`) |
| `message_sha256` | yes | identity hash: 64 lowercase hex characters |
| `label` | yes | one of `genuine`, `defect`, `ambiguous`, `accepted` |
| `note` | no | why the label was chosen; the evidence a later reviewer needs |
| `reviewer` | no | who decided |
| `date` | no | `YYYY-MM-DD`, the day the label was written |

Unknown fields are rejected, as are malformed hashes (uppercase hex is
malformed) and unknown label values. A canonical labels file may contain at
most one record per identity; duplicates are an error, not "last one wins".

## Label vocabulary

| Label | Definition |
|---|---|
| `genuine` | The finding reports a real issue in the UPF. |
| `defect` | The finding is wrong because of an engine or rule defect (a false positive). |
| `ambiguous` | Reviewed, but the available evidence cannot decide. Stays visible. |
| `accepted` | A known limitation or advisory accepted as-is. **Not** a claim that it is genuine. |
| *(absent)* | **Unlabeled** - not reviewed. Never a pass. |

`accepted` exists so a reviewer can acknowledge a support-boundary advisory
without pretending it is a defect in the UPF or a true positive.

A **proposal** is not a label. It is an `ambiguous` suggestion written by
`triage` to a separate file, carrying `reviewer: "auto-triage"`. It is never
counted in the label table, never enters labeled precision, and disappears when
the reviewed record is merged (or the identity leaves the queue).

## Workflow

```
export -> triage -> review -> label -> merge -> report
```

### 1. Export the review queue

```bash
# Run the harness for a corpus (slow: one CLI run per file) ...
python scripts/adjudicate_external.py export --corpus anycore -o queue.jsonl

# ... or consume an already-saved harness report
python scripts/validate_external.py --corpus anycore --json -o report.json
python scripts/adjudicate_external.py export --from-json report.json -o queue.jsonl
```

The queue is JSONL, one record per identity, sorted by
`(file, rule, message_sha256)`:

```json
{"category": "ambiguous/needs-review", "count": 1, "file": "ActiveList.upf", "message": "Supply 'SW_PG_PRF_Active_Free_2/vout' is referenced but never defined as a net, port or set.", "message_sha256": "59bb...", "rule": "UPF-010", "severity": "error"}
```

`category` is the existing `classify()` bucket, included as a hint only.
Export never writes a `label` field: it cannot label a finding, even by
accident. A per-rule identity/occurrence summary is printed to stderr, so
stdout stays a clean JSONL stream.

### 2. Triage (machine proposals)

```bash
# Recover each finding's support by re-running the corpus in-process (read-only)
python scripts/adjudicate_external.py triage --queue queue.jsonl --corpus anycore \
    -o docs/validation/external_labels.proposed.jsonl

# ... or join precomputed support evidence
# (JSONL: file, rule, message_sha256, support) when the corpus is absent
python scripts/adjudicate_external.py triage --queue queue.jsonl --support support.jsonl
```

Triage is the only machine step that may write a `label` field, and it writes
it to `external_labels.proposed.jsonl`, never to the canonical labels file. A
proposal is always `ambiguous` - the one verdict that says "the evidence cannot
decide" - and is made only when the reason is provable from existing evidence:

| Proposable | Why |
|---|---|
| finding support `NETLIST_REQUIRED` | the check needs a netlist/RTL to be definitive |
| finding support `PARTIAL` | advisory: no complete PST / switch semantics |
| file support `TCL_EXECUTION_REQUIRED` | part of the script was not executed, so semantic checks were skipped |
| `UPF-024` on a hierarchical target with no brace literal | per-file cross-file reference: the child scope is declared by `load_upf` in another file |

Everything else - including every finding with `VALIDATED` support - stays
unproposed and needs a human. Triage never proposes `genuine` or `defect`: a
machine can prove that evidence is missing, not that a finding is real or
wrong.

Proposal records use the label schema with `reviewer: "auto-triage"` and a
`note` naming the reason (the support status, or the cross-file reference).
They are sorted by identity and carry no generated date, so the file is
byte-deterministic. Identities already present in the canonical labels file are
skipped: a proposal never second-guesses a human verdict.

The harness report drops `Finding.support`, so `--corpus` re-derives it from
the same engine deterministically - one read-only per-file run - instead of
guessing it from the rule code. A finding whose identity does not reappear in
that run gets no support evidence and stays unproposed.

### 3. Review

Read the message, then the source construct it names. The category is a hint,
not a verdict: a `normalization-failure` may still hide a real issue and an
`ambiguous` finding may be a genuine defect. Remember `count`: one line can
stand for many occurrences. A triage proposal is a starting point, not a
review: accept it, change it, or drop it.

### 4. Label

Copy the records you reviewed into a working file (e.g. `reviewed.jsonl`) and
add `label`, `note`, `reviewer`, `date`. Partial review is normal: keep only the
records you actually decided, and leave the rest out. Do not edit the queue in
place if you want to be able to re-export and compare.

To accept a triage proposal, either edit it in place and pass the file, or let
`merge` read the proposal file explicitly:

```bash
python scripts/adjudicate_external.py merge --from-proposals --queue queue.jsonl
```

`--from-proposals` is the reviewer's explicit statement that the proposals were
reviewed; `merge` never reads the proposal file on its own, and the flag
requires `--queue` so a proposal is only accepted against the queue it was made
from.

### 5. Merge into the canonical labels file

```bash
python scripts/adjudicate_external.py merge reviewed.jsonl --queue queue.jsonl
```

Options: `--labels PATH` (canonical file, default
`docs/validation/external_labels.jsonl`), `--from-proposals [PATH]` (default
`docs/validation/external_labels.proposed.jsonl`), `--replace`, `--dry-run`.

Merge is deliberately conservative:

- **Schema errors** (unknown label, malformed hash, unknown field) abort the
  merge of that file with the offending file:line; nothing is written.
- **Exact duplicate identities** collapse into one record and are reported
  with their multiplicity.
- **Conflicts** - same identity, different content (label, note, reviewer or
  date) - block the write and exit 1. `--replace` lets the incoming record win.
  A human verdict is never silently overwritten.
- **Stale or mismatched records** - identity not in `--queue`, or a
  `message_sha256` that does not match the queued finding - are rejected and
  reported; valid records from the same file are still merged. Exit code is 1
  so the rejection is not lost in a log.
- The canonical file is rewritten sorted by identity, so the same set of labels
  always produces the same bytes.

### 6. Report

```bash
python scripts/adjudicate_external.py report --from-json report.json
python scripts/adjudicate_external.py report --corpus anycore --json

# the same join, alongside the category-based FP rate in the harness
python scripts/validate_external.py --corpus anycore \
    --labels docs/validation/external_labels.jsonl
```

Per-rule counts (`genuine`, `defect`, `ambiguous`, `accepted`, `unlabeled`) and
a separate `proposed` column, then:

```
RULE         TOTAL  GENUINE  DEFECT  AMBIGUOUS  ACCEPTED  UNLABELED  PROPOSED
...
TOTAL          328        0       0          0         0         53       275
labeled precision: n/a (no genuine/defect labels yet)
coverage: 0 of 328 findings labeled (0.0%); 53 unlabeled are NOT counted as genuine
proposed: 275 awaiting review (ambiguous 275) - never counted as labels; 53 finding(s) have no evidence-based proposal
```

**Proposed is not a label.** A proposal fills only the slot a real label would
occupy: it is excluded from `by_label`, from labeled precision and from the
coverage numerator, so `TOTAL = genuine + defect + ambiguous + accepted +
unlabeled + proposed`. A proposal on an identity that already has a canonical
label is reported as superseded, and a proposal matching no current finding is
reported as stale - it is never transferred to another identity.

**Labeled precision** is `genuine / (genuine + defect)`. `ambiguous`,
`accepted`, `proposed` and `unlabeled` are excluded from the denominator and
stay visible in the table. With no decidable labels the precision is `n/a`, not
`0%` or `100%`. The report also lists labels that match no current finding
(orphans): a label is tied to an exact message hash, so when the engine changes
a message the old label stops applying instead of silently following the
finding.

`validate_external.py --labels` adds the breakdown next to the existing
category-based rate and leaves that rate untouched. Without `--labels`, the
text output is unchanged; JSON output is additive (a per-file
`finding_identities` list, needed to join labels).

### Current AnyCore numbers (2026-12-17)

After re-exporting the queue and running `triage --corpus anycore`:

| Bucket | Identities |
|---|---|
| queue total | 328 |
| proposed | 275 |
| - per-file cross-file reference (`UPF-024`) | 118 |
| - support `NETLIST_REQUIRED` | 115 |
| - support `PARTIAL` | 39 |
| - support `TCL_EXECUTION_REQUIRED` | 11 |
| left for human review | 53 |
| canonical labels (reviewed) | 0 |

The reason counts overlap (a finding can be both cross-file and in a
Tcl-incomplete file), so they sum to more than the 275 distinct proposals. The
53 unproposed findings are `UPF-100` 27, `UPF-030` 12, `UPF-034` 6, `UPF-022` 2,
`UPF-025` 2, `UPF-043` 2, `UPF-086` 2. No label is invented for them.

## Honesty rules

- **No automatic labeling.** Export, merge and report never assign a label
  from a category, a rule, or a previous run.
- **A proposal is not a label.** Triage may propose only `ambiguous`, only
  from provable evidence, and only into the separate proposal file. It never
  proposes `genuine` or `defect`, and its output is never counted as reviewed.
- **Unlabeled is not a pass.** A finding with no label is unknown. It is never
  counted as genuine, and it is never counted as a defect either.
- **`ambiguous` is not a pass.** It records that a reviewer looked and could
  not decide; it stays in the table.
- **An empty labels file is zero evidence, not zero defects.**
- **A label applies to one exact identity.** If the message text changes, the
  hash changes and the label becomes an orphan - reported, never transferred.
- **The corpus is read-only.** Labels are kept in this repository; no external
  UPF file is ever modified.

## Determinism

- The hash is exact and depends only on the message bytes.
- Export sorts by identity; canonical labels and proposals are stored sorted by
  identity.
- `_write_jsonl` emits `json.dumps(..., sort_keys=True)`, so the same records
  always produce the same bytes.
- The only date in the format is the reviewer-entered `date` field; no
  timestamps are generated (triage emits none).
