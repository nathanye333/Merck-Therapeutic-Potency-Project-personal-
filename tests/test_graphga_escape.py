from docking_selection.fingerprints import Fingerprinter
from strategy_planner.graphga_escape import graphga_escape


def test_graphga_generates_reproducible_distinct_scaffolds_from_run_parents():
    parents = ["CC1CCCCC1", "OC1CCCCCC1", "CC1CCNCC1"]
    fp = Fingerprinter()
    kwargs = {
        "fingerprint": fp, "screen": lambda _: {"eligible": True},
        "exclude": set(parents), "seed": 17, "limit": 8,
    }
    result = graphga_escape(parents, **kwargs)
    assert result == graphga_escape(parents, **kwargs)
    children = result["children"]
    assert 0 < len(children) <= 8
    original = {fp.scaffold(smiles, generic=True) for smiles in parents}
    evolved = {fp.scaffold(child["smiles"], generic=True) for child in children}
    assert len(evolved) == len(children) and not evolved & original
    assert all(set(child["parent_smiles"]) <= set(parents) and len(child["parent_smiles"]) >= 2
               for child in children)
