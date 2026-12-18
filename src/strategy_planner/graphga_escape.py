"""Bounded molecular graph crossover for the F2 escape experiment."""

from dataclasses import dataclass
from random import Random

from rdkit import Chem
from rdkit.Chem import QED


@dataclass
class _Parent:
    molecule: Chem.Mol
    roots: tuple[str, ...]
    scaffold: str


def _cuttable(bond):
    return (
        bond.GetBondType() == Chem.BondType.SINGLE and not bond.GetIsAromatic()
        and all(atom.GetChiralTag() == Chem.ChiralType.CHI_UNSPECIFIED
                for atom in (bond.GetBeginAtom(), bond.GetEndAtom()))
    )


def _ring_fragment(molecule, rng):
    cuts = [
        ring for ring in molecule.GetRingInfo().BondRings()
        if sum(_cuttable(molecule.GetBondWithIdx(i)) for i in ring) >= 2
    ]
    if not cuts:
        return None
    bonds = [
        molecule.GetBondWithIdx(i) for i in rng.choice(cuts)
        if _cuttable(molecule.GetBondWithIdx(i))
    ]
    left, right = rng.sample(bonds, 2)
    graph = Chem.RWMol(molecule)
    ends = []
    for bond in (left, right):
        a, b = bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()
        graph.RemoveBond(a, b)
        ends.append({a, b})
    maps = []
    pieces = Chem.GetMolFrags(graph, asMols=True, sanitizeFrags=False, fragsMolAtomMapping=maps)
    if len(pieces) != 2:
        return None
    choices = []
    for piece, indices in zip(pieces, maps):
        first = ends[0].intersection(indices)
        second = ends[1].intersection(indices)
        if len(indices) >= 3 and len(first) == len(second) == 1 and first != second:
            choices.append((piece, indices.index(next(iter(first))), indices.index(next(iter(second)))))
    return rng.choice(choices) if choices else None


def _cross_ring(first, second, rng):
    left, right = _ring_fragment(first, rng), _ring_fragment(second, rng)
    if left is None or right is None:
        return None
    a, a1, a2 = left
    b, b1, b2 = right
    if rng.randrange(2):
        b1, b2 = b2, b1
    graph = Chem.RWMol(Chem.CombineMols(a, b))
    for first_end, second_end in ((a1, b1), (a2, b2)):
        graph.AddBond(first_end, a.GetNumAtoms() + second_end, Chem.BondType.SINGLE)
    return graph


def _mutate_ring(graph, rng):
    graph.UpdatePropertyCache(strict=False)
    sites = [
        atom for atom in graph.GetAtoms()
        if atom.GetAtomicNum() == 6 and atom.GetDegree() == 2 and atom.GetTotalNumHs() == 2
        and all(bond.GetBondType() == Chem.BondType.SINGLE for bond in atom.GetBonds())
    ]
    if sites:
        atom = rng.choice(sites)
        atom.SetAtomicNum(8)
        atom.SetNumExplicitHs(0)


def graphga_escape(parents, *, fingerprint, screen, exclude, seed, limit=24):
    """Evolve two small generations, using QED to pick intermediate parents."""
    rng = Random(seed)
    population = [
        _Parent(Chem.MolFromSmiles(smiles), (smiles,), fingerprint.scaffold(smiles, generic=True))
        for smiles in parents
    ]
    known = set(exclude) | set(parents)
    seen_scaffolds = {parent.scaffold for parent in population}
    children = []
    attempts = 0
    rejected = 0
    generation_size = (limit + 1) // 2
    for generation in (1, 2):
        retained = []
        target = min(limit - len(children), generation_size)
        if target <= 0 or len(population) < 2:
            break
        for _ in range(96):
            first, second = rng.sample(population, 2)
            if first.scaffold == second.scaffold:
                continue
            attempts += 1
            graph = _cross_ring(first.molecule, second.molecule, rng)
            if graph is None:
                continue
            try:
                if rng.random() < 0.4:
                    _mutate_ring(graph, rng)
                Chem.SanitizeMol(graph)
                Chem.AssignStereochemistry(graph, cleanIt=True, force=True)
                smiles = Chem.MolToSmiles(graph)
                if smiles in known:
                    continue
                known.add(smiles)
                filtered = screen(smiles)
                if not filtered["eligible"]:
                    rejected += 1
                    continue
                scaffold = fingerprint.scaffold(smiles, generic=True)
            except (ValueError, RuntimeError):
                rejected += 1
                continue
            if not scaffold or scaffold in seen_scaffolds:
                continue
            seen_scaffolds.add(scaffold)
            roots = tuple(dict.fromkeys(first.roots + second.roots))
            children.append({
                "smiles": smiles, "parent_a": roots[0], "parent_b": roots[1],
                "parent_smiles": list(roots), "generation": generation,
            })
            retained.append(_Parent(graph, roots, scaffold))
            if len(retained) >= target:
                break
        retained.sort(key=lambda parent: QED.qed(parent.molecule), reverse=True)
        population = population[:6] + retained[:4]
    return {
        "tool": "graphga_escape", "status": "ok" if children else "empty", "children": children,
        "arguments": {"n_parents": len(parents), "crossovers_attempted": attempts, "rejected": rejected},
    }
