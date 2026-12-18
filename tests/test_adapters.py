import unittest

from workflow_controller.adapters import DiverseSelector, RDKitChemistry
from workflow_controller.contracts import Measurement


class AdapterTests(unittest.TestCase):
    def test_canonicalization_recognizes_equivalent_inputs(self):
        chemistry = RDKitChemistry()
        self.assertEqual(chemistry.screen("CCO")["canonical_smiles"], chemistry.screen("OCC")["canonical_smiles"])

    def test_invalid_filtered_and_stereo_cases(self):
        chemistry = RDKitChemistry()
        for smiles in ["", "not_smiles", "[*]C", "[Na+]"]:
            with self.assertRaises(ValueError):
                chemistry.screen(smiles)
        self.assertIn("disconnected_input", chemistry.screen("CCO.CCC")["reasons"])
        self.assertIn("unspecified_tetrahedral_stereochemistry", chemistry.screen("CC(O)CC")["reasons"])

    def test_fingerprints_preserve_size_and_chirality_settings(self):
        for chirality in (False, True):
            chemistry = RDKitChemistry(fingerprint={"radius": 3, "bits": 512, "include_chirality": chirality})
            left = chemistry.fingerprint("C[C@H](O)CC")
            right = chemistry.fingerprint("C[C@@H](O)CC")
            self.assertEqual(left.GetNumBits(), 512)
            self.assertEqual(left == right, not chirality)

    def test_selector_respects_direction_and_similarity(self):
        chemistry = RDKitChemistry()
        candidates = [{"candidate_id": str(i), "canonical_smiles": smiles,
                       "prediction": Measurement(score, "potency", "pIC50", "maximize").to_dict()}
                      for i, (smiles, score) in enumerate([("CCO", 2), ("OCC", 3), ("c1ccccc1", 1)])]
        selected = DiverseSelector(chemistry, 0.85).select(candidates, 3)
        self.assertEqual([r["candidate_id"] for r in selected], ["1", "2"])

    def test_selector_rejects_mixed_endpoints(self):
        candidates = [{"candidate_id": str(i), "canonical_smiles": "CCO",
                       "prediction": Measurement(1, endpoint, "units").to_dict()}
                      for i, endpoint in enumerate(["one", "two"])]
        with self.assertRaises(ValueError):
            DiverseSelector(RDKitChemistry()).select(candidates, 2)


if __name__ == "__main__":
    unittest.main()
