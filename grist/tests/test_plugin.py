import asyncio
import json
import logging
import os

import pytest
from conftest import DOC, KEY, SNAP, UPS, Clock
from snakemake_interface_common.exceptions import WorkflowError

import snakemake_storage_plugin_grist as plugin
from snakemake_storage_plugin_grist import canon
from snakemake_storage_plugin_grist.state import StateStore


class Cache:
    def __init__(self):
        self.exists_in_storage = {}
        self.mtime = {}
        self.size = {}


def obj(provider, query):
    return provider.object(query)


def write_rows(o, rows):
    o.local_path().parent.mkdir(parents=True, exist_ok=True)
    o.local_path().write_text(json.dumps({"rows": rows}))


def push(provider, rows, query=UPS):
    o = obj(provider, query)
    write_rows(o, rows)
    o.store_object()
    return o


# -- queries --


@pytest.mark.parametrize(
    "query,reason",
    [
        ("table/D/T?key=a&cols=a", "unknown kind"),
        ("snapshot/D/T?cols=a", "missing key"),
        ("snapshot/D/T?key=a", "missing cols"),
        ("snapshot/D/T?key=a&cols=b&guard=c", "upsert objects only"),
        ("snapshot/D/T?key=a&cols=b&frozen=b", "upsert objects only"),
        ("upsert/D/T?key=a&cols=a,b&nonempty=b", "snapshot objects only"),
        ("snapshot/D/T?key=a&cols=b&nonempty=c", "nonempty column(s) not in cols"),
        ("upsert/D/T?key=a&cols=a,b&guard=b", "both cols and guard"),
        ("upsert/D/T?key=a&cols=a,b&frozen=c", "frozen column(s) not in cols"),
        ("upsert/D/T?key=a&cols=b", "must include its key"),
    ],
)
def test_invalid_queries(query, reason):
    result = plugin.StorageProvider.is_valid_query(query)
    assert not result.valid
    assert reason in result.reason


def test_query_defaults_and_wildcards():
    q = plugin.parse_query("snapshot/D/T?key=k&cols=k,a,b")
    assert q.nonempty == ("a", "b")
    assert plugin.parse_query("snapshot/D/T?key=k&cols=a&nonempty=").nonempty == ()
    assert plugin.parse_query("upsert/D/T?key=k&cols=k,a,b").frozen == ("a", "b")
    assert plugin.StorageProvider.is_valid_query("snapshot/{doc}/T?key=k&cols=a").valid


def test_local_suffix_is_safe():
    suffix = plugin.local_suffix_for(UPS)
    assert suffix.startswith(f"upsert/{DOC}/Revue/") and suffix.endswith(".json")
    assert not any(c in suffix for c in "?&,=")


# -- 1. GET-only planning --


def test_planning_is_get_only(make_provider, fake):
    provider = make_provider()
    push(provider, [{"ordre": 1, "competence": "a", "activite": "x"}])
    fake.get_only = True
    fake.log.clear()
    provider = make_provider()
    for query in (SNAP, UPS):
        o = obj(provider, query)
        assert o.exists()
        o.mtime()
        asyncio.run(o.inventory(Cache()))
        assert plugin.drift(query, provider.settings, local_prefix=None, session=fake.session()) == "ok"
    assert set(fake.methods()) == {"GET"}
    # One records GET per table for the provider's planning; drift makes its own.
    provider_gets = [p for m, p, _ in fake.log if p.endswith("/records")]
    assert len(provider_gets) == 1 + 2


# -- 2. canonical hash --


def test_hash_ignores_orders():
    rows_a = [{"id": 1, "fields": {"k": 1, "a": "x", "b": ["L", "y"]}}, {"id": 2, "fields": {"k": 2, "a": "z", "b": None}}]
    rows_b = [{"id": 9, "fields": {"b": None, "a": "z", "k": 2}}, {"id": 3, "fields": {"b": ["L", "y"], "k": 1, "a": "x"}}]
    h = lambda recs, cols: canon.content_hash("k", cols, canon.snapshot_rows(recs, "k", cols, cols))
    assert h(rows_a, ["a", "b"]) == h(rows_b, ["b", "a"])
    assert h(rows_a, ["a", "b"]) != h(rows_a, ["a"])


def test_empty_rows_left_out():
    records = [
        {"id": 1, "fields": {"k": 1, "a": "", "b": ["L"], "c": False}},
        {"id": 2, "fields": {"k": 2, "a": None, "b": [], "c": True}},
        {"id": 3, "fields": {"k": 0, "a": "filled", "b": None, "c": True}},
    ]
    rows = canon.snapshot_rows(records, "k", ["a", "b", "c"], ["a", "b", "c"])
    assert [r["k"] for r in rows] == [2]
    assert len(canon.snapshot_rows(records, "k", ["a"], [])) == 2


def test_push_of_open_rows_keeps_snapshot_since(make_provider, fake):
    clock = Clock()
    provider = make_provider(clock=clock)
    since = obj(provider, SNAP).mtime()
    clock.tick()
    push(provider, [{"ordre": 3, "competence": "c", "activite": "z"}, {"ordre": 4, "competence": "d"}])
    provider = make_provider(clock=clock)
    assert obj(provider, SNAP).mtime() == since
    # A reviewer answer moves it.
    fake.tables[(DOC, "Revue")].edit(2, Roles=["L", "R2"])
    clock.tick()
    provider = make_provider(clock=clock)
    assert obj(provider, SNAP).mtime() == clock.t


def test_snapshot_retrieve(make_provider, fake):
    fake.tables[(DOC, "Revue")].edit(2, Roles=["L", "R2"], Raison="parce que")
    o = obj(make_provider(), SNAP)
    o.retrieve_object()
    data = json.loads(o.local_path().read_text())
    assert [r["ordre"] for r in data["rows"]] == [2]
    assert data["rows"][0]["Roles"] == ["L", "R2"]
    assert data["hash"].startswith("sha256:")
    assert set(data) == {"doc", "table", "key", "cols", "hash", "rows"}


def test_missing_column_is_named(make_provider):
    o = obj(make_provider(), f"snapshot/{DOC}/Revue?key=ordre&cols=Roles,Nouvelle")
    with pytest.raises(WorkflowError, match="Nouvelle"):
        o.exists()


def test_empty_table_checks_columns(make_provider, fake):
    from fake_grist import review_table

    fake.tables[(DOC, "Revue")] = review_table([])
    provider = make_provider()
    assert obj(provider, SNAP).exists()
    with pytest.raises(WorkflowError, match="Absente"):
        obj(provider, f"snapshot/{DOC}/Revue?key=ordre&cols=Absente").exists()


def test_duplicate_keys_refused(make_provider, fake):
    fake.tables[(DOC, "Revue")].add({"ordre": 2, "competence": "dup"})
    with pytest.raises(WorkflowError, match="duplicate"):
        obj(make_provider(), SNAP).mtime()


# -- 3. upsert --


def test_key_sent_in_column_type(make_provider, fake):
    push(make_provider(), [{"ordre": "2", "competence": "b", "activite": "y", "Importe": "true"}])
    (put,) = fake.puts
    (record,) = put["body"]["records"]
    assert record["require"] == {"ordre": 2}
    assert record["fields"] == {"competence": "b", "activite": "y", "Importe": True}
    assert put["params"]["noparse"] == "true"
    assert len(fake.tables[(DOC, "Revue")].find(ordre=2)) == 1


def test_empty_keys_are_outside(make_provider, fake):
    fake.tables[(DOC, "Revue")].add({"ordre": 0, "competence": "exemple 2"})
    push(make_provider(), [{"ordre": 0, "competence": "nope"}, {"ordre": "", "competence": "nope"}])
    assert fake.puts == []
    assert [r["fields"]["competence"] for r in fake.tables[(DOC, "Revue")].find(ordre=0)] == ["exemple", "exemple 2"]


def test_update_only_never_creates(make_provider, fake):
    push(make_provider(), [{"ordre": 2, "Importe": True, "_update_only": True}, {"ordre": 7, "Importe": True, "_update_only": True}])
    assert fake.tables[(DOC, "Revue")].find(ordre=7) == []
    assert fake.tables[(DOC, "Revue")].find(ordre=2)[0]["fields"]["Importe"] is True
    assert all(p["params"].get("noadd") == "true" for p in fake.puts)


def test_only_cols_and_no_delete(make_provider, fake):
    o = obj(make_provider(), UPS)
    write_rows(o, [{"ordre": 1, "Roles": ["L", "R1"]}])
    with pytest.raises(WorkflowError, match="outside cols"):
        o.store_object()
    push(make_provider(), [{"ordre": 1, "competence": "a2"}])
    assert {m for m, _, _ in fake.log} <= {"GET", "PUT"}
    assert len(fake.tables[(DOC, "Revue")].rows) == 3
    for put in fake.puts:
        for record in put["body"]["records"]:
            assert set(record["fields"]) <= {"competence", "activite", "Importe"}


def test_batches_have_one_field_set(make_provider, fake):
    rows = [{"ordre": i, "competence": f"c{i}"} for i in range(3, 1200)]
    rows += [{"ordre": i, "competence": f"c{i}", "activite": "a"} for i in range(1200, 1210)]
    push(make_provider(), rows)
    sizes = [len(p["body"]["records"]) for p in fake.puts]
    assert sum(sizes) == len(rows) and max(sizes) <= 500
    for put in fake.puts:
        assert len({tuple(sorted(r["fields"])) for r in put["body"]["records"]}) == 1


def test_guard_refuses_frozen_change(make_provider, fake):
    fake.tables[(DOC, "Revue")].edit(2, S="oui")
    o = obj(make_provider(), UPS)
    write_rows(o, [{"ordre": 1, "competence": "a2"}, {"ordre": 2, "competence": "b2"}])
    with pytest.raises(WorkflowError, match="ordre=2: competence"):
        o.store_object()
    assert fake.puts == []
    # A column that is not frozen can still change on a guarded row.
    push(make_provider(), [{"ordre": 2, "competence": "b", "Importe": True}])
    assert fake.tables[(DOC, "Revue")].find(ordre=2)[0]["fields"]["Importe"] is True


def test_unchanged_rows_not_sent(make_provider, fake):
    push(make_provider(), [{"ordre": 1, "competence": "a", "activite": "x"}, {"ordre": "2", "competence": "b", "activite": "y"}])
    assert fake.puts == []
    push(make_provider(), [{"ordre": 1, "competence": "a", "activite": "x2"}, {"ordre": 2, "competence": "b", "activite": "y"}])
    assert [len(p["body"]["records"]) for p in fake.puts] == [1]


# -- 4. state --


def test_state_atomic_and_byte_stable(tmp_path, monkeypatch):
    store = StateStore(tmp_path / "s")
    store.write("q", {"hash": "h", "since": 1.0})
    path = store.path("q")
    before = path.stat().st_mtime_ns
    calls = []
    real_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (calls.append((a, b)), real_replace(a, b)))
    store.write("q", {"hash": "h", "since": 1.0})
    assert calls == [] and path.stat().st_mtime_ns == before
    store.write("q", {"hash": "h2", "since": 2.0})
    assert len(calls) == 1 and json.loads(path.read_text())["hash"] == "h2"
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_snapshot_state_byte_stable(make_provider, tmp_path):
    clock = Clock()
    obj(make_provider(clock=clock), SNAP).mtime()
    state = next((tmp_path / "state").iterdir())
    content = state.read_bytes()
    clock.tick()
    obj(make_provider(clock=clock), SNAP).mtime()
    assert state.read_bytes() == content


def test_upsert_exists_turns_false_on_drift(make_provider, fake):
    push(make_provider(), [{"ordre": 1, "competence": "a", "activite": "x"}, {"ordre": 3, "competence": "c"}])
    assert obj(make_provider(), UPS).exists()
    # An edit to a reviewer column is not drift.
    fake.tables[(DOC, "Revue")].edit(1, S="oui")
    assert obj(make_provider(), UPS).exists()
    fake.tables[(DOC, "Revue")].edit(3, competence="edited")
    assert not obj(make_provider(), UPS).exists()
    fake.tables[(DOC, "Revue")].edit(3, competence="c")
    assert obj(make_provider(), UPS).exists()
    fake.tables[(DOC, "Revue")].rows.pop()
    assert not obj(make_provider(), UPS).exists()


def test_drift_deletes_state(make_provider, fake, tmp_path):
    provider = make_provider()
    o = push(provider, [{"ordre": 1, "competence": "a", "activite": "x"}])
    assert plugin.drift(UPS, provider.settings, local_prefix=str(tmp_path / "local"), session=fake.session()) == "ok"
    assert provider.state.read(UPS) is not None and o.local_path().exists()
    fake.tables[(DOC, "Revue")].edit(1, competence="edited")
    assert plugin.drift(UPS, provider.settings, local_prefix=str(tmp_path / "local"), session=fake.session()) == "ok"
    assert provider.state.read(UPS) is None and not o.local_path().exists()
    assert not obj(make_provider(), UPS).exists()


# -- 5. secrets --


def test_key_never_leaks(make_provider, fake, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    messages = []
    provider = make_provider()
    push(provider, [{"ordre": 1, "competence": "a2"}])
    obj(provider, SNAP).mtime()
    fake.api_key = "other"
    for query in (SNAP, UPS):
        with pytest.raises(WorkflowError) as e:
            obj(make_provider(), query).retrieve_object()
        messages.append(str(e.value))
    assert "api_key" in messages[0]
    fake.down = True
    with pytest.raises(WorkflowError) as e:
        obj(make_provider(), SNAP).exists()
    messages.append(str(e.value))
    fake.down, fake.api_key = False, KEY
    fake.fail_with = 500
    with pytest.raises(WorkflowError) as e:
        obj(make_provider(), SNAP).exists()
    messages.append(str(e.value))
    texts = messages + [r.getMessage() for r in caplog.records] + [repr(provider.client)]
    texts += [p.read_text() for p in (tmp_path / "state").iterdir()]
    texts += [p.read_text() for p in (tmp_path / "local").rglob("*.json")]
    assert all(KEY not in t for t in texts)


def test_429_is_retried(make_provider, fake):
    fake.fail_with = 429
    assert obj(make_provider(), SNAP).exists()


# -- 6. unreachable --


def test_unreachable_error_raises(make_provider, fake):
    fake.down = True
    with pytest.raises(WorkflowError, match="unreachable"):
        obj(make_provider(), SNAP).exists()


def test_unreachable_assume_current(make_provider, fake, tmp_path):
    clock = Clock()
    provider = make_provider(clock=clock)
    since = obj(provider, SNAP).mtime()
    push(provider, [{"ordre": 1, "competence": "a", "activite": "x"}])
    up_since = provider.state.read(UPS)["since"]
    states = {p.name: p.read_bytes() for p in (tmp_path / "state").iterdir()}
    fake.down = True
    clock.tick()
    provider = make_provider(on_unreachable="assume-current", clock=clock)
    for query, expected in ((SNAP, since), (UPS, up_since)):
        o = obj(provider, query)
        assert o.exists() and o.mtime() == expected
    assert {p.name: p.read_bytes() for p in (tmp_path / "state").iterdir()} == states
