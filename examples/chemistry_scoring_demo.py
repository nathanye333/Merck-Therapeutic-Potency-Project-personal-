from chemistry_scoring import run_chemistry_scoring_pipeline


# This mimics the output format from the Molecular Designer.
# Nathan's Candidate.model_dump() would produce this shape.
candidates = [
    {
        "smiles": "CCOc1ccc(cc1)C(=O)NCCc2ccccc2",
        "parent_seed_id": "seed_01",
        "mode": "local",
        "note": "small linker modification",
    },
    {
        "smiles": "CCN(CC)C(=O)c1ccc(F)cc1",
        "parent_seed_id": "seed_01",
        "mode": "local",
        "note": "amide analog",
    },
]


results = run_chemistry_scoring_pipeline(candidates)

for result in results:
    print()
    print(result)
