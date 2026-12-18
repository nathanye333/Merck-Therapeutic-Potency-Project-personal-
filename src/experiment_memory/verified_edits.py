"""Small exact graph-edit recognizer, not a general transformation/SAR engine."""
from __future__ import annotations


def describe_edit(parent, candidate):
    from rdkit import Chem, rdBase
    result = {'label': 'complex_or_ambiguous', 'parent_sites': [], 'candidate_sites': [],
              'parent_environment': None, 'candidate_environment': None}
    if not candidate or not parent:
        return {**result, 'label': 'unknown_candidate_unavailable' if not candidate else 'unknown_parent_unavailable'}
    if parent == candidate:
        return {**result, 'label': 'no_change'}
    p, c = Chem.MolFromSmiles(parent), Chem.MolFromSmiles(candidate)
    for mol in (p, c):
        if (mol is None or len(Chem.GetMolFrags(mol)) != 1 or mol.GetNumHeavyAtoms() > 100
                or any(a.GetIsotope() or a.GetFormalCharge() or a.GetNumRadicalElectrons()
                       or a.GetChiralTag() != Chem.ChiralType.CHI_UNSPECIFIED for a in mol.GetAtoms())
                or any(b.GetStereo() != Chem.BondStereo.STEREONONE for b in mol.GetBonds())):
            return result
    # Symmetry orbits distinguish equivalent sites from genuinely different sites.
    ranks = [list(Chem.CanonicalRankAtoms(m, breakTies=False)) for m in (p, c)]
    hits = {}
    halogens = {9:'F',17:'Cl',35:'Br',53:'I'}

    def canonical(mol):
        try:
            with rdBase.BlockLogs():
                Chem.SanitizeMol(mol)
            return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        except ValueError:
            return None

    def add(label, ps, cs):
        key = (label, tuple(sorted(ranks[0][i] for i in ps)), tuple(sorted(ranks[1][i] for i in cs)))
        # Keep one representative per symmetry orbit. Atom indices are illustrative,
        # never an assertion that symmetry-equivalent atoms are physically distinct.
        hits.setdefault(key, (label, ps, cs))

    def terminal_atoms(mol):
        for a in mol.GetAtoms():
            if a.GetDegree()!=1 or a.GetIsAromatic() or a.GetBonds()[0].GetBondType()!=Chem.BondType.SINGLE:
                continue
            label=halogens.get(a.GetAtomicNum())
            if a.GetAtomicNum()==6 and a.GetTotalNumHs()==3: label='methyl'
            if a.GetAtomicNum()==7 and a.GetTotalNumHs()==2: label='amino'
            if label: yield a,label

    def deletion(mol, idx):
        edit=Chem.RWMol(mol);edit.RemoveAtom(idx)
        return canonical(edit)

    for side,(mol,target) in enumerate(((p,candidate),(c,parent))):
        for atom,label in terminal_atoms(mol):
            i=atom.GetIdx(); attachment=atom.GetNeighbors()[0].GetIdx()
            if deletion(mol,i)==target:
                add(f'terminal_{label}_{"removal" if side==0 else "addition"}',
                    [attachment] if side==0 else [], [attachment] if side==1 else [])
            if side==0:
                replacements = halogens if atom.GetAtomicNum() in halogens else {6:'methyl',7:'amino'}
                for number,new_label in replacements.items():
                    if number==atom.GetAtomicNum():continue
                    edit=Chem.RWMol(mol); a=edit.GetAtomWithIdx(i)
                    a.SetAtomicNum(number);a.SetNumExplicitHs(0);a.SetNoImplicit(False)
                    if canonical(edit)==candidate:
                        add(f'terminal_{label}_to_{new_label}',[attachment],[])
        # Exact one-CH2 contraction. No rings, stereochemistry, charged atoms or MCS.
        for atom in mol.GetAtoms():
            if (atom.GetAtomicNum()!=6 or atom.GetDegree()!=2 or atom.IsInRing()
                    or atom.GetTotalNumHs()!=2 or atom.GetIsAromatic()
                    or any(b.GetBondType()!=Chem.BondType.SINGLE for b in atom.GetBonds())):
                continue
            i=atom.GetIdx(); n=[a.GetIdx() for a in atom.GetNeighbors()]
            if mol.GetBondBetweenAtoms(*n):continue
            edit=Chem.RWMol(mol);edit.AddBond(*n,Chem.BondType.SINGLE);edit.RemoveAtom(i)
            if canonical(edit)==target:
                add('linker_CH2_removal' if side==0 else 'linker_CH2_addition',
                    [i] if side==0 else [], [i] if side==1 else [])
    # Terminal-group relocation: removal on each side yields an identical full graph.
    for pa,pl in terminal_atoms(p):
        core=deletion(p,pa.GetIdx())
        if core is None:continue
        for ca,cl in terminal_atoms(c):
            if pl==cl and core==deletion(c,ca.GetIdx()):
                add(f'terminal_{pl}_relocation',[pa.GetNeighbors()[0].GetIdx()], [ca.GetNeighbors()[0].GetIdx()])
    if len(hits)!=1:
        labels = {value[0] for value in hits.values()}
        if len(labels) == 1 and next(iter(labels)) in {'linker_CH2_removal', 'linker_CH2_addition'}:
            return {**result, 'label': next(iter(labels)) + '_site_ambiguous'}
        return result
    label,ps,cs=next(iter(hits.values()))

    def env(mol, sites):
        if not sites:return None
        atoms=set(sites)
        for _ in range(2):
            atoms.update(n.GetIdx() for i in list(atoms) for n in mol.GetAtomWithIdx(i).GetNeighbors())
        text=Chem.MolFragmentToSmiles(mol,atomsToUse=sorted(atoms),canonical=True,isomericSmiles=False)
        return text if len(text)<=160 else None
    return {'label':label,'parent_sites':ps,'candidate_sites':cs,
            'parent_environment':env(p,ps),'candidate_environment':env(c,cs)}
