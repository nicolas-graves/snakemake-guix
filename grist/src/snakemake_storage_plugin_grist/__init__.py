"""Snakemake storage plugin using Grist tables as storage objects.

Two kinds of object, both keyed on one column of a Grist table:

    snapshot/{doc}/{table}?key=K&cols=A,B&nonempty=A
        An input: a snapshot of chosen columns. Its mtime only moves when the
        content of those columns changes (content hash kept in local state),
        never on the document's ``updatedAt``.

    upsert/{doc}/{table}?key=K&cols=K,A,B&guard=G,H&frozen=A&absent=B:false
        An output: the rule writes ``{"rows": [...]}`` to the local path and
        the plugin upserts only the rows that differ. It never deletes, never
        sends a column outside ``cols``, and refuses the whole push when a
        ``frozen`` column would change on a row where a ``guard`` column is
        filled. With ``absent``, a remote row whose key is not in the local
        file gets each listed column set to its value (``noadd``).
        A cell of an ``Attachments`` column is a list of local file paths: the
        plugin uploads the files that the document lacks, under a name that
        carries a hash of their content, and compares cells by those names.

Rows with an empty key (null, ``""`` or 0) are outside both kinds of object.

While Snakemake builds the DAG (``exists()``, ``mtime()``, ``inventory()``)
the plugin only sends GET requests, at most one records GET per table and
build (and one attachments GET per document, for an upsert that filled an
``Attachments`` column); the local state is written on local disk only.

The key is the ``api_key`` setting, or else the ``api_key`` of a section of a
SOPS document named by the ``credentials`` reference (``PATH#section``). The
reference is resolved at the first request only: a run that never talks to
Grist needs neither sops nor its age identity.

Limits:
- nothing transactional spans several storage objects;
- Snakemake only rechecks a storage object's ``exists()`` for target jobs.
  `drift` is a param-function helper for objects that are not targets.
"""


import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, List, Mapping, Optional
from urllib.parse import parse_qs, quote, urlsplit

from snakemake_interface_common.exceptions import WorkflowError
from snakemake_interface_storage_plugins.io import IOCacheStorageInterface, Mtime
from snakemake_interface_storage_plugins.settings import StorageProviderSettingsBase
from snakemake_interface_storage_plugins.storage_object import (
    StorageObjectRead,
    StorageObjectWrite,
)
from snakemake_interface_storage_plugins.storage_provider import (
    ExampleQuery,
    Operation,
    QueryType,
    StorageProviderBase,
    StorageQueryValidationResult,
)

from . import canon
from .client import GristClient, GristError, GristUnreachable
from .credentials import CredentialsError, load_api_key
from .state import StateStore

KINDS = ("snapshot", "upsert")
ON_UNREACHABLE = ("error", "assume-current")
DEFAULT_STATE_DIR = ".snakemake/storage-grist"
BATCH_SIZE = 500
UPDATE_ONLY = "_update_only"


# -- queries -------------------------------------------------------------


@dataclass(frozen=True)
class Query:
    kind: str
    doc: str
    table: str
    key: str
    cols: tuple[str, ...]
    nonempty: tuple[str, ...] = ()
    guard: tuple[str, ...] = ()
    frozen: tuple[str, ...] = ()
    absent: tuple[tuple[str, Any], ...] = ()
    # The values of absent= as written, for Text and Choice columns.
    absent_text: tuple[tuple[str, str], ...] = ()
    params: str = ""


def _split(value: str) -> tuple[str, ...]:
    return tuple(c for c in (s.strip() for s in value.split(",")) if c)


_NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?")


def _absent_value(text: str) -> Any:
    """``true``, ``false``, ``null``, a JSON number, or else the text itself."""
    if text in ("true", "false", "null"):
        return {"true": True, "false": False, "null": None}[text]
    if _NUMBER.fullmatch(text):
        return json.loads(text)
    return text


def _parse_absent(value: str) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for item in (s.strip() for s in value.split(",")):
        if not item:
            continue
        col, colon, text = item.partition(":")
        col, text = col.strip(), text.strip()
        if not colon or not col:
            raise ValueError(f"malformed absent pair {item!r}, expected Col:value")
        if any(c == col for c, _ in pairs):
            raise ValueError(f"absent column given twice: {col}")
        pairs.append((col, text))
    return tuple(pairs)


def parse_query(query: str) -> Query:
    """Parse a query; raises ValueError with the reason when it is invalid."""
    path, _, params = query.partition("?")
    parts = path.split("/")
    if len(parts) != 3 or not all(parts):
        raise ValueError("query must be {kind}/{doc}/{table}?key=...&cols=...")
    kind, doc, table = parts
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}, expected one of {', '.join(KINDS)}")
    raw = parse_qs(params, keep_blank_values=True, strict_parsing=bool(params))
    allowed = {"key", "cols", "nonempty", "guard", "frozen", "absent"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"unknown parameter(s): {', '.join(sorted(unknown))}")
    repeated = [k for k, v in raw.items() if len(v) > 1]
    if repeated:
        raise ValueError(f"parameter(s) given twice: {', '.join(sorted(repeated))}")
    args = {k: v[0] for k, v in raw.items()}
    key = args.get("key", "").strip()
    if not key:
        raise ValueError("missing key")
    if "cols" not in args or not _split(args["cols"]):
        raise ValueError("missing cols")
    cols = _split(args["cols"])
    if len(set(cols)) != len(cols):
        raise ValueError("a column is listed twice in cols")
    if kind == "snapshot":
        if "guard" in args or "frozen" in args or "absent" in args:
            raise ValueError("guard, frozen and absent apply to upsert objects only")
        if "nonempty" in args:
            nonempty = _split(args["nonempty"])
        else:
            nonempty = tuple(c for c in cols if c != key)
        outside = [c for c in nonempty if c not in cols]
        if outside:
            raise ValueError(f"nonempty column(s) not in cols: {', '.join(outside)}")
        return Query(kind, doc, table, key, cols, nonempty=nonempty, params=params)
    if "nonempty" in args:
        raise ValueError("nonempty applies to snapshot objects only")
    if key not in cols:
        raise ValueError(f"an upsert's cols must include its key {key!r}")
    guard = _split(args.get("guard", ""))
    both = [c for c in guard if c in cols]
    if both:
        raise ValueError(f"column(s) in both cols and guard: {', '.join(both)}")
    if "frozen" in args:
        frozen = _split(args["frozen"])
    else:
        frozen = tuple(c for c in cols if c != key)
    outside = [c for c in frozen if c not in cols]
    if outside:
        raise ValueError(f"frozen column(s) not in cols: {', '.join(outside)}")
    absent_text = _parse_absent(args.get("absent", ""))
    absent = tuple((c, _absent_value(t)) for c, t in absent_text)
    outside = [c for c, _ in absent if c not in cols]
    if outside:
        raise ValueError(f"absent column(s) not in cols: {', '.join(outside)}")
    if any(c == key for c, _ in absent):
        raise ValueError(f"absent cannot set the key {key!r}")
    both = [c for c, _ in absent if c in frozen]
    if both:
        raise ValueError(
            f"absent column(s) frozen: {', '.join(both)} (frozen defaults to every column but the key; "
            "pass frozen= explicitly)"
        )
    return Query(
        kind, doc, table, key, cols, guard=guard, frozen=frozen, absent=absent, absent_text=absent_text, params=params
    )


def local_suffix_for(query: str) -> str:
    """``{kind}/{doc}/{table}/{sha256(params)[:12]}.json``: the query's ``?``,
    ``&`` and ``,`` never reach the file system, and wildcards in the doc or
    table segments stay visible to Snakemake."""
    path, _, params = query.partition("?")
    digest = hashlib.sha256(params.encode("utf-8")).hexdigest()[:12]
    segments = [quote(s, safe="{}") for s in path.split("/")]
    return "/".join(segments + [f"{digest}.json"])


# -- settings and provider ----------------------------------------------


@dataclass
class StorageProviderSettings(StorageProviderSettingsBase):
    url: Optional[str] = field(
        default=None,
        metadata={"help": "Grist server URL, e.g. https://grist.numerique.gouv.fr", "required": True},
    )
    api_key: Optional[str] = field(
        default=None,
        metadata={
            "help": "Grist API key. Read from SNAKEMAKE_STORAGE_GRIST_API_KEY; never logged. "
            "Takes precedence over credentials.",
            "env_var": True,
            "required": False,
        },
    )
    credentials: Optional[str] = field(
        default=None,
        metadata={
            "help": "Reference PATH#section to a SOPS document whose section holds api_key, decrypted with "
            "sops ($SNAKEMAKE_STORAGE_GRIST_SOPS, default sops) at the first request only. "
            "Read from SNAKEMAKE_STORAGE_GRIST_CREDENTIALS.",
            "env_var": True,
            "required": False,
        },
    )
    on_unreachable: str = field(
        default="error",
        metadata={
            "help": "'error' (default) or 'assume-current': when Grist cannot be reached, a snapshot "
            "keeps its recorded time and an upsert reports that it exists. For dry runs only."
        },
    )
    state_dir: str = field(
        default=DEFAULT_STATE_DIR,
        metadata={"help": f"Directory of the local state entries (default {DEFAULT_STATE_DIR})."},
    )


class StorageProvider(StorageProviderBase):
    def __post_init__(self):
        if not self.settings.url:
            raise WorkflowError("the grist storage provider needs the `url` setting")
        if self.settings.on_unreachable not in ON_UNREACHABLE:
            raise WorkflowError(
                f"on_unreachable must be one of {ON_UNREACHABLE}, not {self.settings.on_unreachable!r}"
            )
        self.client = GristClient(self.settings.url, lambda: resolve_api_key(self.settings))
        self.state = StateStore(self.settings.state_dir)
        # Planning cache: (doc, table) -> records and (doc, None) -> attachment
        # names, or None when unreachable.
        self._cache: dict[tuple[str, Optional[str]], Any] = {}
        self.clock = time.time

    def records(self, doc: str, table: str) -> Optional[list]:
        """The table's records, one GET per table until invalidated. None when
        Grist is unreachable and ``on_unreachable`` is ``assume-current``."""
        return self._cached((doc, table), lambda: self.client.get_records(doc, table), f"{doc}/{table}")

    def attachments(self, doc: str) -> Optional[dict[int, str]]:
        """The document's attachment names by id, cached like `records`."""
        return self._cached((doc, None), lambda: self.client.get_attachments(doc), f"the attachments of {doc}")

    def _cached(self, k: tuple[str, Optional[str]], fetch: Callable[[], Any], what: str) -> Any:
        if k not in self._cache:
            try:
                self._cache[k] = fetch()
            except GristUnreachable as e:
                if self.settings.on_unreachable == "error":
                    raise WorkflowError(str(e)) from None
                self.logger.warning(f"grist: {e}; assuming {what} is current")
                self._cache[k] = None
            except GristError as e:
                raise WorkflowError(str(e)) from None
        return self._cache[k]

    def api_key(self) -> Optional[str]:
        """The key the provider sends, resolved now if it was not yet; for rules
        that call Grist themselves. Never put it in params, config or a log."""
        try:
            return self.client.api_key()
        except GristError as e:
            raise WorkflowError(str(e)) from None

    def invalidate(self, doc: str, table: str) -> None:
        self._cache.pop((doc, table), None)
        self._cache.pop((doc, None), None)

    @classmethod
    def example_queries(cls) -> List[ExampleQuery]:
        return [
            ExampleQuery(
                query="snapshot/DOC_ID/Revue?key=ordre&cols=Roles,Raison&nonempty=Roles,Raison",
                type=QueryType.INPUT,
                description="Snapshot of the reviewer-owned columns of a Grist table, keyed on ordre.",
            ),
            ExampleQuery(
                query="upsert/DOC_ID/Revue?key=ordre&cols=ordre,texte&guard=Roles,Raison&frozen=texte",
                type=QueryType.OUTPUT,
                description="Upsert of the pipeline-owned columns of a Grist table, keyed on ordre.",
            ),
        ]

    def rate_limiter_key(self, query: str, operation: Operation) -> Any:
        return urlsplit(self.settings.url).netloc

    def default_max_requests_per_second(self) -> float:
        # The quota of grist.numerique.gouv.fr is unknown.
        return 2.0

    def use_rate_limiter(self) -> bool:
        return True

    @classmethod
    def is_valid_query(cls, query: str) -> StorageQueryValidationResult:
        if "{" in query:
            # Wildcards are resolved before the object is used.
            return StorageQueryValidationResult(query=query, valid=True)
        try:
            parse_query(query)
        except ValueError as e:
            return StorageQueryValidationResult(query=query, valid=False, reason=str(e))
        return StorageQueryValidationResult(query=query, valid=True)


# -- objects ----------------------------------------------------------


def coerce(value: Any, col_type: str) -> Any:
    """Bring a local value (often a string read from CSV) to the column's
    Grist type, so that ``"12"`` is sent as 12 to an ``Int`` column."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if col_type in ("Int", "Numeric", "Bool") and text == "":
        return None
    try:
        if col_type == "Int":
            return int(text)
        if col_type == "Numeric":
            number = float(text)
            return int(number) if number.is_integer() and "." not in text and "e" not in text.lower() else number
    except ValueError:
        return value
    if col_type == "Bool" and text.lower() in ("true", "false", "1", "0"):
        return text.lower() in ("true", "1")
    return value


def check_columns(q: Query, present: set[str], doc_table: str, wanted: tuple[str, ...]) -> None:
    missing = [c for c in dict.fromkeys((q.key,) + wanted) if c not in present]
    if missing:
        raise WorkflowError(
            f"Grist table {doc_table} has no column(s) {', '.join(missing)}: run the document's setup step"
        )


class StorageObject(StorageObjectRead, StorageObjectWrite):
    def __post_init__(self):
        self._q: Optional[Query] = None

    @property
    def q(self) -> Query:
        if self._q is None:
            try:
                self._q = parse_query(self.query)
            except ValueError as e:
                raise WorkflowError(f"invalid grist query {self.query!r}: {e}") from None
        return self._q

    @property
    def doc_table(self) -> str:
        return f"{self.q.doc}/{self.q.table}"

    def local_suffix(self) -> str:
        return local_suffix_for(self.query)

    def get_inventory_parent(self) -> Optional[str]:
        return None

    def cleanup(self):
        pass

    async def inventory(self, cache: IOCacheStorageInterface):
        key = self.cache_key()
        if key in cache.exists_in_storage:
            return
        exists = self.exists()
        cache.exists_in_storage[key] = exists
        if exists:
            cache.mtime[key] = Mtime(storage=self.mtime())
            cache.size[key] = self.size()

    # -- reading the remote (GET only) --

    def _records(self) -> Optional[list]:
        return self.provider.records(self.q.doc, self.q.table)

    def _present_columns(self, records: list) -> set[str]:
        if records:
            return set(records[0].get("fields", {}))
        # An empty table tells nothing about its columns: ask for them.
        try:
            return set(self.provider.client.get_columns(self.q.doc, self.q.table))
        except GristError as e:
            raise WorkflowError(str(e)) from None

    def _names(self, entry: Optional[dict]) -> Optional[dict[int, str]]:
        """The document's attachment names, asked for only when the recorded
        push filled an ``Attachments`` column."""
        return self.provider.attachments(self.q.doc) if entry and entry.get("attachments") else {}

    def _index(self, records: list, attachments: Iterable[str] = (), names: Mapping[int, str] = {}) -> dict:
        """The rows by key, with file names in the ``attachments`` columns."""
        try:
            index = canon.index_records(records, self.q.key)
        except canon.DuplicateKeyError as e:
            raise WorkflowError(f"Grist table {self.doc_table}: {e}") from None
        canon.name_attachments(index, attachments, names)
        return index

    def _snapshot(self, records: list) -> tuple[list, str]:
        q = self.q
        try:
            rows = canon.snapshot_rows(records, q.key, q.cols, q.nonempty)
        except canon.DuplicateKeyError as e:
            raise WorkflowError(f"Grist table {self.doc_table}: {e}") from None
        return rows, canon.content_hash(q.key, q.cols, rows)

    def _upsert_hash(self, index: dict, keys: list) -> str:
        q = self.q
        return canon.content_hash(q.key, q.cols, canon.upsert_rows(index, q.key, q.cols, keys))

    def _upsert_current(self, index: dict, entry: dict) -> bool:
        """The remote matches the entry: same hash over its keys, and every row
        outside them still holds the recorded ``absent`` values."""
        if self._upsert_hash(index, entry["keys"]) != entry["hash"]:
            return False
        return not canon.absent_drift(index, entry["keys"], entry.get("absent") or {})

    def exists(self) -> bool:
        q = self.q
        if q.kind == "snapshot":
            records = self._records()
            if records is None:
                return True
            check_columns(q, self._present_columns(records), self.doc_table, q.cols)
            return True
        entry = self.provider.state.read(self.query)
        if entry is None:
            return False
        records, names = self._records(), self._names(entry)
        if records is None or names is None:
            return True
        check_columns(q, self._present_columns(records), self.doc_table, q.cols + q.guard)
        return self._upsert_current(self._index(records, entry.get("attachments") or (), names), entry)

    def mtime(self) -> float:
        q = self.q
        state = self.provider.state
        if q.kind == "upsert":
            entry = state.read(self.query)
            return float(entry["since"]) if entry else 0.0
        records = self._records()
        if records is None:
            entry = state.read(self.query)
            return float(entry["since"]) if entry else 0.0
        _, content_hash = self._snapshot(records)
        return state.observe(self.query, content_hash, self.provider.clock())

    def size(self) -> int:
        path = self.local_path()
        return path.stat().st_size if path.exists() else 0

    # -- retrieving --

    def _write_local(self, payload: dict) -> None:
        path = self.local_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, sort_keys=True, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")

    def retrieve_object(self):
        q = self.q
        records = self._records()
        if records is None:
            raise WorkflowError(f"Grist is unreachable: cannot retrieve {self.doc_table}")
        if q.kind == "snapshot":
            check_columns(q, self._present_columns(records), self.doc_table, q.cols)
            rows, content_hash = self._snapshot(records)
            self.provider.state.observe(self.query, content_hash, self.provider.clock())
            self._write_local(
                {"doc": q.doc, "table": q.table, "key": q.key, "cols": list(q.cols), "hash": content_hash, "rows": rows}
            )
            return
        entry = self.provider.state.read(self.query) or {"keys": []}
        keys, names = entry["keys"], self._names(entry)
        if names is None:
            raise WorkflowError(f"Grist is unreachable: cannot retrieve {self.doc_table}")
        index = self._index(records, entry.get("attachments") or (), names)
        rows = [r for r in canon.upsert_rows(index, q.key, q.cols, keys) if "_absent" not in r]
        self._write_local({"rows": rows})

    # -- storing (the only place that writes to Grist) --

    def _load_local(self) -> list[dict]:
        q = self.q
        path = self.local_path()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise WorkflowError(f"{path}: an upsert object must be a JSON file {{\"rows\": [...]}} ({e})") from None
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise WorkflowError(f"{path}: expected {{\"rows\": [{{col: value, ...}}, ...]}}")
        allowed = set(q.cols) | {UPDATE_ONLY}
        for i, row in enumerate(rows):
            if q.key not in row:
                raise WorkflowError(f"{path}: row {i} has no key column {q.key!r}")
            extra = sorted(set(row) - allowed)
            if extra:
                raise WorkflowError(f"{path}: row {i} has column(s) outside cols: {', '.join(extra)}")
        return rows

    def _read_files(self, cell: Any, where: str) -> dict[str, bytes]:
        """The files of a local ``Attachments`` cell, by uploaded name. A
        relative path starts at Snakemake's working directory."""
        if cell is not None and not (isinstance(cell, list) and all(isinstance(p, str) and p for p in cell)):
            raise WorkflowError(f"{where}: an Attachments cell must be a list of file paths, or null")
        files = {}
        for path in cell or []:
            try:
                content = Path(path).read_bytes()
            except OSError as e:
                raise WorkflowError(
                    f"{where}: cannot read {path} from {Path.cwd()} ({e.strerror}); nothing was written"
                ) from None
            files[canon.attachment_name(path, content)] = content
        return files

    def store_object(self):
        q = self.q
        if q.kind != "upsert":
            raise WorkflowError(f"snapshot objects are read-only: {self.print_query}")
        client = self.provider.client
        logger = self.provider.logger
        rows = self._load_local()
        try:
            types = client.get_columns(q.doc, q.table)
            check_columns(q, set(types), self.doc_table, q.cols + q.guard)
            self.provider.invalidate(q.doc, q.table)
            records = client.get_records(q.doc, q.table)
            attachments = [c for c in q.cols if types[c] == "Attachments" and c != q.key]
            names = client.get_attachments(q.doc) if attachments else {}
        except GristError as e:
            raise WorkflowError(str(e)) from None
        remote = self._index(records, attachments, names)
        # Uploaded name -> id, the oldest when a name is there twice.
        ids = {name: i for i, name in sorted(names.items(), reverse=True)}
        to_upload: dict[str, bytes] = {}

        local: dict[str, dict] = {}
        empty_keys = 0
        for row in rows:
            fields = {c: coerce(v, types[c]) for c, v in row.items() if c != UPDATE_ONLY}
            if canon.is_empty_key(fields[q.key]):
                empty_keys += 1
                continue
            k = canon.key_of(fields[q.key])
            if k in local:
                raise WorkflowError(f"{self.local_path()}: key {k} appears twice")
            for c in attachments:
                if c in fields:
                    files = self._read_files(row[c], f"{self.local_path()}: {q.key}={k}, {c}")
                    fields[c] = list(files)
                    to_upload.update((name, content) for name, content in files.items() if name not in ids)
            local[k] = {"fields": fields, "update_only": bool(row.get(UPDATE_ONLY))}

        # The guard: check every row before anything is written.
        refused = []
        for k, item in local.items():
            current = remote.get(k)
            if current is None or all(canon.is_empty(current.get(g)) for g in q.guard):
                continue
            changed = [
                c for c in q.frozen if c in item["fields"] and not canon.values_equal(item["fields"][c], current.get(c))
            ]
            if changed:
                refused.append(f"{q.key}={k}: {', '.join(changed)}")
        if refused:
            raise WorkflowError(
                f"refusing to push to {self.doc_table}: frozen column(s) would change on rows with "
                f"input in {', '.join(q.guard)}; nothing was written.\n  " + "\n  ".join(refused)
            )

        # The values of absent=, in the columns' types: a Text or Choice
        # column gets the text as written (but null stays null).
        written = dict(q.absent_text)
        absent = {
            c: written[c] if v is not None and types[c] in ("Text", "Choice") else coerce(v, types[c])
            for c, v in q.absent
        }

        def absent_valued(fields: dict) -> bool:
            return bool(absent) and all(canon.values_equal(v, fields.get(c)) for c, v in absent.items())

        batches: dict[tuple, list] = {}
        unchanged = skipped_new = added = changed = brought_back = 0
        for k, item in local.items():
            current = remote.get(k)
            fields = item["fields"]
            if current is not None and all(canon.values_equal(v, current.get(c)) for c, v in fields.items()):
                unchanged += 1
                continue
            if current is None and item["update_only"]:
                skipped_new += 1
                continue
            if current is None:
                added += 1
            else:
                changed += 1
                if absent_valued(current) and not absent_valued({**current, **fields}):
                    brought_back += 1
            send = {c: v for c, v in fields.items() if c != q.key}
            batch_key = (tuple(sorted(send)), item["update_only"])
            batches.setdefault(batch_key, []).append({"require": {q.key: fields[q.key]}, "fields": send})

        # absent=: remote rows whose key is not in the local file. Only the
        # absent columns that differ are sent, and never to a local key.
        absent_batches: dict[tuple, list] = {}
        outside = sorted((k for k in remote if k not in local), key=lambda k: canon.sort_key(remote[k][q.key]))
        for k in outside if absent else ():
            current = remote[k]
            send = {c: v for c, v in absent.items() if not canon.values_equal(v, current.get(c))}
            if send:
                absent_batches.setdefault(tuple(sorted(send)), []).append({"require": {q.key: current[q.key]}, "fields": send})
        marked = sum(len(v) for v in absent_batches.values())

        sent = uploaded = 0
        try:
            # Every upload comes before the first row: names become ids.
            for record in (r for out in batches.values() for r in out):
                for c in (c for c in attachments if c in record["fields"]):
                    cell = record["fields"][c]
                    for name in cell:
                        if name not in ids:
                            ids[name] = client.add_attachment(q.doc, name, to_upload[name])
                            uploaded += 1
                    record["fields"][c] = ["L", *(ids[name] for name in cell)] if cell else None
            requests_out = [(update_only, out) for (_, update_only), out in sorted(batches.items())]
            requests_out += [(True, out) for _, out in sorted(absent_batches.items())]
            for noadd, records_out in requests_out:
                for start in range(0, len(records_out), BATCH_SIZE):
                    chunk = records_out[start : start + BATCH_SIZE]
                    client.put_records(q.doc, q.table, chunk, noadd=noadd)
                    sent += len(chunk)
            if sent:
                records = client.get_records(q.doc, q.table)
                names = client.get_attachments(q.doc) if attachments else {}
        except GristError as e:
            raise WorkflowError(str(e)) from None
        finally:
            self.provider.invalidate(q.doc, q.table)
        message = f"grist: {self.doc_table}: {added} added, {changed} changed"
        if q.absent:
            message += f", {marked} marked absent, {brought_back} brought back"
        message += (
            f", {unchanged} unchanged, {skipped_new} update-only row(s) with no remote row, "
            f"{len(outside) - marked} other remote row(s) not in the local file"
        )
        if attachments:
            message += f", {uploaded} file(s) uploaded"
        if empty_keys:
            message += f", {empty_keys} local row(s) with an empty key ignored"
        logger.info(message)
        keys = [item["fields"][q.key] for item in local.values()]
        index = self._index(records, attachments, names)
        entry = {"hash": self._upsert_hash(index, keys), "keys": sorted(keys, key=canon.sort_key), "since": self.provider.clock()}
        if absent:
            entry["absent"] = absent
        if attachments:
            entry["attachments"] = attachments
        self.provider.state.write(self.query, entry)

    def remove(self):
        # A push never deletes rows, and Snakemake removes the outputs of a
        # failed job: that must not touch the remote table.
        pass


# -- drift helper for param functions -------------------------------------


def _setting(settings: Any, name: str, default: Any = None) -> Any:
    if isinstance(settings, Mapping):
        return settings.get(name, default)
    return getattr(settings, name, default)


def resolve_api_key(settings: Any) -> Optional[str]:
    """``api_key`` (default: ``SNAKEMAKE_STORAGE_GRIST_API_KEY``) when set, else the ``api_key`` of the
    ``credentials`` reference (default: ``SNAKEMAKE_STORAGE_GRIST_CREDENTIALS``), else None.
    ``settings`` is a mapping or a settings object."""
    api_key = _setting(settings, "api_key") or os.environ.get("SNAKEMAKE_STORAGE_GRIST_API_KEY")
    if api_key:
        return api_key
    reference = _setting(settings, "credentials") or os.environ.get("SNAKEMAKE_STORAGE_GRIST_CREDENTIALS")
    return load_api_key(reference) if reference else None


def drift(query: str, settings: Any, *, local_prefix: Optional[str] = ".snakemake/storage/grist", session: Any = None) -> str:
    """Param-function helper: check a non-target object against Grist.

    GET only. When the remote differs from the recorded state, the query's
    state entry and its local copy under ``local_prefix`` are deleted, so the
    object reads as missing (or newer) and Snakemake reruns its job. Always
    returns the constant ``"ok"``: Snakemake records params, and a nonce would
    look like a change on the next healthy run.

    ``settings`` is a mapping or object with ``url``, and optionally
    ``api_key`` (default: ``SNAKEMAKE_STORAGE_GRIST_API_KEY``), ``credentials``
    (default: ``SNAKEMAKE_STORAGE_GRIST_CREDENTIALS``), ``state_dir`` and
    ``on_unreachable``. The key is resolved only when there is a state entry.
    """
    q = parse_query(query)
    url = _setting(settings, "url")
    state = StateStore(_setting(settings, "state_dir") or DEFAULT_STATE_DIR)
    entry = state.read(query)
    if entry is None:
        return "ok"
    client = GristClient(url, lambda: resolve_api_key(settings), session=session)
    attachments = entry.get("attachments") or ()
    try:
        records = client.get_records(q.doc, q.table)
        names = client.get_attachments(q.doc) if attachments else {}
    except GristUnreachable:
        if (_setting(settings, "on_unreachable") or "error") == "assume-current":
            return "ok"
        raise
    if q.kind == "snapshot":
        current = canon.content_hash(q.key, q.cols, canon.snapshot_rows(records, q.key, q.cols, q.nonempty))
        moved = current != entry["hash"]
    else:
        index = canon.index_records(records, q.key)
        canon.name_attachments(index, attachments, names)
        current = canon.content_hash(q.key, q.cols, canon.upsert_rows(index, q.key, q.cols, entry["keys"]))
        moved = current != entry["hash"] or bool(canon.absent_drift(index, entry["keys"], entry.get("absent") or {}))
    if moved:
        state.delete(query)
        if local_prefix:
            Path(local_prefix, local_suffix_for(query)).unlink(missing_ok=True)
    return "ok"
