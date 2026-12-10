"""Test 7: the plugin through Snakemake, against a fake Grist over HTTP.

Each run is a separate `snakemake` process, configured as a consumer would:
the `storage grist:` directive and the key in SNAKEMAKE_STORAGE_GRIST_API_KEY.
The runs always ask for `grist_all`, a no-output rule whose inputs are the
storage objects, never for the objects themselves.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import DOC, KEY
from fake_grist import FakeGrist, classeur_table, review_table

SRC = Path(__file__).resolve().parents[1] / "src"

SNAKEFILE = r'''
import json, os

storage grist:
    provider="grist",
    url=config["url"],

SNAP = "snapshot/{doc}/Revue?key=ordre&cols=Roles,S,Raison,Probleme,Modifie_le&nonempty=Roles,S,Raison"
UPS = "upsert/{doc}/Revue?key=ordre&cols=ordre,competence,activite,Importe&guard=Roles,S,Raison&frozen=competence,activite"
DOC = config["doc"]

def record_run(name):
    with open("runs.log", "a") as f:
        f.write(name + "\n")

def drift_param(query):
    if not config.get("drift"):
        return lambda wildcards: "ok"
    from snakemake_storage_plugin_grist import drift
    return lambda wildcards: drift(query, {"url": config["url"]})

rule grist_all:
    input:
        storage.grist(UPS.format(doc=DOC)),
        "out/reader.txt",

rule pull:
    input:
        storage.grist(SNAP.format(doc=DOC)),
    output:
        "state/pull.json",
    params:
        drift=drift_param(SNAP.format(doc=DOC)),
    run:
        record_run("pull")
        rows = json.load(open(input[0]))["rows"]
        done = [{"ordre": r["ordre"], "Roles": r["Roles"], "Raison": r["Raison"]} for r in rows if not r["Probleme"]]
        with open(output[0], "w") as f:
            json.dump({"imported": done}, f, sort_keys=True)

rule reader:
    input:
        "state/pull.json",
    output:
        "out/reader.txt",
    run:
        record_run("reader")
        with open(output[0], "w") as f:
            f.write(str(len(json.load(open(input[0]))["imported"])))

rule push:
    input:
        "data/file.json",
        "state/pull.json",
    output:
        storage.grist(UPS.format(doc=DOC)),
    params:
        drift=drift_param(UPS.format(doc=DOC)),
    run:
        record_run("push")
        imported = {r["ordre"] for r in json.load(open(input[1]))["imported"]}
        rows = []
        for r in json.load(open(input[0])):
            if r["ordre"] in imported:
                rows.append({"ordre": r["ordre"], "Importe": True, "_update_only": True})
            else:
                rows.append({**r, "Importe": False})
        with open(output[0], "w") as f:
            json.dump({"rows": rows}, f)
'''

FILE_ROWS = [
    {"ordre": 1, "competence": "a", "activite": "x"},
    {"ordre": 2, "competence": "b", "activite": "y"},
]


@pytest.fixture
def server():
    fake = FakeGrist(api_key=KEY)
    fake.tables[(DOC, "Revue")] = review_table([{"ordre": 0, "competence": "exemple", "Roles": ["L", "R1"], "Raison": "ex"}])
    url, stop = fake.serve()
    yield fake, url
    stop()


@pytest.fixture
def workdir(tmp_path):
    (tmp_path / "Snakefile").write_text(SNAKEFILE)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "file.json").write_text(json.dumps(FILE_ROWS))
    return tmp_path


def snakemake(workdir, url, *args, drift=False, env_extra=None, target="grist_all"):
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(SRC), os.environ.get("PYTHONPATH", "")]),
        "SNAKEMAKE_STORAGE_GRIST_API_KEY": KEY,
    }
    # Keep the user's Snakemake profile and any other Grist key out of the test.
    for name in ("SNAKEMAKE_PROFILE", "GRIST_API_KEY", "SNAKEMAKE_STORAGE_GRIST_CREDENTIALS",
                 "SNAKEMAKE_STORAGE_GRIST_SOPS"):
        env.pop(name, None)
    for name, value in (env_extra or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    cmd = [
        sys.executable, "-m", "snakemake", target, "--cores", "1",
        "--storage-grist-max-requests-per-second", "100", *args,
        "--config", f"url={url}", f"doc={DOC}", f"drift={'1' if drift else ''}",
    ]
    result = subprocess.run(cmd, cwd=workdir, env=env, capture_output=True, text=True, timeout=300)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert KEY not in output
    return output


def runs(workdir):
    log = workdir / "runs.log"
    lines = log.read_text().split() if log.exists() else []
    log.unlink(missing_ok=True)
    return sorted(lines)


def wait():
    # Snakemake compares mtimes; make sure the next recorded time is later.
    time.sleep(1.1)


@pytest.fixture(params=[False, True], ids=["plain", "drift"])
def use_drift(request):
    return request.param


def test_through_snakemake(server, workdir, use_drift):
    fake, url = server
    table = fake.tables[(DOC, "Revue")]
    run = lambda *a: snakemake(workdir, url, *a, drift=use_drift)

    # The first run pulls and pushes.
    run()
    assert runs(workdir) == ["pull", "push", "reader"]
    assert len(table.find(ordre=1)) == 1 and len(table.find(ordre=2)) == 1
    assert sum(1 for m in fake.methods() if m == "PUT") == 1

    # A second run does nothing; a dry run only sends GET requests.
    wait()
    assert "Nothing to be done" in run()
    assert runs(workdir) == []
    fake.get_only = True
    fake.log.clear()
    run("-n")
    assert set(fake.methods()) == {"GET"}
    fake.get_only = False

    # An answer that the pull does not import yet: the pull reruns, and
    # Snakemake reruns its dependents in the same run ("updated by another
    # job"). Its receipt is byte-stable, so the push sends nothing and the
    # next run does nothing.
    wait()
    puts = len(fake.puts)
    table.edit(1, Roles=["L", "R2"])
    run()
    assert runs(workdir) == ["pull", "push", "reader"]
    assert len(fake.puts) == puts
    wait()
    assert "Nothing to be done" in run()
    assert runs(workdir) == []

    # An answer that is imported: the pull and its readers rerun. The push
    # is one of them, and only ticks Importe on the answered row.
    wait()
    puts = len(fake.puts)
    table.edit(1, Raison="parce que")
    run()
    assert runs(workdir) == ["pull", "push", "reader"]
    assert [r["fields"] for p in fake.puts[puts:] for r in p["body"]["records"]] == [{"Importe": True}]
    wait()
    assert "Nothing to be done" in run()
    assert runs(workdir) == []

    # A push that adds rows does not rerun the pull, although Grist fills a
    # trigger-formula column on the new row.
    wait()
    (workdir / "data" / "file.json").write_text(json.dumps(FILE_ROWS + [{"ordre": 3, "competence": "c", "activite": "z"}]))
    run()
    assert runs(workdir) == ["push"]
    assert table.find(ordre=3)[0]["fields"]["Modifie_le"]
    wait()
    assert "Nothing to be done" in run()
    assert runs(workdir) == []

    # An edit to a pipeline-owned column reruns only the push.
    wait()
    table.edit(2, competence="edited in the browser")
    run()
    # Snakemake rechecks exists() of the target's storage inputs, so this
    # works without drift() as a param; the drift variant shows it is harmless.
    assert runs(workdir) == ["push"]
    assert table.find(ordre=2)[0]["fields"]["competence"] == "b"
    wait()
    assert "Nothing to be done" in run()
    assert runs(workdir) == []


def test_key_from_a_credentials_reference(server, workdir, tmp_path):
    """No key exported: the key comes from a SOPS reference, through a fake sops that logs its calls."""
    fake, url = server
    log = tmp_path / "sops.log"
    sops = tmp_path / "fake-sops"
    sops.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"print(json.dumps({{'api_key': {KEY!r}}}))\n"
    )
    sops.chmod(0o755)
    secret = tmp_path / "operator.sops.yaml"
    secret.write_text("grist: {api_key: ENC[...]}\nsops: {version: 3.13.3}\n")
    env = {
        "SNAKEMAKE_STORAGE_GRIST_API_KEY": None,
        "SNAKEMAKE_STORAGE_GRIST_CREDENTIALS": f"{secret}#grist",
        "SNAKEMAKE_STORAGE_GRIST_SOPS": str(sops),
    }
    fake.get_only = True
    snakemake(workdir, url, "-n", env_extra=env)
    assert fake.log and set(fake.methods()) == {"GET"}
    # One decryption per process.
    assert log.read_text().splitlines() == [f"--decrypt --output-type json --extract [\"grist\"] {secret}"]


ABSENT_SNAKEFILE = r"""
import json

storage grist:
    provider="grist",
    url=config["url"],

UPS = "upsert/{doc}/Classeur?key=Cle&cols=Cle,Valeur,Propose&guard=Avis&frozen=&absent=Propose:false"

rule grist_classeur:
    input:
        storage.grist(UPS.format(doc=config["doc"])),

rule push:
    input:
        "data/classeur.json",
    output:
        storage.grist(UPS.format(doc=config["doc"])),
    run:
        with open("runs.log", "a") as f:
            f.write("push\n")
        rows = [{**r, "Propose": True} for r in json.load(open(input[0]))]
        with open(output[0], "w") as f:
            json.dump({"rows": rows}, f)
"""

CLASSEUR_ROWS = [
    {"Cle": "A1203 · STE → Vert", "Valeur": 1},
    {"Cle": "brest||||", "Valeur": 2},
    {"Cle": "inserjeunes|Apprentissage|TH5 X||", "Valeur": 3},
]


def test_absent_through_snakemake(tmp_path):
    fake = FakeGrist(api_key=KEY)
    fake.tables[(DOC, "Classeur")] = classeur_table([{"Cle": "", "Libelle": "exemple", "Propose": True}])
    table = fake.tables[(DOC, "Classeur")]
    url, stop = fake.serve()
    (tmp_path / "Snakefile").write_text(ABSENT_SNAKEFILE)
    (tmp_path / "data").mkdir()
    data = tmp_path / "data" / "classeur.json"
    propose = lambda: {r["fields"]["Cle"]: r["fields"]["Propose"] for r in table.rows}
    run = lambda *a: snakemake(tmp_path, url, *a, target="grist_classeur")
    try:
        data.write_text(json.dumps(CLASSEUR_ROWS, ensure_ascii=False))
        run()
        assert runs(tmp_path) == ["push"]
        assert propose() == {"": True, **{r["Cle"]: True for r in CLASSEUR_ROWS}}

        # A build that drops a key marks it absent, and nothing else.
        wait()
        data.write_text(json.dumps(CLASSEUR_ROWS[:2], ensure_ascii=False))
        puts = len(fake.puts)
        run()
        assert runs(tmp_path) == ["push"]
        assert propose() == {"": True, "A1203 · STE → Vert": True, "brest||||": True,
                             "inserjeunes|Apprentissage|TH5 X||": False}
        assert [(p["params"].get("noadd"), p["body"]["records"]) for p in fake.puts[puts:]] == [
            ("true", [{"require": {"Cle": "inserjeunes|Apprentissage|TH5 X||"}, "fields": {"Propose": False}}])
        ]
        wait()
        assert "Nothing to be done" in run()
        assert runs(tmp_path) == []

        # Someone ticks the absent row by hand: exists() turns false and the push reruns.
        wait()
        (row,) = table.find(Cle="inserjeunes|Apprentissage|TH5 X||")
        table.set(row["id"], Propose=True)
        run()
        assert runs(tmp_path) == ["push"]
        assert propose()["inserjeunes|Apprentissage|TH5 X||"] is False
        wait()
        assert "Nothing to be done" in run()
        assert runs(tmp_path) == []

        # The key comes back: the normal upsert ticks it again.
        wait()
        data.write_text(json.dumps(CLASSEUR_ROWS, ensure_ascii=False))
        run()
        assert runs(tmp_path) == ["push"]
        assert propose() == {"": True, **{r["Cle"]: True for r in CLASSEUR_ROWS}}
        wait()
        assert "Nothing to be done" in run()
        assert runs(tmp_path) == []
        assert "DELETE" not in fake.methods()
    finally:
        stop()
