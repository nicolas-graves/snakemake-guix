"""Row filtering, sorting, canonical JSON and content hashes.

Values are kept as the Grist records API returns them: a ChoiceList stays
``["L", ...]`` and an empty one stays ``null``.
"""

from __future__ import annotations

import hashlib
import json
import numbers
import os
import re
from typing import Any, Iterable, Mapping, Sequence


class DuplicateKeyError(ValueError):
    pass


def canonical(obj: Any) -> str:
    """Canonical JSON: sorted keys, no spaces, UTF-8 kept as is."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def is_number(value: Any) -> bool:
    return isinstance(value, numbers.Number) and not isinstance(value, bool)


def is_empty(value: Any) -> bool:
    """A cell is empty when it is null, ``""``, ``false`` or an empty ChoiceList."""
    if value is None or value is False:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return len(value) == 0 or value == ["L"]
    return False


def is_empty_key(value: Any) -> bool:
    """A key is empty when it is null, ``""``, or 0 in an Int or Numeric column.

    The records API returns an ``Int``/``Numeric`` cell as a number and a
    ``Text`` cell as a string, so a numeric 0 can only come from a numeric
    column: no column type is needed.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    return is_number(value) and value == 0


def values_equal(a: Any, b: Any) -> bool:
    """Equality used to decide whether a cell must be sent.

    Numbers compare by value (12 == 12.0), two empty cells are equal, and
    everything else compares by canonical JSON.
    """
    if is_number(a) and is_number(b):
        return a == b
    if is_empty(a) and is_empty(b):
        return True
    return canonical(a) == canonical(b)


def sort_key(value: Any) -> tuple:
    if is_number(value):
        return (0, value, "")
    if isinstance(value, str):
        return (1, 0, value)
    return (2, 0, canonical(value))


def key_of(value: Any) -> str:
    """A hashable form of a key value, for indexing rows."""
    if is_number(value) and float(value).is_integer():
        return canonical(int(value))
    return canonical(value)


def index_records(records: Iterable[Mapping[str, Any]], key: str) -> dict[str, dict]:
    """Index Grist records (``{"id", "fields"}``) by key, dropping empty keys.

    Raises `DuplicateKeyError` when two rows with a non-empty key share it.
    """
    index: dict[str, dict] = {}
    duplicates: set[str] = set()
    for record in records:
        fields = record.get("fields", {})
        value = fields.get(key)
        if is_empty_key(value):
            continue
        k = key_of(value)
        if k in index:
            duplicates.add(k)
        index[k] = dict(fields)
    if duplicates:
        raise DuplicateKeyError(
            f"key column {key!r} has duplicate values: {', '.join(sorted(duplicates))}"
        )
    return index


def attachment_name(path: str, content: bytes) -> str:
    """``name-{sha256(content)[:12]}.ext``: the name a file is uploaded under.

    The characters that multipart headers escape, and that Grist may not give
    back as sent, become ``_``.
    """
    stem, ext = os.path.splitext(re.sub(r'[\x00-\x1f\x7f"\\%&]', "_", os.path.basename(path)))
    return f"{stem}-{hashlib.sha256(content).hexdigest()[:12]}{ext}"


def name_attachments(index: Mapping[str, dict], cols: Iterable[str], names: Mapping[int, str]) -> None:
    """Replace, in the indexed rows, the attachment ids of ``cols`` by file
    names: ``["L", 3]`` becomes ``["plan-1a2b….png"]``, an empty cell ``[]``.
    An id without a name stays an id, equal to no name."""
    for fields in index.values():
        for c in cols:
            if fields.get(c) is None or isinstance(fields[c], list):
                fields[c] = [names.get(i, i) for i in (fields.get(c) or [])[1:]]


def project(fields: Mapping[str, Any], key: str, cols: Sequence[str]) -> dict:
    row = {c: fields.get(c) for c in cols}
    row[key] = fields.get(key)
    return row


def snapshot_rows(
    records: Iterable[Mapping[str, Any]],
    key: str,
    cols: Sequence[str],
    nonempty: Sequence[str],
) -> list[dict]:
    """The rows of a snapshot object, sorted by key.

    Rows with an empty key are left out, and so is a row whose every
    ``nonempty`` column is empty. An empty ``nonempty`` keeps every row.
    """
    rows = []
    for fields in index_records(records, key).values():
        if nonempty and all(is_empty(fields.get(c)) for c in nonempty):
            continue
        rows.append(project(fields, key, cols))
    return sorted(rows, key=lambda r: sort_key(r[key]))


def content_hash(key: str, cols: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> str:
    """sha256 over the canonical JSON of the rows, the key and the columns.

    The order of ``cols`` does not matter; ``rows`` must already be sorted by
    key (`snapshot_rows` and `upsert_rows` do it).
    """
    payload = canonical({"key": key, "cols": sorted(set(cols)), "rows": list(rows)})
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def upsert_rows(
    index: Mapping[str, Mapping[str, Any]],
    key: str,
    cols: Sequence[str],
    keys: Sequence[Any],
) -> list[dict]:
    """The remote ``cols`` over the given keys, sorted by key.

    A key with no remote row gives ``{key: k, "_absent": true}``, so a deleted
    row changes the hash.
    """
    rows = []
    for k in sorted(keys, key=sort_key):
        fields = index.get(key_of(k))
        rows.append(project(fields, key, cols) if fields is not None else {key: k, "_absent": True})
    return rows


def absent_drift(
    index: Mapping[str, Mapping[str, Any]],
    keys: Sequence[Any],
    absent: Mapping[str, Any],
) -> list[str]:
    """The indexed keys outside ``keys`` whose row holds, in an ``absent``
    column, a value other than the recorded one (someone ticked it by hand)."""
    if not absent:
        return []
    inside = {key_of(k) for k in keys}
    return sorted(
        k
        for k, fields in index.items()
        if k not in inside and not all(values_equal(v, fields.get(c)) for c, v in absent.items())
    )
