"""RDKit preprocessing and basic molecular descriptors."""

from __future__ import annotations

from typing import Any

from rdkit import Chem
from rdkit.Chem import Descriptors, Lipinski


def canonicalize_smiles(smiles: str | None) -> str | None:
    """Return canonical isomeric SMILES, or None if RDKit rejects the input."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None

    try:
        mol = Chem.MolFromSmiles(smiles.strip())
        if mol is None:
            return None

        # Explicit defensive sanitization even though MolFromSmiles
        # normally sanitizes by default.
        Chem.SanitizeMol(mol)

        return Chem.MolToSmiles(
            mol,
            canonical=True,
            isomericSmiles=True,
        )

    except Exception:
        return None


def analyze_smiles(smiles: str | None) -> dict[str, Any]:
    """
    Validate one SMILES and calculate inexpensive RDKit properties.

    This function does not decide whether a molecule passes project filters.
    """
    result: dict[str, Any] = {
        "raw_smiles": smiles,
        "canonical_smiles": None,
        "valid": False,
        "error": None,
        "molecular_weight": None,
        "heavy_atom_count": None,
        "hbd": None,
        "hba": None,
        "rotatable_bonds": None,
        "formal_charge": None,
        "fragment_count": None,
        "elements": [],
        "atomic_numbers": [],
    }

    if not isinstance(smiles, str) or not smiles.strip():
        result["error"] = "Missing or empty SMILES"
        return result

    try:
        mol = Chem.MolFromSmiles(smiles.strip())

        if mol is None:
            result["error"] = "Invalid SMILES"
            return result

        Chem.SanitizeMol(mol)

        result["canonical_smiles"] = Chem.MolToSmiles(
            mol,
            canonical=True,
            isomericSmiles=True,
        )

        result["valid"] = True
        result["molecular_weight"] = float(Descriptors.MolWt(mol))
        result["heavy_atom_count"] = int(mol.GetNumHeavyAtoms())
        result["hbd"] = int(Lipinski.NumHDonors(mol))
        result["hba"] = int(Lipinski.NumHAcceptors(mol))
        result["rotatable_bonds"] = int(Lipinski.NumRotatableBonds(mol))
        result["formal_charge"] = int(Chem.GetFormalCharge(mol))
        result["radical_electrons"] = int(Descriptors.NumRadicalElectrons(mol))
        result["unassigned_stereocenters"] = sum(
            label == "?" for _, label in Chem.FindMolChiralCenters(mol, includeUnassigned=True)
        )
        result["fragment_count"] = len(Chem.GetMolFrags(mol))

        result["elements"] = sorted(
            {atom.GetSymbol() for atom in mol.GetAtoms()}
        )

        result["atomic_numbers"] = sorted(
            {atom.GetAtomicNum() for atom in mol.GetAtoms()}
        )

        return result

    except Exception as exc:
        result["error"] = f"RDKit error: {exc}"
        return result


def preprocess_candidates(
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Preprocess a candidate batch while preserving all input metadata.

    The only chemistry field expected is `smiles`.

    Fields such as:
        parent_seed_id
        mode
        note
        candidate_id
        round_id

    are preserved automatically if present.
    """
    processed: list[dict[str, Any]] = []
    seen_smiles: set[str] = set()

    for candidate in candidates:
        if isinstance(candidate, dict):
            record = candidate.copy()
        else:
            record = {
                "raw_input": candidate,
                "smiles": None,
            }

        analysis = analyze_smiles(record.get("smiles"))
        record.update(analysis)

        canonical = record["canonical_smiles"]

        duplicate = False

        if record["valid"] and canonical is not None:
            if canonical in seen_smiles:
                duplicate = True
            else:
                seen_smiles.add(canonical)

        record["duplicate"] = duplicate

        processed.append(record)

    return processed
