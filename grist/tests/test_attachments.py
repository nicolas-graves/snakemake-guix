"""0.4.0: an upsert fills Attachments columns from local files."""

import asyncio
import hashlib

import pytest
from conftest import DOC, KEY
from fake_grist import Table
from snakemake_interface_common.exceptions import WorkflowError
from test_plugin import Cache, obj, push

import snakemake_storage_plugin_grist as plugin
from snakemake_storage_plugin_grist.client import GristClient

CAS = f"upsert/{DOC}/Cas?key=Cle&cols=Cle,Titre,Capture&frozen="


def name(stem, content, ext=".png"):
    return f"{stem}-{hashlib.sha256(content).hexdigest()[:12]}{ext}"


@pytest.fixture
def images(tmp_path, monkeypatch, fake):
    """Two images in Snakemake's working directory; paths are relative to it."""
    fake.tables[(DOC, "Cas")] = Table({"Cle": "Text", "Titre": "Text", "Capture": "Attachments"})
    # A file that a person attached: ids do not start at 1 for the plugin.
    fake.attachments[DOC] = [("photo.png", b"photo")]
    monkeypatch.chdir(tmp_path)
    (tmp_path / "img").mkdir()
    (tmp_path / "img/a.png").write_bytes(b"\x89PNG a\r\n\r\n--")
    (tmp_path / "img/b.png").write_bytes(b"\x89PNG b")
    return tmp_path / "img"


def row(*paths, cle="svg"):
    return {"Cle": cle, "Titre": "t", "Capture": list(paths)}


def cell(fake, cle="svg"):
    return fake.tables[(DOC, "Cas")].find(Cle=cle)[0]["fields"]["Capture"]


def writes(fake):
    return [m for m in fake.methods() if m != "GET"]


def test_first_upload_then_no_write(make_provider, fake, images):
    provider = make_provider()
    push(provider, [row("img/a.png")], CAS)
    assert fake.attachments[DOC][1:] == [(name("a", b"\x89PNG a\r\n\r\n--"), b"\x89PNG a\r\n\r\n--")]
    assert cell(fake) == ["L", 2]
    state = provider.state.path(CAS).read_bytes()
    assert provider.state.read(CAS)["attachments"] == ["Capture"]
    assert obj(make_provider(), CAS).exists()
    fake.log.clear()
    # Same content from an absolute path: nothing to upload, nothing to change.
    push(make_provider(), [row(str(images / "a.png"))], CAS)
    assert writes(fake) == [] and provider.state.path(CAS).read_bytes() == state


def test_changed_content_is_uploaded(make_provider, fake, images):
    push(make_provider(), [row("img/a.png")], CAS)
    (images / "a.png").write_bytes(b"other")
    push(make_provider(), [row("img/a.png")], CAS)
    assert cell(fake) == ["L", 3] and fake.attachments[DOC][2] == (name("a", b"other"), b"other")
    # Back to the first content: the document still has it.
    (images / "a.png").write_bytes(b"\x89PNG a\r\n\r\n--")
    push(make_provider(), [row("img/a.png")], CAS)
    assert cell(fake) == ["L", 2] and len(fake.attachments[DOC]) == 3


def test_two_files_and_a_shared_one(make_provider, fake, images):
    push(make_provider(), [row("img/a.png", "img/b.png"), row("img/b.png", cle="table")], CAS)
    assert cell(fake) == ["L", 2, 3] and cell(fake, "table") == ["L", 3]
    assert len(fake.attachments[DOC]) == 3
    # The order of the files is part of the cell.
    push(make_provider(), [row("img/b.png", "img/a.png")], CAS)
    assert cell(fake) == ["L", 3, 2] and len(fake.attachments[DOC]) == 3


@pytest.mark.parametrize("empty", [None, []])
def test_emptied_cell(make_provider, fake, images, empty):
    push(make_provider(), [row("img/a.png")], CAS)
    push(make_provider(), [{**row(), "Capture": empty}], CAS)
    assert cell(fake) is None
    # The file stays in the document, and an empty cell is stable.
    assert len(fake.attachments[DOC]) == 2
    fake.log.clear()
    push(make_provider(), [{**row(), "Capture": empty}], CAS)
    assert writes(fake) == [] and obj(make_provider(), CAS).exists()


def test_missing_file_writes_nothing(make_provider, fake, images):
    with pytest.raises(WorkflowError, match=r"Cle=\"table\", Capture: cannot read img/none.png"):
        push(make_provider(), [row("img/a.png"), row("img/none.png", cle="table")], CAS)
    assert writes(fake) == [] and len(fake.attachments[DOC]) == 1


@pytest.mark.parametrize("bad", ["img/a.png", ["L", 1], [""], 3, False])
def test_cell_must_be_a_list_of_paths(make_provider, fake, images, bad):
    with pytest.raises(WorkflowError, match="must be a list of file paths"):
        push(make_provider(), [{**row(), "Capture": bad}], CAS)
    assert writes(fake) == []


def test_edit_by_hand_is_drift_and_planning_is_get_only(make_provider, fake, images):
    provider = make_provider()
    push(provider, [row("img/a.png")], CAS)
    fake.get_only = True
    fake.log.clear()
    planning = make_provider()
    o = obj(planning, CAS)
    assert o.exists()
    asyncio.run(o.inventory(Cache()))
    # One records GET and one attachments GET.
    assert fake.methods() == ["GET", "GET"]
    assert plugin.drift(CAS, provider.settings, local_prefix=None, session=fake.session()) == "ok"
    assert provider.state.read(CAS) is not None
    fake.tables[(DOC, "Cas")].set(1, Capture=["L", 1])
    assert not obj(make_provider(), CAS).exists()
    assert plugin.drift(CAS, provider.settings, local_prefix=None, session=fake.session()) == "ok"
    assert provider.state.read(CAS) is None


def test_no_attachments_request_without_such_a_column(make_provider, fake, images):
    query = f"upsert/{DOC}/Cas?key=Cle&cols=Cle,Titre&frozen="
    push(make_provider(), [{"Cle": "svg", "Titre": "t"}], query)
    assert obj(make_provider(), query).exists()
    assert not any(path.endswith("/attachments") for _, path, _ in fake.log)


def test_frozen_attachments_compare_by_name(make_provider, fake, images):
    query = f"upsert/{DOC}/Cas?key=Cle&cols=Cle,Capture&guard=Titre&frozen=Capture"
    push(make_provider(), [row("img/a.png")], CAS)
    fake.log.clear()
    push(make_provider(), [{"Cle": "svg", "Capture": ["img/a.png"]}], query)
    with pytest.raises(WorkflowError, match="frozen"):
        push(make_provider(), [{"Cle": "svg", "Capture": ["img/b.png"]}], query)
    assert writes(fake) == []


def test_upload_bounced_by_waf_over_http(make_provider, fake, images):
    """With a real `requests.Session`: the same multipart body, three times."""
    (images / 'é "1" 100%.png').write_bytes(b"\x89PNG a")
    url, stop = fake.serve()
    try:
        provider = make_provider()
        provider.client = GristClient(url, KEY, sleep=lambda s: None)
        fake.waf_bounces, fake.waf_method = 2, "POST"
        push(provider, [row('img/é "1" 100%.png')], CAS)
    finally:
        stop()
    sent = [s for s in fake.seen if s["method"] == "POST"]
    assert [s["body"] for s in sent] == [(name("é _1_ 100_", b"\x89PNG a"), b"\x89PNG a", "image/png")] * 3
    assert sent[0]["path"] == sent[2]["path"] == f"/api/docs/{DOC}/attachments"
    assert "incap_ses_1" in sent[2]["cookie"]
    assert len(fake.attachments[DOC]) == 2 and cell(fake) == ["L", 2]


def test_upload_retried_on_429(make_provider, fake, images):
    fake.fail_with, fake.fail_method = 429, "POST"
    push(make_provider(), [row("img/a.png")], CAS)
    assert writes(fake) == ["POST", "POST", "PUT"]
    assert len(fake.attachments[DOC]) == 2 and cell(fake) == ["L", 2]


def test_failed_upload_names_the_file_and_writes_no_row(make_provider, fake, images):
    fake.fail_with, fake.fail_method = 413, "POST"
    with pytest.raises(WorkflowError, match="a-[0-9a-f]{12}.png.*413") as e:
        push(make_provider(), [row("img/a.png")], CAS)
    assert KEY not in str(e.value) and fake.puts == []
