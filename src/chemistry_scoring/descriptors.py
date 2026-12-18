"""Extra molecule descriptors required by the ChemProp F2 checkpoint.

The ``chemprop_f2_full_cluster.ckpt`` predictor has ``input_dim=310``
(300 graph embedding + 10 descriptors). The exact training feature list
was not checked into this repo; the set below is inferred from the
checkpoint's ``X_d_transform`` mean/scale statistics:

  BertzCT ~984, LogP ~3.5, heavy atoms ~28, HBA ~2.6, HBD ~0.9,
  TPSA ~58, rotatable bonds ~5.6, SPS ~10, QED ~0.9, aromatic rings ~1.5

If you have the true training feature order, replace
``DEFAULT_DESCRIPTOR_NAMES`` / ``compute_chemprop_descriptors``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import numpy as np
from rdkit import Chem
from rdkit.Chem import Crippen, Descriptors, Lipinski, QED, rdMolDescriptors


DEFAULT_DESCRIPTOR_NAMES: tuple[str, ...] = (
    "BertzCT",
    "MolLogP",
    "HeavyAtomCount",
    "NumHAcceptors",
    "NumHDonors",
    "TPSA",
    "NumRotatableBonds",
    "SPS",
    "QED",
    "NumAromaticRings",
)


def compute_chemprop_descriptors(smiles: str) -> np.ndarray:
    """Return the 10-d descriptor vector for one SMILES."""
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        raise ValueError(f"Invalid SMILES for descriptors: {smiles!r}")

    return np.asarray(
        [
            float(Descriptors.BertzCT(mol)),
            float(Crippen.MolLogP(mol)),
            float(mol.GetNumHeavyAtoms()),
            float(Lipinski.NumHAcceptors(mol)),
            float(Lipinski.NumHDonors(mol)),
            float(rdMolDescriptors.CalcTPSA(mol)),
            float(Lipinski.NumRotatableBonds(mol)),
            float(Descriptors.SPS(mol)),
            float(QED.qed(mol)),
            float(rdMolDescriptors.CalcNumAromaticRings(mol)),
        ],
        dtype=np.float64,
    )


def compute_chemprop_descriptor_matrix(
    smiles_list: Sequence[str],
) -> np.ndarray:
    """Stack descriptor rows for a SMILES batch (n, 10)."""
    if not smiles_list:
        return np.zeros((0, len(DEFAULT_DESCRIPTOR_NAMES)), dtype=np.float64)
    return np.vstack(
        [compute_chemprop_descriptors(smiles) for smiles in smiles_list]
    )


def expected_descriptor_dim_from_checkpoint(
    model_path: str | Path,
) -> int | None:
    """
    Read X_d size from a Lightning .ckpt.

    Returns None if the checkpoint cannot be inspected.
    """
    try:
        import torch
    except ImportError:
        return None

    try:
        ckpt = torch.load(
            model_path,
            map_location="cpu",
            weights_only=False,
        )
    except Exception:
        return None

    if not isinstance(ckpt, dict):
        return None

    state = ckpt.get("state_dict") or {}
    mean = state.get("X_d_transform.mean")
    if mean is not None:
        return int(mean.shape[-1])

    hp = ckpt.get("hyper_parameters") or {}
    predictor = hp.get("predictor") or {}
    message_passing = hp.get("message_passing") or {}
    input_dim = predictor.get("input_dim")
    embedding_dim = message_passing.get("d_h")
    # FFN hidden width is independent of the graph embedding width. Subtracting
    # it can silently misidentify a descriptor-free checkpoint.
    if input_dim is None or embedding_dim is None:
        return None
    dimension = int(input_dim) - int(embedding_dim)
    return dimension if dimension >= 0 else None
