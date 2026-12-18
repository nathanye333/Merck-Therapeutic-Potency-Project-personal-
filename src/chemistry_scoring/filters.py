"""Configurable basic chemistry sanity filters."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


DEFAULT_ALLOWED_ATOMIC_NUMS = frozenset(
    {
        1,   # H
        5,   # B
        6,   # C
        7,   # N
        8,   # O
        9,   # F
        15,  # P
        16,  # S
        17,  # Cl
        35,  # Br
        53,  # I
    }
)


@dataclass(frozen=True)
class BasicFilterConfig:
    """
    Configurable broad chemistry sanity filters.

    Defaults follow the current prototype Designer constraints where possible.

    HBD/HBA/charge/heavy-atom limits are recorded but not filtered by default.
    They can be enabled later without changing the filtering code.
    """

    mw_range: tuple[float, float] | None = (250.0, 550.0)

    heavy_atom_range: tuple[int, int] | None = None

    require_single_component: bool = True

    allowed_atomic_nums: frozenset[int] | None = (
        DEFAULT_ALLOWED_ATOMIC_NUMS
    )

    avoid_elements: frozenset[str] = frozenset()

    max_hbd: int | None = None
    max_hba: int | None = None
    max_rotatable_bonds: int | None = None
    max_abs_formal_charge: int | None = None
    exclude_radicals: bool = False
    require_assigned_stereochemistry: bool = False


def apply_basic_filters(
    candidates: list[dict[str, Any]],
    config: BasicFilterConfig | None = None,
) -> list[dict[str, Any]]:
    """
    Apply broad chemistry sanity filters.

    Candidates are never silently deleted.

    Instead each record receives:
        passes_basic_filter
        filter_reasons
    """
    config = config or BasicFilterConfig()

    results: list[dict[str, Any]] = []

    for candidate in candidates:
        record = candidate.copy()
        reasons: list[str] = []

        if not record.get("valid", False):
            reasons.append("invalid_smiles")

        else:
            if config.exclude_radicals and record.get("radical_electrons", 0):
                reasons.append("radical")
            if config.require_assigned_stereochemistry and record.get("unassigned_stereocenters", 0):
                reasons.append("unspecified_tetrahedral_stereochemistry")

            if (
                config.require_single_component
                and record.get("fragment_count") != 1
            ):
                reasons.append("multiple_fragments")

            if config.allowed_atomic_nums is not None:
                observed = set(record.get("atomic_numbers", []))

                disallowed = (
                    observed - set(config.allowed_atomic_nums)
                )

                if disallowed:
                    reasons.append(
                        "disallowed_atomic_numbers:"
                        + ",".join(
                            str(x)
                            for x in sorted(disallowed)
                        )
                    )

            if config.avoid_elements:
                observed_elements = set(
                    record.get("elements", [])
                )

                avoided = (
                    observed_elements
                    & set(config.avoid_elements)
                )

                if avoided:
                    reasons.append(
                        "avoided_elements:"
                        + ",".join(sorted(avoided))
                    )

            if config.mw_range is not None:
                mw = record.get("molecular_weight")
                lo, hi = config.mw_range

                if mw is not None and not (lo <= mw <= hi):
                    reasons.append(
                        f"molecular_weight_out_of_range:"
                        f"{mw:.2f}_not_in_[{lo},{hi}]"
                    )

            if config.heavy_atom_range is not None:
                heavy_atoms = record.get(
                    "heavy_atom_count"
                )
                lo, hi = config.heavy_atom_range

                if (
                    heavy_atoms is not None
                    and not (lo <= heavy_atoms <= hi)
                ):
                    reasons.append(
                        "heavy_atom_count_out_of_range:"
                        f"{heavy_atoms}_not_in_[{lo},{hi}]"
                    )

            if config.max_hbd is not None:
                hbd = record.get("hbd")

                if (
                    hbd is not None
                    and hbd > config.max_hbd
                ):
                    reasons.append(
                        f"hbd_above_max:{hbd}>{config.max_hbd}"
                    )

            if config.max_hba is not None:
                hba = record.get("hba")

                if (
                    hba is not None
                    and hba > config.max_hba
                ):
                    reasons.append(
                        f"hba_above_max:{hba}>{config.max_hba}"
                    )

            if config.max_rotatable_bonds is not None:
                rotatable = record.get(
                    "rotatable_bonds"
                )

                if (
                    rotatable is not None
                    and rotatable
                    > config.max_rotatable_bonds
                ):
                    reasons.append(
                        "rotatable_bonds_above_max:"
                        f"{rotatable}>"
                        f"{config.max_rotatable_bonds}"
                    )

            if config.max_abs_formal_charge is not None:
                charge = record.get("formal_charge")

                if (
                    charge is not None
                    and abs(charge)
                    > config.max_abs_formal_charge
                ):
                    reasons.append(
                        "formal_charge_above_max:"
                        f"{charge}"
                    )

        record["passes_basic_filter"] = (
            len(reasons) == 0
        )
        record["filter_reasons"] = reasons

        results.append(record)

    return results
