"""Grist REST client: records GET, columns GET, records PUT, attachments GET and POST.

The HTTP session is injectable: anything with
``request(method, url, headers=..., params=..., json=..., timeout=...,
allow_redirects=...)``, plus ``files=...`` for an upload, returning an object
with ``status_code``, ``headers``, ``json()`` and ``text`` will do.
The API key is only ever sent in the ``Authorization: Bearer`` header; it
never appears in a URL, a log line or an exception message. It may be a
zero-argument callable, called once, at the first request: a run that never
talks to Grist never resolves it.

Redirects are never followed. A firewall in front of Grist (Imperva/Incapsula
on grist.numerique.gouv.fr) answers a request without its cookies with a 302
to the same URL and sets the cookies; ``requests`` would follow it as a GET,
dropping the body, so a PUT of records would look like a success. A 3xx on
Grist's own host means "not applied": the same method, URL and body are sent
again, through the same session (which keeps the cookies), with a short
backoff. A redirect to another host is an error.
"""

from __future__ import annotations

import mimetypes
import time
from typing import Any, Callable, Optional, Union
from urllib.parse import quote, urljoin, urlsplit

KEY_SETTING = "api_key (SNAKEMAKE_STORAGE_GRIST_API_KEY) or credentials (SNAKEMAKE_STORAGE_GRIST_CREDENTIALS)"


class GristError(Exception):
    pass


class GristUnreachable(GristError):
    pass


class GristClient:
    def __init__(
        self,
        url: str,
        api_key: Union[str, Callable[[], Optional[str]], None] = None,
        session: Any = None,
        timeout: float = 60.0,
        retries: int = 5,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base = url.rstrip("/")
        self._api_key = api_key
        if session is None:
            import requests

            session = requests.Session()
        self.session = session
        self.timeout = timeout
        self.retries = retries
        self.sleep = sleep

    def __repr__(self) -> str:  # never show the key
        return f"GristClient({self.base!r})"

    def api_key(self) -> Optional[str]:
        """The key, resolved on first use when it was given as a callable."""
        if callable(self._api_key):
            self._api_key = self._api_key()
        return self._api_key

    def _url(self, doc: str, table: Optional[str], what: str) -> str:
        tables = f"/tables/{quote(table, safe='')}" if table else ""
        return f"{self.base}/api/docs/{quote(doc, safe='')}{tables}/{what}"

    def _request(self, method: str, doc: str, table: Optional[str], what: str, *, params=None, body=None, upload=None):
        """``table`` is None for a call on the whole document. ``upload`` is a
        (name, content, MIME type) triple, sent as multipart; `requests`
        builds the body from it again at each resend."""
        headers = {"Accept": "application/json"}
        api_key = self.api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = self._url(doc, table, what)
        where = f"{method} {what} of {doc}/{table}" if table else f"{method} {what} of {doc}"
        multipart = {}
        if upload:
            where += f", file {upload[0]!r}"
            multipart = {"files": {"upload": upload}}
        delay = 1.0
        bounce = 0.5
        for attempt in range(self.retries + 1):
            try:
                response = self.session.request(
                    method, url, headers=headers, params=params, json=body, timeout=self.timeout,
                    allow_redirects=False, **multipart,
                )
            except Exception as e:  # connection refused, DNS, timeout...
                # The exception text may quote the request; keep only its type.
                raise GristUnreachable(f"Grist at {self.base} unreachable ({where}): {type(e).__name__}") from None
            status = response.status_code
            if status == 429 and attempt < self.retries:
                self.sleep(delay)
                delay *= 2
                continue
            if 300 <= status < 400:
                location = (getattr(response, "headers", None) or {}).get("Location")
                target = urlsplit(urljoin(url, location)) if location else urlsplit(url)
                path = urlsplit(url).path
                if (target.scheme, target.netloc) != (urlsplit(url).scheme, urlsplit(url).netloc):
                    raise GristError(
                        f"Grist at {self.base} redirected {method} {path} (HTTP {status}) to another host,"
                        f" {target.hostname or '?'}: not followed"
                    )
                if attempt < self.retries:
                    # A firewall's cookie check: the request was not applied.
                    self.sleep(bounce)
                    bounce *= 2
                    continue
                raise GristError(
                    f"Grist at {self.base} kept redirecting {method} {path} (HTTP {status} after {self.retries} resends);"
                    " a firewall in front of Grist may be refusing this client"
                )
            if status in (401, 403):
                raise GristError(
                    f"Grist refused {where} (HTTP {status}): check the document's access and the {KEY_SETTING} setting"
                )
            if status == 404:
                missing = f"document {doc!r} or table {table!r}" if table else f"document {doc!r}"
                raise GristError(f"Grist found no {missing} ({where}, HTTP 404)")
            if status in (502, 503, 504):
                raise GristUnreachable(f"Grist at {self.base} unavailable ({where}, HTTP {status})")
            if status >= 400:
                raise GristError(f"Grist failed {where} (HTTP {status}): {_short(response)}")
            return response.json() if method != "PUT" else None
        raise GristError(f"Grist kept rate-limiting {where} (HTTP 429 after {self.retries} retries)")

    def get_records(self, doc: str, table: str) -> list[dict]:
        return self._request("GET", doc, table, "records")["records"]

    def get_columns(self, doc: str, table: str) -> dict[str, str]:
        """Column id -> Grist type (``Int``, ``Text``, ``Ref:T``...)."""
        columns = self._request("GET", doc, table, "columns")["columns"]
        return {c["id"]: c.get("fields", {}).get("type", "Any") for c in columns}

    def put_records(self, doc: str, table: str, records: list[dict], *, noadd: bool = False) -> None:
        params = {"noparse": "true"}
        if noadd:
            params["noadd"] = "true"
        self._request("PUT", doc, table, "records", params=params, body={"records": records})

    def get_attachments(self, doc: str) -> dict[int, str]:
        """Attachment id -> file name, over the whole document. The listing is
        not paginated: without ``limit`` it holds every attachment."""
        records = self._request("GET", doc, None, "attachments")["records"]
        return {r["id"]: r["fields"]["fileName"] for r in records}

    def add_attachment(self, doc: str, name: str, content: bytes) -> int:
        """Upload one file and return its attachment id. Grist answers HTTP
        500 to a file sent without a MIME type."""
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        (attachment,) = self._request("POST", doc, None, "attachments", upload=(name, content, mime))
        return attachment


def _short(response: Any) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict) and "error" in payload:
            return str(payload["error"])[:300]
    except Exception:
        pass
    return str(getattr(response, "text", ""))[:300]
