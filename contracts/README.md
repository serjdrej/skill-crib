Schema: `contracts/<name>.schema.json`.
Examples: `contracts/examples/<name>/valid-*.json` and `contracts/examples/<name>/invalid-*.json`.
Every schema needs at least one invalid example.
The validator discovers schemas and examples by path rather than by a list.

**The contracts require format assertion.** A validator must assert `format`,
as the test harness does with `Draft202012Validator.FORMAT_CHECKER`. The
`utc_timestamp` definition in `lock.schema.json` combines `date-time` with
a pattern for UTC with a `Z`. Importer state records also reuse this
definition. Format assertion rejects impossible dates such as November 31 in
`examples/index/invalid-built-at-format.json`.

## Stage 2 files

| Schema | File |
| --- | --- |
| [config](config.schema.json) | `<state_root>/config.json`, the local library registry |
| [index](index.schema.json) | `<state_root>/libraries/<key>/index.json`, derived search terms and content digests |
| [aliases](aliases.schema.json) | `libraries/<key>/aliases.json` under the state root or an export archive |
| [eval-queries](eval-queries.schema.json) | The user-supplied file for `skill-crib eval --library <dir> --queries <file>`, with positive and unanswerable cases |

## Stage 3 files

These paths are relative to `<state_root>/libraries/<key>/`.

| Schema | File |
| --- | --- |
| [intent-journal](intent-journal.schema.json) | `journal/src-<source_id>.json`, one journal per source, at most 16 MiB |
| [lock-published](lock-published.schema.json) | `lock.published`, the first-publication marker beside `sources.lock.json` |
| [fetch-record](fetch-record.schema.json) | `review/<source_id>@<revision>/.fetched.json`, the status of a fetch attempt |
| [library-lock](library-lock.schema.json) | `library.lock`, diagnostic metadata for the OS lock holder |

Journal before-image bytes are in `journal/src-<source_id>.before/<sha256>`.
The live [review manifest](review-manifest.schema.json) is in
`manifests/src-<source_id>.json`.

Files under `examples/<name>/cross-checked/` pass JSON Schema validation.
The cross-schema tests assert the named rule for each `invalid-*.json` and
an empty violation list for each `valid-*.json`. The journal has document
cross-rules in [`src/skill_crib/rules.py`](../src/skill_crib/rules.py).
The other three Stage 3 schemas have schema-only document validation.
