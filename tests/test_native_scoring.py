"""Opt-in executable compatibility checks; these weights have no scientific meaning."""
import math

import pytest

pytestmark = pytest.mark.native


@pytest.mark.parametrize("descriptor_count", [0, 10])
def test_real_chemprop_cli_with_untrained_fixture(tmp_path, descriptor_count):
    torch = pytest.importorskip("torch")
    pytest.importorskip("chemprop")
    from chemprop import models, nn
    from chemprop.models.utils import save_model
    from chemprop.nn.transforms import ScaleTransform
    from chemistry_scoring.descriptors import expected_descriptor_dim_from_checkpoint
    from chemistry_scoring.scoring import score_candidates_with_chemprop

    torch.manual_seed(42)
    transform = ScaleTransform([0.] * descriptor_count, [1.] * descriptor_count) if descriptor_count else None
    # Deliberately use a different FFN width to test descriptor-dimension inference.
    model = models.MPNN(nn.BondMessagePassing(d_h=16), nn.MeanAggregation(),
                        nn.RegressionFFN(input_dim=16 + descriptor_count, hidden_dim=32),
                        X_d_transform=transform)
    checkpoint = tmp_path / "untrained_fixture.pt"
    save_model(checkpoint, model, output_columns=["F2"])
    assert expected_descriptor_dim_from_checkpoint(checkpoint) == descriptor_count
    rows = [{"canonical_smiles": s, "valid": True, "passes_basic_filter": True, "duplicate": False}
            for s in ["CCO", "CCCO"]]
    results = score_candidates_with_chemprop(rows, checkpoint, prediction_column="F2", timeout_seconds=60)
    assert [r["canonical_smiles"] for r in results] == ["CCO", "CCCO"]
    assert all(math.isfinite(r["predicted_f2_docking_score"]) for r in results)
