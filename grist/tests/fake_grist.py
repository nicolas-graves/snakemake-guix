"""A small in-memory Grist, enough for the records, columns and attachments endpoints.

Use `FakeGrist.session()` as an injectable session, or `serve()` to run it on
a local `http.server` thread.
"""

from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlsplit


class Table:
    def __init__(self, columns: dict[str, str], rows: list[dict] | None = None,
                 formulas: Optional[dict[str, Callable[[dict], Any]]] = None,
                 on_create: Optional[dict[str, Callable[[], Any]]] = None):
        self.columns = dict(columns)
        self.formulas = formulas or {}
        self.on_create = on_create or {}
        self.rows: list[dict] = []
        self.next_id = 1
        for fields in rows or []:
            self.add(fields)

    def defaults(self) -> dict:
        empty = {"Int": 0, "Numeric": 0, "Bool": False, "ChoiceList": None}
        return {c: empty.get(t, "") for c, t in self.columns.items()}

    def recompute(self, row: dict) -> None:
        for col, formula in self.formulas.items():
            row["fields"][col] = formula(row["fields"])

    def add(self, fields: dict) -> dict:
        row = {"id": self.next_id, "fields": {**self.defaults(), **fields}}
        self.next_id += 1
        for col, fn in self.on_create.items():
            row["fields"][col] = fn()
        self.recompute(row)
        self.rows.append(row)
        return row

    def set(self, row_id: int, **fields) -> None:
        for row in self.rows:
            if row["id"] == row_id:
                row["fields"].update(fields)
                self.recompute(row)
                return
        raise KeyError(row_id)

    def edit(self, ordre: int, **fields) -> None:
        """Edit the row whose ``ordre`` is given, as a person would."""
        (row,) = self.find(ordre=ordre)
        self.set(row["id"], **fields)

    def find(self, **require) -> list[dict]:
        return [r for r in self.rows if all(r["fields"].get(k) == v for k, v in require.items())]


class Response:
    def __init__(self, status_code: int, payload: Any = None, headers: Optional[dict] = None, text: Optional[str] = None):
        self.status_code = status_code
        self._payload = payload
        self.headers = dict(headers or {})
        self.text = text if text is not None else (json.dumps(payload) if payload is not None else "")

    def json(self):
        return self._payload


class FakeGrist:
    def __init__(self, api_key: str = "s3cret-key"):
        self.api_key = api_key
        self.tables: dict[tuple[str, str], Table] = {}
        self.log: list[tuple[str, str, dict]] = []
        self.puts: list[dict] = []
        self.get_only = False
        self.lock = threading.Lock()
        self.down = False
        self.fail_with: Optional[int] = None
        self.fail_method: Optional[str] = None  # any method when None
        # doc -> [(file name, content)]; the attachment id is the position, from 1.
        self.attachments: dict[str, list[tuple[str, bytes]]] = {}
        # A WAF in front of Grist, like Imperva/Incapsula: the next `waf_bounces`
        # requests (of method `waf_method`, if set) get a 302 to `waf_location`
        # (None: the same URL), an HTML "Loading" page and a cookie. `seen`
        # records every request, bounced or not.
        self.waf_bounces = 0
        self.waf_method: Optional[str] = None
        self.waf_location: Optional[str] = None
        self.seen: list[dict] = []

    WAF_PAGE = "<html><head><TITLE>Loading</TITLE></head><body></body></html>"

    def waf(self, method: str, path: str, params: dict, body: Any, headers: dict) -> Optional[tuple[int, Optional[str], str]]:
        """Record the request; if the WAF bounces it, return (status, location, set-cookie)."""
        with self.lock:
            self.seen.append({"method": method, "path": path, "body": body, "cookie": headers.get("Cookie", "")})
            if self.waf_bounces <= 0 or self.waf_method not in (None, method):
                return None
            self.waf_bounces -= 1
            self.log.append((method, path, params))
            n = len(self.seen)
            return 302, self.waf_location, f"incap_ses_1={n}; path=/"

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.log]

    def handle(self, method: str, path: str, params: dict, body: Any, headers: dict) -> tuple[int, Any]:
        with self.lock:
            self.log.append((method, path, params))
            if self.fail_with and self.fail_method in (None, method):
                status, self.fail_with = self.fail_with, None
                return status, {"error": "injected"}
            if self.get_only and method != "GET":
                return 405, {"error": f"{method} refused: GET-only"}
            if headers.get("Authorization") != f"Bearer {self.api_key}":
                return 401, {"error": "Unauthorized"}
            parts = [unquote(p) for p in path.strip("/").split("/")]
            if len(parts) == 4 and parts[:2] == ["api", "docs"] and parts[3] == "attachments":
                files = self.attachments.setdefault(parts[2], [])
                if method == "POST":
                    name, content, mime = body
                    if not mime:  # as grist.numerique.gouv.fr does (2026-12-23)
                        return 500, None
                    files.append((name, content))
                    return 200, [len(files)]
                return 200, {"records": [{"id": i, "fields": {"fileName": n, "fileSize": len(c)}}
                                         for i, (n, c) in enumerate(files, 1)]}
            if len(parts) != 6 or parts[:2] != ["api", "docs"] or parts[3] != "tables":
                return 404, {"error": "not found"}
            doc, table_id, what = parts[2], parts[4], parts[5]
            table = self.tables.get((doc, table_id))
            if table is None:
                return 404, {"error": "table not found"}
            if what == "columns" and method == "GET":
                return 200, {"columns": [{"id": c, "fields": {"type": t}} for c, t in table.columns.items()]}
            if what != "records":
                return 404, {"error": "not found"}
            if method == "GET":
                return 200, {"records": json.loads(json.dumps(table.rows))}
            if method == "PUT":
                self.puts.append({"params": params, "body": body})
                noadd = params.get("noadd") == "true"
                records = body["records"]
                fieldsets = {tuple(sorted(r.get("fields", {}))) for r in records}
                if len(fieldsets) > 1:
                    return 400, {"error": "records must all have the same fields"}
                for rec in records:
                    unknown = set(rec.get("fields", {})) | set(rec["require"])
                    if unknown - set(table.columns):
                        return 400, {"error": f"unknown columns {unknown - set(table.columns)}"}
                for rec in records:
                    found = table.find(**rec["require"])
                    if found:
                        table.set(found[0]["id"], **rec["require"], **rec.get("fields", {}))
                    elif not noadd:
                        table.add({**rec["require"], **rec.get("fields", {})})
                return 200, None
            return 405, {"error": "method not allowed"}

    # -- in-process session --

    def session(self) -> "FakeSession":
        return FakeSession(self)

    # -- HTTP server --

    def serve(self) -> tuple[str, Callable[[], None]]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _do(self):
                split = urlsplit(self.path)
                params = {k: v[0] for k, v in parse_qs(split.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                if (self.headers.get("Content-Type") or "").startswith("multipart/form-data"):
                    part = re.search(rb'name="upload"; filename="(.*?)"\r\n(?:Content-Type: (.*?)\r\n)?\r\n(.*)\r\n--',
                                     raw, re.S)
                    body = (part[1].decode(), part[3], (part[2] or b"").decode())
                else:
                    body = json.loads(raw) if raw else None
                bounced = fake.waf(self.command, split.path, params, body, dict(self.headers))
                if bounced:
                    status, location, cookie = bounced
                    page = fake.WAF_PAGE.encode()
                    self.send_response(status)
                    self.send_header("Location", location or f"http://{self.headers['Host']}{self.path}")
                    self.send_header("Set-Cookie", cookie)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                    return
                status, payload = fake.handle(self.command, split.path, params, body, dict(self.headers))
                data = json.dumps(payload).encode() if payload is not None else b"{}"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_PUT = do_POST = do_PATCH = do_DELETE = _do

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()

        return f"http://127.0.0.1:{server.server_address[1]}", stop


class FakeSession:
    """Keeps cookies, as `requests.Session` does, and refuses to follow redirects
    (the client must pass ``allow_redirects=False``)."""

    def __init__(self, fake: FakeGrist):
        self.fake = fake
        self.cookies: dict[str, str] = {}

    def request(self, method, url, headers=None, params=None, json=None, timeout=None, allow_redirects=True,
                files=None):
        assert allow_redirects is False, "the client must not follow redirects"
        if self.fake.down:
            raise ConnectionError(f"connection refused to {url} with {headers}")
        split = urlsplit(url)
        headers = dict(headers or {})
        body = files["upload"] if files else json
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        bounced = self.fake.waf(method, split.path, dict(params or {}), body, headers)
        if bounced:
            status, location, cookie = bounced
            name, _, value = cookie.split(";")[0].partition("=")
            self.cookies[name] = value
            return Response(status, headers={"Location": location or url, "Set-Cookie": cookie}, text=self.fake.WAF_PAGE)
        status, payload = self.fake.handle(method, split.path, dict(params or {}), body, headers)
        return Response(status, payload)


def review_table(rows: list[dict] | None = None) -> Table:
    """A table shaped like the first consumer's review."""

    def probleme(f):
        if not f.get("Roles"):
            return "Rôles manquants"
        if not f.get("Raison"):
            return "Raison vide"
        return ""

    return Table(
        {"ordre": "Int", "competence": "Text", "activite": "Text", "Roles": "ChoiceList",
         "S": "Text", "Raison": "Text", "Importe": "Bool", "Probleme": "Text", "Modifie_le": "Numeric"},
        rows,
        formulas={"Probleme": probleme},
        on_create={"Modifie_le": lambda: time.time()},
    )


def classeur_table(rows: list[dict] | None = None) -> Table:
    """A table shaped like a workbook's: a Text key, pipeline figures, the
    pipeline's ``Propose`` tick and a reviewer's ``Avis``."""
    return Table(
        {"Cle": "Text", "Valeur": "Numeric", "Libelle": "Text", "Propose": "Bool", "Etat": "Text", "Avis": "Text"},
        rows,
    )
