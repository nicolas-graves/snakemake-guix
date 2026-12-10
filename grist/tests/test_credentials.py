"""The `credentials` reference: a section of a SOPS document, decrypted by a fake sops at the first request only.

The fake sops is a Python script that logs its arguments and prints a JSON document; no real secret and no real sops
are involved.
"""

import json
import logging
import sys

import pytest
from conftest import DOC, KEY, SNAP
from snakemake_interface_common.exceptions import WorkflowError

import snakemake_storage_plugin_grist as plugin
from snakemake_storage_plugin_grist import credentials as cred
from snakemake_storage_plugin_grist.client import GristClient

DOCUMENT = {"other": {"password": "not-this-one"}, "grist": {"api_key": KEY}, "nested": {"grist": {"api_key": KEY}}}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    cred.cache_clear()
    for name in ("SNAKEMAKE_STORAGE_GRIST_API_KEY", "SNAKEMAKE_STORAGE_GRIST_CREDENTIALS"):
        monkeypatch.delenv(name, raising=False)
    yield
    cred.cache_clear()


@pytest.fixture
def sops(tmp_path, monkeypatch):
    """A fake sops: logs its argv to sops.log and prints the extracted section of DOCUMENT (or fails)."""
    log = tmp_path / "sops.log"
    script = tmp_path / "fake-sops"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, re, sys\n"
        f"log, doc = {str(log)!r}, {json.dumps(DOCUMENT)!r}\n"
        "open(log, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "data = json.loads(doc)\n"
        "if '--extract' in sys.argv:\n"
        "    key = json.loads(re.fullmatch(r'\\[(.*)\\]', sys.argv[sys.argv.index('--extract') + 1]).group(1))\n"
        "    if key not in data:\n"
        "        sys.exit('component [' + key + '] not found')\n"
        "    data = data[key]\n"
        "print(json.dumps(data))\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv(cred.SOPS_ENV, str(script))
    secret = tmp_path / "operator.sops.yaml"
    secret.write_text("grist:\n  api_key: ENC[...]\nsops:\n  version: 3.13.3\n")

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return secret, calls


def provider_with(tmp_path, fake, **settings):
    s = plugin.StorageProviderSettings(url="https://grist.example", state_dir=str(tmp_path / "state"), **settings)
    provider = plugin.StorageProvider(local_prefix=tmp_path / "local", logger=logging.getLogger("grist-test"), settings=s)
    provider.client = GristClient(
        "https://grist.example", lambda: plugin.resolve_api_key(s), session=fake.session(), sleep=lambda _: None
    )
    return provider


def test_reference_extracts_one_section(sops):
    secret, calls = sops
    assert cred.load_api_key(f"{secret}#grist") == KEY
    assert cred.load_api_key(f"{secret}#nested.grist") == KEY
    assert calls() == [
        ["--decrypt", "--output-type", "json", "--extract", '["grist"]', str(secret)],
        ["--decrypt", "--output-type", "json", "--extract", '["nested"]', str(secret)],
    ]
    # Decrypted once per process and section.
    cred.load_api_key(f"{secret}#grist")
    assert len(calls()) == 2


def test_resolution_is_lazy_and_once(tmp_path, fake, sops):
    secret, calls = sops
    provider = provider_with(tmp_path, fake, credentials=f"{secret}#grist")
    assert calls() == []  # building the provider decrypts nothing
    assert provider.object(SNAP).exists()
    provider.object(SNAP).mtime()
    provider.invalidate(DOC, "Revue")
    provider.object(SNAP).exists()
    assert len(calls()) == 1
    assert provider.api_key() == KEY


def test_explicit_key_takes_precedence(tmp_path, fake, sops, monkeypatch):
    secret, calls = sops
    provider = provider_with(tmp_path, fake, api_key=KEY, credentials=f"{secret}#missing")
    assert provider.object(SNAP).exists()
    monkeypatch.setenv("SNAKEMAKE_STORAGE_GRIST_API_KEY", KEY)
    assert plugin.resolve_api_key({"credentials": f"{secret}#missing"}) == KEY
    assert calls() == []


def test_reference_from_the_environment(sops, monkeypatch):
    secret, _ = sops
    monkeypatch.setenv("SNAKEMAKE_STORAGE_GRIST_CREDENTIALS", f"{secret}#grist")
    assert plugin.resolve_api_key({}) == KEY
    assert plugin.resolve_api_key({"url": "x"}) == KEY


@pytest.mark.parametrize(
    "fragment,message",
    [
        ("#absent", "sops failed to decrypt section absent"),
        ("#grist.deeper", "no key 'grist.deeper'"),
        ("#other", "section other has no api_key string"),
        ("#", "empty key"),
        ("#grist..x", "empty key"),
    ],
)
def test_errors_name_file_and_section_never_a_value(sops, fragment, message):
    secret, _ = sops
    with pytest.raises(cred.CredentialsError) as e:
        cred.load_api_key(f"{secret}{fragment}")
    assert message in str(e.value) and str(secret) in str(e.value)
    assert KEY not in str(e.value) and "not-this-one" not in str(e.value)


def test_missing_file_and_missing_sops(tmp_path, sops, monkeypatch):
    secret, _ = sops
    with pytest.raises(cred.CredentialsError, match="cannot read credentials file"):
        cred.load_api_key(f"{tmp_path / 'absent.sops.yaml'}#grist")
    monkeypatch.setenv(cred.SOPS_ENV, str(tmp_path / "no-such-sops"))
    with pytest.raises(cred.CredentialsError, match="cannot run sops"):
        cred.load_api_key(f"{secret}#grist")


def test_a_failed_resolution_is_a_workflow_error_even_when_assuming_current(tmp_path, fake, sops):
    secret, _ = sops
    s = plugin.StorageProviderSettings(
        url="https://grist.example", state_dir=str(tmp_path / "state"), credentials=f"{secret}#absent",
        on_unreachable="assume-current",
    )
    provider = provider_with(tmp_path, fake, credentials=f"{secret}#absent", on_unreachable="assume-current")
    with pytest.raises(WorkflowError, match="sops failed") as e:
        provider.object(SNAP).exists()
    assert KEY not in str(e.value)
    with pytest.raises(WorkflowError, match="sops failed"):
        provider.api_key()
    assert s.credentials  # the settings keep the reference, never the key
    assert provider.settings.api_key is None


def test_drift_reads_the_reference(tmp_path, fake, sops):
    secret, calls = sops
    provider = provider_with(tmp_path, fake, credentials=f"{secret}#grist")
    # No state entry: drift sends nothing and decrypts nothing.
    assert plugin.drift(SNAP, {"url": "https://grist.example", "credentials": f"{secret}#grist",
                               "state_dir": str(tmp_path / "state")}, local_prefix=None, session=fake.session()) == "ok"
    assert calls() == []
    provider.object(SNAP).mtime()  # records a state entry
    assert plugin.drift(SNAP, {"url": "https://grist.example", "credentials": f"{secret}#grist",
                               "state_dir": str(tmp_path / "state")}, local_prefix=None, session=fake.session()) == "ok"
    assert len(calls()) == 1  # cached across the provider and drift
