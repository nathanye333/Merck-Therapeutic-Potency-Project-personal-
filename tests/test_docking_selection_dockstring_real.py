"""Checks against the real ``dockstring`` package; skipped where it is not installed.

Everything else in this suite uses fakes, so this file is what confirms the assumptions about
DOCKSTRING's actual interface (helper names, error classes, dataset location, bundled targets).
It never docks (that needs OpenBabel and Vina) and never downloads the dataset.
"""
import pytest

dockstring = pytest.importorskip("dockstring")

from docking_selection.dockability import DockabilityChecker  # noqa: E402
from docking_selection.dockstring_data import DATASET_URL, default_dataset_path  # noqa: E402

BATTERY = [
    "CC(=O)Oc1ccccc1C(=O)O", "c1ccc2[nH]ccc2c1", "C[C@H](N)C(=O)O", "O=C1CCCN1c1ccc(cc1)S(N)(=O)=O",
    "C1C2CC3CC1CC(C2)C3", "c1ccccc1C(=O)[O-]", "C[N+](C)(C)C", "B(O)(O)c1ccccc1", "c1ccc2c(c1)ccc1ccccc12",
    "CCO.CCN", "[CH3]", "[2H]C", "C1CCC#CCC1", "[Si](C)(C)C", "not_a_smiles",
]


def test_real_helpers_are_usable_and_agree_with_the_rdkit_mirror():
    from importlib.metadata import version
    real, mirror = DockabilityChecker(backend="dockstring"), DockabilityChecker(backend="rdkit")
    assert real.backend == "dockstring_utils" and real.signature["dockstring"] == version("dockstring")
    assert DockabilityChecker().backend == "dockstring_utils"  # "auto" prefers the real helpers
    for smiles in BATTERY:
        assert real.check(smiles).reasons == mirror.check(smiles).reasons, smiles


def test_real_backend_rejects_what_dockstring_rejects():
    checker = DockabilityChecker(backend="dockstring")
    assert checker.check("CC(=O)Oc1ccccc1C(=O)O").ok
    assert checker.check("CCO.CCN").reasons == ("multiple_fragments",)
    assert checker.check("[CH3]").reasons == ("radical",)
    assert checker.check("[2H]C").reasons == ("explicit_hydrogens",)
    assert checker.check("C1CCC#CCC1").reasons == ("embedding_failed",)  # cycloheptyne cannot be embedded


def test_checking_does_not_flood_the_logs(capfd):
    # dockstring's sanitize_mol leaves RDKit's info log switched on process-wide; neither constructing the checker
    # (which probes the helpers) nor checking molecules may leave it on, or the controller's own screening would
    # print "Running Uncharger" lines into every run's logs.
    from rdkit import Chem, rdBase
    from rdkit.Chem.MolStandardize import rdMolStandardize
    before = rdBase.LogStatus()
    checker = DockabilityChecker(backend="dockstring", check_embedding=False)
    for smiles in BATTERY:
        checker.check(smiles)
    assert rdBase.LogStatus() == before
    rdMolStandardize.Uncharger().uncharge(Chem.MolFromSmiles("C[NH3+]"))  # an unrelated, ordinary RDKit call
    assert "Uncharger" not in capfd.readouterr().err


def test_dataset_location_and_url_match_the_installed_library():
    from dockstring import dataset, utils
    assert default_dataset_path() == utils.get_dataset_path()
    assert DATASET_URL == dataset.DATASET_URL


def test_the_f2_target_ships_with_the_package():
    from dockstring import list_all_target_names, load_target
    assert "F2" in list_all_target_names()
    target = load_target("F2")
    assert target.pdbqt_path.is_file() and target.conf_path.is_file()
