# snakemake-storage-plugin-grist

A Snakemake storage plugin that uses a Grist table in two ways:

- as an **input**: a *snapshot* of chosen columns;
- as an **output**: an *upsert* of chosen columns.

It is built for a table that two owners share. The **pipeline** owns some columns and only ever writes those. A
**person** owns the others and edits them in the browser; the pipeline only ever reads those.

- Snakemake reruns the readers only when the person's columns change in content.
- It reruns a push only when the pipeline's columns differ from what was last stored.
- Building the DAG, `-n` included, sends only GET requests to Grist.

## Usage

```python
storage grist:
    provider="grist",
    url="https://grist.numerique.gouv.fr",

SNAP = "snapshot/DOC/Revue?key=ordre&cols=Roles,S,Raison,Probleme&nonempty=Roles,S,Raison"
UPS = "upsert/DOC/Revue?key=ordre&cols=ordre,texte,Importe&guard=Roles,S,Raison&frozen=texte"

rule grist_all:  # a root target, outside the default `all`
    input: storage.grist(UPS), "state/pull.json"

rule pull:
    input: storage.grist(SNAP)
    output: "state/pull.json"   # a content-bearing receipt, byte-stable when nothing changed
    ...

rule push:
    input: "data/file.csv", "state/pull.json"
    output: storage.grist(UPS)  # the rule writes {"rows": [...]} here
    ...
```

The key never goes on the command line or in the config. Either point the plugin at a section of a SOPS document,
like sqlsink's `credentials`:

```python
workflow.storage_registry.register_storage(
    provider="grist", tag="grist", url="https://grist.numerique.gouv.fr",
    credentials="secrets/operator.sops.yaml#grist",   # the section holds `api_key: ...`
)
```

or export it, which takes precedence over the reference:

```sh
SNAKEMAKE_STORAGE_GRIST_API_KEY="$(passage show grist/api_key)" snakemake grist_all
```

## Credentials reference

`credentials` (or `SNAKEMAKE_STORAGE_GRIST_CREDENTIALS`) is `PATH#key.subkey`: the section of a SOPS document that
holds `api_key`.

- It is resolved **at the first request only**. A run that never talks to Grist (a dry run of a target without Grist
  objects, `snakemake -l`) needs neither sops, nor its age identity, nor the network.
- `sops --decrypt --output-type json --extract '["key"]' PATH` decrypts only the first key of the section, into
  memory. The binary is `$SNAKEMAKE_STORAGE_GRIST_SOPS`, default `sops` on PATH. Sops reads its age identity from its
  own environment (`SOPS_AGE_KEY_FILE`, `SOPS_AGE_KEY_CMD`, ...). A plaintext file is refused (sops finds no
  metadata).
- One decryption per file, mtime and section, per process.
- A relative `PATH` is relative to Snakemake's working directory.
- Errors name the file and the section, never a value. A failed resolution is an error even with
  `on_unreachable: assume-current`.
- A rule that calls Grist itself gets the same key from the provider: keep the instance `register_storage` returns
  and call `provider.api_key()` inside `run:`, never in params or config.

## Queries

```
snapshot/{doc}/{table}?key=K&cols=A,B,C&nonempty=A,B
upsert/{doc}/{table}?key=K&cols=K,A,B&guard=G,H&frozen=A
```

- `doc` is the document's id or `urlId`. `table` and the columns are Grist ids, not labels.
- `key` names one column.
  - **Rows with an empty key are outside the object**: they are never read, matched or written. Empty means null,
    `""`, or 0 in an `Int` or `Numeric` column. Example rows with no key stay out of both kinds of object.
  - Among the other rows, the key must be unique. The plugin refuses a table with duplicates.
  - Key values are sent in the column's Grist type: a local `"12"` goes to an `Int` column as `12`.
- **Empty cells**: null, `""`, `false` (an unticked box) and an empty ChoiceList (`null` or `["L"]`).
- `cols`: the columns the object covers. An upsert's `cols` must include its key.
- `nonempty` (snapshot only): a row is left out when every one of these columns is empty.
  - The default is every column in `cols` except the key. `nonempty=` keeps every row.
  - List only person-owned input columns here, never a formula or a trigger formula. Those are filled on untouched
    rows, and a push that adds open rows would then rerun the pull.
- `guard` and `frozen` (upsert only):
  - `guard` lists columns owned by someone else.
  - On a row where any `guard` column is filled, the upsert refuses to change a `frozen` column. The check runs on
    every row before anything is written, so one refused row means nothing is written.
  - `frozen` is a subset of `cols`. Its default is every column in `cols` except the key.
- Snakemake accepts the `?`, `&` and `,` in a query. The local copy lives at
  `{kind}/{doc}/{table}/{sha256(params)[:12]}.json`, so they never reach the file system.

## Snapshot objects (input)

The local copy is JSON, with the rows sorted by key and values as the records API returns them (a ChoiceList stays
`["L", …]`):

```json
{"doc": "...", "table": "...", "key": "...", "cols": [...], "hash": "sha256:...", "rows": [...]}
```

- `hash` covers the rows, `key` and `cols`. The order of rows, of fields and of `cols` does not change it.
- `exists()` is true when the table has the key and every column of `cols`. A missing column raises an error naming
  it: run the document's setup step.
- `mtime()` is not the document's `updatedAt`. It is the time the plugin first saw the current hash, kept in the local
  state: it only moves when the content moves.

## Upsert objects (output)

The rule writes `{"rows": [{col: value, …}, …]}` to the output path. Every row has the key; a column outside `cols`
is an error. CSV is not accepted.

- A row may carry `"_update_only": true`. It then changes an existing row but never creates one (`noadd=true`).
- `store_object()`:
  1. GETs the columns and the records, checks that every column of `cols` and `guard` exists, then runs the guard.
  2. Sends only the rows whose `cols` differ from the remote, with `PUT …/records?noparse=true`. Records are batched
     by their set of fields and by `_update_only`, at most 500 per request.
  3. Never sends a column outside `cols`, and never sends DELETE. Remote rows missing from the local file are left
     alone; their count is logged.
  4. Records `{hash of the remote cols over the local keys, keys, since: now}` in the local state.
- `exists()` is true when the remote `cols`, over the recorded keys, still hash to the recorded value. Editing a
  pipeline-owned cell or deleting a row makes it false, and Snakemake reruns the push. Editing a person-owned column
  does not.
- `mtime()` is the recorded `since`.
- `remove()` does nothing: Snakemake removes the outputs of a failed job, and that must not touch the table.

## Settings

| Setting | Notes |
| --- | --- |
| `url` | Required, e.g. `https://grist.numerique.gouv.fr`. |
| `api_key` | Read from `SNAKEMAKE_STORAGE_GRIST_API_KEY` only. Sent only in the `Authorization: Bearer` header; never logged, never in an exception message or the state. Takes precedence over `credentials`. |
| `credentials` | `PATH#section` of a SOPS document whose section holds `api_key` (see above); `SNAKEMAKE_STORAGE_GRIST_CREDENTIALS`. Resolved at the first request. |
| `on_unreachable` | `error` (default) or `assume-current`: a snapshot keeps its recorded time and an upsert reports that it exists. For dry runs only. |
| `state_dir` | Default `.snakemake/storage-grist/`. |
| `max_requests_per_second` | Default 2, per server. |

- HTTP 401 or 403 gives an error naming the document and the `api_key` and `credentials` settings, without the key.
- HTTP 429 is retried with exponential backoff, then fails.
- A connection error or HTTP 502–504 counts as unreachable.

## State and planning

- One JSON file per query under `state_dir`, written atomically, and not rewritten when nothing changed.
- It is written while the DAG is built, on local disk only. A dry run that sees a new snapshot hash records it with
  the current time; the real run that follows still reruns, because times only move forward.
- The provider sends one records GET per table while the DAG is built. A snapshot and an upsert of the same table
  share it. An empty table costs one more GET, for its columns.

## Drift and non-target jobs

Snakemake rechecks a storage object's `exists()` for the inputs of the target job. With the usual shape, where a
no-output root target such as `grist_all` takes the upsert objects as inputs, an edit to a pipeline-owned cell reruns
the push without anything else; the Snakemake-level test covers it.

When an upsert or snapshot object sits deeper in the DAG, use `drift()` as a param:

```python
from snakemake_storage_plugin_grist import drift

rule push:
    output: storage.grist(UPS)
    params: drift=lambda wc: drift(UPS, {"url": config["grist"]["url"]})
```

The key is `api_key`, or `SNAKEMAKE_STORAGE_GRIST_API_KEY`, or the `credentials` reference (or
`SNAKEMAKE_STORAGE_GRIST_CREDENTIALS`); it is resolved only when the query has a state entry.

It sends only GET requests and always returns `"ok"` (a nonce would look like a change to Snakemake's params
trigger). When the remote differs from the state, it deletes the query's state entry, so the object reads as missing
or newer.

## Limits

- Nothing transactional spans several storage objects (or tables).
- Within one run, Snakemake reruns every dependent of a rerun job. A byte-stable receipt is what keeps the *next* run
  from doing anything.
- Out of scope: creating documents, tables, columns and formulas; access rules; deleting rows; per-row authorship;
  attachments.

## Tests

```sh
pytest -q -c grist/pyproject.toml grist/tests
```

No test needs the network. `tests/test_snakemake.py` runs Snakemake as a subprocess against a fake Grist served on a
local `http.server` thread.
