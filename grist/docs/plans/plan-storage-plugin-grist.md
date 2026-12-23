# Plan: `snakemake-storage-plugin-grist`

Date: 2026-12-08. Status (2026-12-11): steps 1–5 built, as 0.1.0; credentials in 0.2.0; step 8 (`absent=`) built
as 0.3.0, not yet tagged nor packaged. Tests 1–7 pass, with step 8's extensions; test 8 is not written. What test 7
showed:
- Snakemake accepts `?`, `&` and `,` in queries.
- With a no-output target such as `grist_all`, a pipeline-owned edit reruns the push without `drift()`.
- Within one run, the dependents of a rerun pull rerun too. A byte-stable receipt keeps the next run idle.

The planning GET reads the records only; an empty table costs one more GET, for its columns.

Package directory: `grist/`, beside `deployment/`, `executor/` and `openstack/`.
First consumer: `projet-pouvoir-action`, plan `docs/plans/plan-revue-grist-entree-sortie.md`. It covers two review
tables on `grist.numerique.gouv.fr`: the ROME review with 64 rows and the RNCP review with 330.
Later consumers: two workbooks, if their trials go ahead (the consumer plan's « Prospects »).
Reference design: the sqlsink storage plugin, `snakemake-storage-plugin-sqlsink` 0.1.1, packaged in
`.guix/modules/snakemake-guix/packages.scm`.

## Goal

Use a Grist table as a Snakemake storage object in two ways:
- as an **input**: a snapshot of chosen columns;
- as an **output**: an upsert of chosen columns.

Two people share the table, each owning some columns:
- the **pipeline** owns some columns and only ever writes those;
- a **person** owns the others and edits them in the browser. The pipeline only ever reads those.

Snakemake reruns the readers only when the person's columns change in content. It reruns a push only when the
pipeline's columns differ from what was last stored. Building the DAG sends only GET requests to Grist.

## Scope

In scope:
- snapshot (read) objects and upsert (write) objects, keyed on one column;
- change detection by content hash;
- one GET per table per DAG build;
- reading the API key from the environment;
- a policy for when the server cannot be reached.

Out of scope. These stay in the consumer's scripts, which call the Grist API directly:
- creating documents, tables, columns and formulas;
- access rules, column descriptions and the document tour;
- deleting rows, which the plugin never does;
- who edited a row (`/api/docs/{doc}/states`);
- downloading or deleting attachments (an upsert uploads them since 0.4.0, see the README);
- transactions across several tables, because the storage interface has no such notion (same limit as sqlsink).

## Queries

Each query is prefixed by its kind, as sqlsink prefixes `published/`:

```
snapshot/{doc}/{table}?key=ordre&cols=Roles,S,T,DM,Doute,Raison,Probleme,Modifie_le&nonempty=Roles,S,T,DM,Doute,Raison
upsert/{doc}/{table}?key=ordre&cols=ordre,competence,activite,levier,contexte,Importe&guard=Roles,S,T,DM,Doute,Raison&frozen=competence,activite,levier,contexte
```

- `doc` is the document's id or `urlId`. `table` and the column names are Grist ids, not labels.
- `key` names one column.
  - **Rows with an empty key are outside the object**: neither read, nor matched, nor written. Empty means null,
    `""`, or 0 in an `Int` or `Numeric` column. In the first consumer, these are the example rows, which carry no
    `ordre`.
  - Among the other rows, the key must be unique. The plugin refuses a table with duplicates.
  - Key values are compared and sent in the column's Grist type, read from the columns endpoint. The local `"12"` is
    sent as `12` to an `Int` column: with `noparse=true`, `require: {"ordre": "12"}` would not match 12 and would add a
    duplicate row.
- **Empty values.** A cell is empty when it is null, `""`, `false` or an empty ChoiceList (`null` or `["L"]`). A
  checkbox is therefore empty when unticked. A formula column follows the same rule, but its value is rarely empty, so
  it should not be relied on to tell a row is open (see `nonempty`).
- `cols` is the list of columns the object covers. For an upsert, the key must be among them.
- `guard` and `frozen` (upsert only):
  - `guard` lists columns owned by someone else;
  - `frozen` is a subset of `cols`. On a row where any `guard` column is non-empty, the upsert refuses to change
    a `frozen` column;
  - if `frozen` is not given, it defaults to every column in `cols` except the key;
  - the check runs on every row before anything is written, so nothing is written if one row fails.

  In the review, the frozen columns are the four texts. This stops a redrawn text from silently attaching a
  reviewer's answers to a different pair, the same refusal `importer` already makes. `Importe` is in `cols` but not
  frozen, so the push can still lock an answered row (consumer plan, Q3).
- `is_valid_query` rejects:
  - an unknown kind;
  - a missing `key` or `cols`;
  - `guard` or `frozen` on a snapshot, or `nonempty` on an upsert;
  - a `nonempty` column that is not in `cols`;
  - a column listed in both `cols` and `guard`;
  - a `frozen` column that is not in `cols`.
- `local_suffix()` maps the query to a safe path: `{kind}/{doc}/{table}/{sha256(query)[:12]}.json`. The
  query's `?`, `&` and `,` never reach the file system.

## Snapshot objects (input)

- **`retrieve_object()`** writes a JSON file:

  ```json
  {"doc": "...", "table": "...", "key": "...", "cols": [...], "hash": "sha256:...", "rows": [...]}
  ```

  - The rows are sorted by key.
  - Values are kept as the records API returns them: a ChoiceList stays `["L", …]` and an empty one stays `null`.
    The consumer's code already decodes that form. Always read JSON: the CSV export joins a ChoiceList with « , »,
    which labels may also contain.
  - A row is left out when every column in `nonempty` is empty. `nonempty` is a subset of `cols`. Its default is
    every column in `cols` except the key, and `nonempty=` with an empty list keeps every row.
    - Without this, a push that adds open rows would change the snapshot and rerun the pull once more.
    - The consumer must list only person-owned input columns here, never a formula or a trigger formula. In the
      review, an untouched row still has `Probleme = "Rôles manquants"`, and `Modifie_le` is set when Grist creates
      the row (`recalcWhen` 0).
- **The hash** is taken over the canonical JSON of `rows`, with sorted keys and no spaces. It also covers
  `key` and `cols`, so changing the query changes the hash.
- **`exists()`** is true when the table has the key column and every column in `cols`. If a column is missing, the
  plugin raises an error naming it, so the user knows the document needs its setup step run.
- **`mtime()`** is not the document's `updatedAt`, which moves on every keystroke and every push. It is read from a
  local state entry for the query, holding `{hash, since}`:
  - same hash as recorded: the recorded `since`;
  - new hash, or no entry yet: the current time, which is recorded with the new hash.

## Upsert objects (output)

- The rule writes the local file. It is JSON, `{"rows": [{col: value, …}, …]}`, and every row has the key. CSV is
  not accepted in v1.
- A row may carry `"_update_only": true`. Such a row is sent with Grist's `noadd=true`, so it changes an existing
  row but never creates one. In the review, the `Importe` ticks are sent this way: a row answered in the terminal,
  which never went to Grist, must not be created there as an empty locked row.
- **`store_object()`**:
  1. GET the table. Check that every column in `cols` and `guard` exists, then check the frozen columns of every
     guarded row.
  2. Send only the rows whose `cols` differ from the remote, with
     `PUT /api/docs/{doc}/tables/{table}/records?noparse=true` and `{"records": [{"require": {key: v}, "fields":
     {...}}]}`.
     - Rows are batched by their set of fields and by `_update_only`, because Grist needs the same fields on every
       record of a batch and `noadd` applies to the whole request.
     - Batches are capped at 500 records.
  3. Never send a column outside `cols`, and never send DELETE.
  4. Remote rows that are missing from the local file are left alone. Their count is logged.
  5. Record the state entry `{hash of the cols sent, over the keys of the local file, since: now}`.
- **`exists()`** is true when there is a state entry and the remote `cols`, over the keys in that entry, hash to the
  recorded value. Remote drift, such as a row deleted or a pipeline column edited, makes it false, and Snakemake
  reruns the push.
- **`mtime()`**: the `since` of the state entry.
- **`remove()`** does nothing: a push never deletes rows. Snakemake removes the outputs of a failed job, and that
  must not touch the remote table.

## State and planning

- **State file**:
  - one JSON file per query, under the setting `state_dir`, default `.snakemake/storage-grist/`;
  - written atomically: a temporary file, then `os.replace`;
  - written while the DAG is built, but only on local disk. The remote only ever sees GET requests.
- **Known effect**: a dry run records a new snapshot hash, with the current time. The real run that follows then
  sees the same hash with a time newer than the outputs, so it still reruns. Times only move forward, so a dry run
  can never hide a change.
- **One GET per table per DAG build.** The provider keeps a planning cache keyed by `(doc, table)`, through
  `inventory(cache)` as sqlsink does with its shared planning state. A snapshot and an upsert of the same table share
  the one GET. `store_object()` invalidates the cache entry for its table.
- **Drift of objects that are not targets.** Snakemake rechecks a storage object's `exists()` only for target jobs,
  as the sqlsink docstring says. A consumer usually asks for a no-output target rule, such as `grist_all`, whose
  inputs are the storage objects. The push and pull jobs are then that target's dependencies, not targets
  themselves, and whether their objects get rechecked is not known yet. Test 7 settles it.

  For the case where they are not rechecked, there is a helper for a param function,
  `snakemake_storage_plugin_grist.drift(query, settings)`:
  - it sends only GET requests and returns a constant;
  - when the remote differs from the state, it deletes that query's state entry, so the object reads as missing.
    sqlsink's grants guard works the same way.

  It is written in v1 in any case.

## Settings

| Setting | Notes |
| --- | --- |
| `url` | Required, for example `https://grist.numerique.gouv.fr`. |
| `api_key` | `env_var=True`, so `SNAKEMAKE_STORAGE_GRIST_API_KEY`. Never logged. Never put in an exception message or the state file. Takes precedence over `credentials`. |
| `credentials` (0.2.0) | `env_var=True`, so `SNAKEMAKE_STORAGE_GRIST_CREDENTIALS`. A reference `PATH#section` to a SOPS document whose section holds `api_key`, like sqlsink's `credentials`. Decrypted with `sops --extract` (`$SNAKEMAKE_STORAGE_GRIST_SOPS`, default `sops`), at the first request only, once per file, mtime and section. Errors name the file and section, never a value. |
| `on_unreachable` | `error` (default) or `assume-current`. With `assume-current`, a snapshot keeps its recorded `since` and an upsert reports that it exists. It is for dry runs only. |
| `state_dir` | Default `.snakemake/storage-grist/`. |
| `max_requests_per_second` | Default 2. The quota of `grist.numerique.gouv.fr` is unknown, so the rate limiter is on. |

- HTTP 401 or 403 gives an error naming the document and the setting, without the key.
- HTTP 429 is retried with backoff, then fails.
- The plugin sends the key only in the `Authorization: Bearer` header.

## Package layout

```
grist/
  pyproject.toml          # hatchling; snakemake-storage-plugin-grist 0.1.0
  README.md               # queries, settings, ownership model, limits
  src/snakemake_storage_plugin_grist/
    __init__.py           # StorageProviderSettings, StorageProvider, StorageObject
    client.py             # Grist REST: records GET, records PUT; injectable transport
    canon.py              # row filtering, sorting, canonical JSON, hash
    state.py              # state entries, atomic writes
  tests/
```

- Dependencies:
  - `snakemake-interface-common`;
  - `snakemake-interface-storage-plugins`, at the version that `guix:python-snakemake-interface-storage-plugins`
    provides (check it before pinning);
  - `requests`.
- **Guix**: `python-snakemake-storage-plugin-grist` in `.guix/modules/snakemake-guix/packages.scm`.
  - Source: git-fetch of this repository at the tag `snakemake-storage-plugin-grist-<version>`, as the deployment
    plugin does.
  - Build: `chdir "grist"`.
  - It is not added to `snakemake-guix-remote-execution`.
- Top-level `README.md` and `Makefile test`: add the package.

## Tests

None of these need the network:
1. **GET-only planning.** A fake transport refuses every method except GET. `exists()`, `mtime()`, `inventory()`
   and `drift()` pass against it for both kinds of object.
2. **Canonical hash.**
   - Row order, field order and the order of `cols` do not change the hash.
   - Empty rows are left out.
   - A push that only adds empty rows leaves the snapshot's `since` unchanged.
3. **Upsert.**
   - The key is sent in the column's type: an `Int` key is never sent as a string.
   - Rows with an empty key are neither matched nor written. Several such rows do not count as duplicates.
   - `_update_only` rows never create a row.
   - It sends only `cols`, and never DELETE.
   - Every batch has a single set of fields.
   - A frozen column changed on any guarded row writes nothing.
  - A column that is not frozen, like `Importe`, can still change on a guarded row.
   - Unchanged rows are not sent, and an upsert with nothing to change sends no PUT.
4. **State.**
   - The state is written atomically.
   - Byte-stable when nothing changed.
   - `exists()` of an upsert turns false after remote drift.
5. **Secrets.** No log line, exception message or state file contains the key.
6. **Unreachable.** `error` raises; `assume-current` keeps the state.
7. **Through Snakemake.** A tiny Snakefile, run against a fake Grist server on a local `http.server` thread. It is
   always driven through a no-output target rule whose inputs are the storage objects, the way consumers use the
   plugin, never by asking for the objects directly.
   - The first run pulls and pushes.
   - A second run does nothing.
   - An edit to a person-owned column reruns only the pull and its readers.
   - An edit to a pipeline-owned column reruns only the push. If this fails without `drift()` as a param, the
     README says consumers need it, and the test covers the variant with `drift()`.
   - A push that adds rows does not rerun the pull. The fake server fills in a trigger-formula column on new
     rows, as Grist does.
8. **Optional, behind an environment variable**: the same scenario against a local `gristlabs/grist-oss` container.
   It needs `GRIST_IN_SERVICE=true`, `GRIST_DEFAULT_EMAIL` and `GRIST_SESSION_SECRET`. The API key comes from
   `POST /api/profile/apiKey` with `X-Requested-With: XMLHttpRequest`, after a `GET /login`.

## Steps

1. Package skeleton, `client.py` with an injectable transport, `canon.py`, `state.py`, and their unit tests (1, 2,
   4, 5).
2. Snapshot objects, the planning cache and `on_unreachable` (6).
3. Upsert objects with the guard (3).
4. `drift()`, and the Snakemake-level test (7).
5. README, Guix package, Makefile. Tag `snakemake-storage-plugin-grist-0.1.0`.
6. The consumer switches to `storage.grist(...)`, as in the consumer plan's steps. Then two runs against the real
   documents: the second must do nothing.
7. Optional: the grist-oss test (8).
8. **0.3.0, `absent=`** (2026-12-10; consumer: `projet-pouvoir-action`, `docs/plans/plan-grist-classeurs.md`,
   decisions 7–8). A build that drops a key must mark its remote row, never delete it.
   - Query: `absent=Col:value[,Col:value…]`, upsert only. `Col` is in `cols`, is not the key, and is not `frozen`
     (a consumer with `absent=` usually passes `frozen=` empty). `value` is `true`, `false`, `null`, a number or a
     string; it is coerced to the column's type at push time.
   - Push: every remote row with a non-empty key that is not in the local file gets each `absent` column set to its
     value, if it differs, with `noadd=true`. Nothing else of that row is sent. A local key is never touched by
     `absent`. Rows with an empty key stay outside, local or remote.
   - State: the entry also records `absent`. `exists()` and `drift()` are false when a remote row outside the
     entry's keys holds a different value in an `absent` column (someone ticked it by hand). Planning stays GET-only.
   - The log names the counts: rows added, rows changed, rows marked absent, rows brought back (a key that was
     marked absent and is local again).
   - Tests: test 3 is extended (absent rows get the value; a local key is never touched; empty keys are ignored;
     GET-only planning); test 7 is extended (a build that drops a key marks it, and a second run idles; `exists()`
     turns false when an absent row is ticked by hand); a Text key with « · » and « → » makes a byte-stable round
     trip (snapshot, push, snapshot).
   - Tag `snakemake-storage-plugin-grist-0.3.0`, then the Guix package.
   - Status (2026-12-11): built and tested (no network), version 0.3.0 in `pyproject.toml`; the tag and the Guix
     package remain. The absent values are recorded in the state entry already coerced, so `exists()` and `drift()`
     need no columns GET. Entries without `absent` (0.2.0) still read.
9. **0.3.1, never follow redirects** (2026-12-11). Finding, confirmed that day against `grist.numerique.gouv.fr`: an
   Imperva/Incapsula WAF in front of Grist answers a request without its cookies with `302`, `Location:` the same URL,
   an HTML body `<TITLE>Loading</TITLE>` and `Set-Cookie: visid_incap_…`, `incap_ses_…`; after one or two 302s a
   `requests.Session` that kept the cookies gets the real answer. `requests` follows a 302 by turning any non-HEAD
   method into GET and dropping the body, so a `PUT` of records would silently become a `GET` and look like success.
   - Every request goes through the client's one session with `allow_redirects=False`.
   - A 3xx whose `Location` is on Grist's host (or absent) means « not applied »: the same method, URL and body are
     sent again, after the cookies it set, with a backoff from 0.5 s, sharing the 429 path's budget (`retries`, 5);
     then a `GristError` names the method, the path and the status, never the key. A redirect to another host raises
     at once.
   - Tests (`tests/test_redirects.py`): a PUT bounced by a 302 with `Set-Cookie` is resent as a PUT with the same body,
     and the resend carries the cookie (in-process fake session, and a real `requests.Session` against the local
     server); a redirect to another host raises; endless 302s raise after the retries; planning through the WAF is
     still GET-only.
   - Status (2026-12-11): built and tested (no network), version 0.3.1 in `pyproject.toml`; the tag and the Guix
     package remain.

## Open questions

- **Query syntax.** Settled (2026-12-09, test 7): Snakemake accepts `?`, `&` and `,` in a storage query.
- **The variable `GRIST_API_KEY`.** Should the plugin also read it as a fallback, or only the Snakemake variable?
  Proposed: only `SNAKEMAKE_STORAGE_GRIST_API_KEY`. That way there is one name, and the consumer's command line says
  which one.
  Settled in 0.2.0 (2026-12-10): no `GRIST_API_KEY`. Besides the exported key, the plugin reads a SOPS reference
  (`credentials`), so a consumer runs plain `snakemake grist_all` with the key kept in its encrypted secrets. The
  reference is resolved lazily: a run that sends no request decrypts nothing.
- **Attachments.** Settled in 0.4.0 (2026-12-23): an upsert fills an `Attachments` column from local files.
