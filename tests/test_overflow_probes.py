from types import SimpleNamespace

from rdkit import DataStructs

from docking_selection import overflow_probes


def test_overflow_probes_preserve_original_shortlist_and_only_swap_spare_slots(monkeypatch):
    class Fingerprints:
        def mol(self, smiles):
            return smiles

        def fingerprint(self, smiles):
            vector = DataStructs.ExplicitBitVect(64)
            vector.SetBit(int(smiles))
            return vector

        def scaffold(self, smiles, *, generic):
            return smiles

    monkeypatch.setattr(overflow_probes.QED, "qed", lambda _: 0.8)
    selector = SimpleNamespace(fingerprinter=Fingerprints(), config=SimpleNamespace(max_similarity=0.88))
    pool = [
        {"candidate_id": str(i), "canonical_smiles": str(i),
         "prediction": {"raw_docking_score": -20 + i}}
        for i in range(1, 21)
    ]
    selection = [{"candidate_id": str(i), "reason": "portfolio"} for i in range(1, 11)]
    report = {"ranked": [{"candidate_id": str(i), "scaffold": str(i), "selected": i <= 10,
                          "slot": i if i <= 10 else None} for i in range(1, 21)]}
    kwargs = dict(pool=pool, reserved=["11", "14", "21"], selector=selector,
                  main_limit=10, round_id=2, prior_best=-10)
    unchanged, audit = overflow_probes.swap_overflow_probes(selection, report, unused_followup=0, **kwargs)
    assert unchanged == selection and not audit["swaps"]

    swapped, audit = overflow_probes.swap_overflow_probes(selection, report, unused_followup=2, **kwargs)
    assert len(swapped) == len(selection)
    assert swapped[:8] == selection[:8]
    assert [p["candidate_id"] for p in swapped[-2:]] == ["15", "12"]
    assert [p["replaced_candidate_id"] for p in audit["swaps"]] == ["10", "9"]
    assert [p["rank_band"] for p in audit["swaps"]] == ["middle", "lower"]
