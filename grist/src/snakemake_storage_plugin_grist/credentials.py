"""The Grist API key, read from a section of a SOPS-encrypted document.

The ``credentials`` setting is a reference ``PATH#key.subkey``, the same shape
as sqlsink's: one SOPS document can hold every secret of a deployment, and
the plugin reads one section of it. The section is a mapping with an
``api_key`` string:

    grist:
      api_key: ...

    credentials: secrets/operator.sops.yaml#grist

The document is always decrypted by ``sops`` (``$SNAKEMAKE_STORAGE_GRIST_SOPS``,
default ``sops`` on PATH), and only the first key of the section is extracted
(``sops --extract``). Sops finds its age identity in its own environment
(``SOPS_AGE_KEY_FILE``, ``SOPS_AGE_KEY_CMD``...). A plaintext file is refused.

Each (file, mtime, section) is decrypted at most once per process. Error
messages name the file and the section, never a value.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .client import GristError

SOPS_ENV = "SNAKEMAKE_STORAGE_GRIST_SOPS"

_cache: dict[tuple[str, int, str], str] = {}


class CredentialsError(GristError):
    """The credentials reference is invalid, or its section cannot be read."""


def split_reference(reference: str) -> tuple[Path, list[str]]:
    path, sep, fragment = str(reference).partition("#")
    if not path:
        raise CredentialsError(f"credentials reference {reference!r} names no file")
    keys = fragment.split(".") if sep else []
    if sep and not all(keys):
        raise CredentialsError(f"{path}: empty key in credentials reference '#{fragment}'")
    return Path(path), keys


def _decrypt(path: Path, keys: list[str]) -> object:
    sops = os.environ.get(SOPS_ENV) or "sops"
    cmd = [sops, "--decrypt", "--output-type", "json"]
    if keys:
        cmd += ["--extract", f"[{json.dumps(keys[0])}]"]
    try:
        proc = subprocess.run(cmd + [str(path)], capture_output=True, text=True, check=False)
    except OSError as e:
        raise CredentialsError(f"{path}: cannot run sops ({sops}): {e.strerror or type(e).__name__}") from None
    if proc.returncode != 0:
        # sops reports metadata, key and file problems on stderr, never a decrypted value.
        raise CredentialsError(
            f"{path}: sops failed to decrypt section {'.'.join(keys) or '(whole document)'}: "
            f"{proc.stderr.strip()[-500:]}"
        )
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise CredentialsError(f"{path}: sops produced output that is not JSON") from None


def load_api_key(reference: str) -> str:
    """The ``api_key`` of the section named by ``reference`` (``PATH#a.b``)."""
    path, keys = split_reference(reference)
    section = ".".join(keys) or "(whole document)"
    try:
        st = os.stat(path)
    except OSError as e:
        raise CredentialsError(f"{path}: cannot read credentials file: {e.strerror}") from None
    cache_key = (os.path.realpath(path), st.st_mtime_ns, ".".join(keys))
    if cache_key in _cache:
        return _cache[cache_key]
    node = _decrypt(path, keys)
    for i, k in enumerate(keys[1:], start=2):
        if not isinstance(node, dict) or k not in node:
            raise CredentialsError(f"{path}: no key '{'.'.join(keys[:i])}' in the credentials document")
        node = node[k]
    if not isinstance(node, dict):
        raise CredentialsError(f"{path}: section {section} is not a mapping")
    key = node.get("api_key")
    if not isinstance(key, str) or not key.strip():
        raise CredentialsError(f"{path}: section {section} has no api_key string")
    _cache[cache_key] = key.strip()
    return _cache[cache_key]


def cache_clear() -> None:
    _cache.clear()
