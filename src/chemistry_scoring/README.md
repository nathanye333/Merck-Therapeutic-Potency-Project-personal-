# Chemistry + Scoring

Shared RDKit preprocessing and ChemProp F2 surrogate-scoring module.

## Input

The only required chemistry field is:

```python
{"smiles": "..."}
```

Any additional metadata is preserved automatically. For example, the Molecular Designer currently outputs:

```python
{
    "smiles": "...",
    "parent_seed_id": "seed_01",
    "mode": "local",
    "note": "..."
}
```

## Usage

```python
from chemistry_scoring import run_chemistry_scoring_pipeline

results = run_chemistry_scoring_pipeline(candidates)
```

### Model path

ChemProp model resolution order:

1. `model_path=` argument to the pipeline / scorer
2. `CHEMPROP_MODEL_PATH` in the environment or `.env`
3. built-in fallback: `models/chemprop_f2_full_cluster.ckpt`

```bash
# .env
CHEMPROP_MODEL_PATH=models/chemprop_f2_full_cluster.ckpt
```

```python
results = run_chemistry_scoring_pipeline(
    candidates,
    model_path="models/chemprop_f2_full_cluster.ckpt",
)
```

The upstream F2 checkpoint is reported to expect **10 extra molecule descriptors**.
The feature list/order in `descriptors.py` was inferred from checkpoint statistics,
not confirmed from training code. The standalone scorer computes this inferred
list; do not interpret its scores until the training feature order is confirmed.
The integrated controller requires matching training metadata before inference;
see [team integration](../../docs/team-integration.md).
Prediction column defaults to `F2` or `pred_0`; an explicitly configured column
must exist. Inference has a 300-second timeout and checks output SMILES order.

## Output

Each candidate keeps its original metadata and adds:

- RDKit validation / canonical SMILES
- duplicate status
- basic RDKit properties
- `passes_basic_filter` and `filter_reasons`
- `predicted_f2_docking_score`

Invalid, duplicate, or filtered candidates are preserved but are not scored by ChemProp.

See `examples/chemistry_scoring_demo.py` for a working example.
