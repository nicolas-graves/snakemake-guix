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
upsert/{doc}/{table}?key=K&cols=K,A,Propose&guard=G&frozen=&absent=Propose:false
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
  - `frozen` is a subset of `cols`. Its default is every column in `cols` except the key; `frozen=` freezes
    nothing.
- `absent=Col:value[,Col:value…]` (upsert only, 0.3.0): marks the remote rows that the build dropped, instead of
  deleting them (see below).
  - Each `Col` is in `cols`, is not the key, is not given twice, and is not `frozen`. As `frozen` defaults to every
    column but the key, a query with `absent` usually passes `frozen=` or an explicit list.
  - `value` is `true`, `false`, `null`, a JSON number, or else a string taken as is (URL-encoded in the query, and
    without `,`). It is coerced to the column's Grist type at push time; a Text or Choice column gets the
    value as written (`Etat:12` sends `"12"`), except `null`.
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
  3. With `absent`: every remote row with a non-empty key that is not in the local file gets each `absent` column
     set to its value, when it differs. Only those columns are sent, with `noadd=true`, after the normal rows. A key
     in the local file is never touched by `absent`, and rows with an empty key stay outside.
  4. Never sends a column outside `cols`, and never sends DELETE. Without `absent`, remote rows missing from the
     local file are left alone.
  5. Logs the counts: rows added, changed, marked absent, brought back (a key whose remote row held the `absent`
     values and that is local again), unchanged, and the other remote rows not in the local file.
  6. Records `{hash of the remote cols over the local keys, keys, absent, since: now}` in the local state (`absent`
     only when the query has it, in the columns' types).
- `exists()` is true when the remote `cols`, over the recorded keys, still hash to the recorded value, and, with
  `absent`, every remote row outside those keys still holds the recorded `absent` values. Editing a pipeline-owned
  cell, deleting a row, or ticking an absent row by hand makes it false, and Snakemake reruns the push. Editing a
  person-owned column does not.
- `mtime()` is the recorded `since`.
- `remove()` does nothing: Snakemake removes the outputs of a failed job, and that must not touch the table.

### Example: marking the rows a build dropped

A workbook keyed on a Text column `Cle`, whose reviewer owns `Avis`, `Etiquette_proposee` and `Commentaire`:

```python
UPS = ("upsert/DOC/Propositions?key=Cle&cols=Cle,Effectif,Part,Propose"
       "&guard=Avis,Etiquette_proposee,Commentaire&frozen=&absent=Propose:false")

rule push_propositions:
    input: "data/propositions.json"
    output: storage.grist(UPS)  # every row is written with "Propose": true
```

- A key that the build no longer produces keeps its row, its figures and the reviewer's answers; only `Propose`
  is unticked.
- A key that comes back is ticked again by the normal upsert, and counted as brought back.
- Someone who ticks an unticked row by hand makes `exists()` false: the next run unticks it again.

### Attachments

Since 0.4.0, an upsert fills a column of type `Attachments`. In the local rows, its cell is a list of local file paths;
`null` or `[]` empties it:

```json
{"rows": [{"Cle": "svg", "Capture": ["grist/captures/svg.png"]}, {"Cle": "cache", "Capture": null}]}
```

- **A relative path starts at Snakemake's working directory**, not at the JSON file. List the files among the inputs of
  the push rule: that is what reruns it when an image changes.
- A file is uploaded as `svg-1a2b3c4d5e6f.png`, with the first 12 hex digits of the sha256 of its content. Cells are
  compared, and the state is hashed, by these names, never by attachment ids. So an unchanged file is not uploaded again
  and changes nothing; a changed one is, and changes its cell. In the name, control characters and `"`, `\`, `%`, `&`
  become `_`.
- A name that the document already has is reused, in any table of the document. The order of the files counts.
- Every file is read before anything is written: an unreadable one is an error. The uploads come next, one file per
  request, then the rows.
- The server sets the largest file size (`GRIST_MAX_UPLOAD_ATTACHMENT_MB`; 10 MiB on `grist.numerique.gouv.fr` in
  December 2026) and answers HTTP 413 above it. No row is written then.
- The plugin never deletes an attachment. Grist itself drops those that no cell has used for 7 days.
- Planning sends one more GET per document, for the names. Reading the upsert object back gives the names.
- A snapshot keeps the cell as the records API returns it: `["L", id, …]`.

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

### Firewalls

Redirects are never followed. A firewall in front of Grist (Imperva/Incapsula on `grist.numerique.gouv.fr`) answers a
request without its cookies with a 302 to the same URL, an HTML « Loading » page and `Set-Cookie`. Following it would
turn a `PUT` into a `GET` without its body, which looks like a success. So a 3xx on Grist's own host means « not
applied »: the client resends the same method, URL and body through the same session, which now carries the cookies,
with a short backoff, up to 5 times, then fails naming the method, the path and the status. A redirect to another host
is an error.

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
  downloading or deleting attachments.

## Tests

```sh
pytest -q -c grist/pyproject.toml grist/tests
```

No test needs the network. `tests/test_snakemake.py` runs Snakemake as a subprocess against a fake Grist served on a
local `http.server` thread.
