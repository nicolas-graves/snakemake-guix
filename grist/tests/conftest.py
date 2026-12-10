import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_grist import FakeGrist, classeur_table, review_table  # noqa: E402

import snakemake_storage_plugin_grist as plugin  # noqa: E402
from snakemake_storage_plugin_grist.client import GristClient  # noqa: E402

DOC = "Doc1"
KEY = "s3cret-key"


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def tick(self, dt: float = 10.0) -> float:
        self.t += dt
        return self.t


@pytest.fixture
def fake():
    g = FakeGrist(api_key=KEY)
    g.tables[(DOC, "Revue")] = review_table(
        [
            {"ordre": 0, "competence": "exemple", "Roles": ["L", "R1"], "Raison": "ex"},
            {"ordre": 1, "competence": "a", "activite": "x"},
            {"ordre": 2, "competence": "b", "activite": "y"},
        ]
    )
    # An example row with an empty key, ticked: outside every object.
    g.tables[(DOC, "Classeur")] = classeur_table([{"Cle": "", "Libelle": "exemple", "Propose": True}])
    return g


@pytest.fixture
def make_provider(tmp_path, fake):
    def make(on_unreachable="error", clock=None):
        settings = plugin.StorageProviderSettings(
            url="https://grist.example", api_key=KEY, on_unreachable=on_unreachable,
            state_dir=str(tmp_path / "state"),
        )
        provider = plugin.StorageProvider(
            local_prefix=tmp_path / "local", logger=logging.getLogger("grist-test"), settings=settings
        )
        provider.client = GristClient("https://grist.example", KEY, session=fake.session(), sleep=lambda s: None)
        provider.clock = clock or Clock()
        return provider

    return make


SNAP = f"snapshot/{DOC}/Revue?key=ordre&cols=Roles,S,Raison,Probleme,Modifie_le&nonempty=Roles,S,Raison"
UPS = f"upsert/{DOC}/Revue?key=ordre&cols=ordre,competence,activite,Importe&guard=Roles,S,Raison&frozen=competence,activite"
CLASSEUR = f"upsert/{DOC}/Classeur?key=Cle&cols=Cle,Valeur,Libelle,Propose&guard=Avis&frozen=&absent=Propose:false"
