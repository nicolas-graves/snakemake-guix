"""Local state entries, one JSON file per query, written atomically.

The state only ever lives on local disk: writing it while Snakemake builds
the DAG never touches the remote.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional


class StateStore:
    def __init__(self, directory: str | os.PathLike):
        self.directory = Path(directory)

    def path(self, query: str) -> Path:
        digest = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]
        return self.directory / f"{digest}.json"

    def read(self, query: str) -> Optional[dict]:
        try:
            entry = json.loads(self.path(query).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        # A hash collision on the 16 hex digits is unlikely; never trust
        # another query's entry anyway.
        return entry if entry.get("query") == query else None

    def write(self, query: str, entry: dict[str, Any]) -> None:
        """Write the entry with a temporary file then `os.replace`.

        Nothing is written when the file already holds the same bytes, so the
        state is byte-stable when nothing changed.
        """
        entry = {**entry, "query": query}
        data = json.dumps(entry, sort_keys=True, indent=1, ensure_ascii=False) + "\n"
        path = self.path(query)
        try:
            if path.read_text(encoding="utf-8") == data:
                return
        except FileNotFoundError:
            pass
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise

    def delete(self, query: str) -> bool:
        try:
            self.path(query).unlink()
            return True
        except FileNotFoundError:
            return False

    def observe(self, query: str, content_hash: str, now: float) -> float:
        """The ``since`` of a snapshot: kept while the hash is the recorded
        one, else ``now``, recorded with the new hash."""
        entry = self.read(query)
        if entry is not None and entry.get("hash") == content_hash:
            return float(entry["since"])
        self.write(query, {"hash": content_hash, "since": now})
        return now
