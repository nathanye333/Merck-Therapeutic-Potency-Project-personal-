-- Read-only views for browsing a controller run in TablePlus.
-- Apply to that run's state.sqlite. Original tables and JSON remain authoritative.
-- No JSON files, molecular records, scores, or checkpoints are modified.
-- First run: python -m workflow_controller.molecule_metrics --database <state.sqlite>
-- This creates/populates the supplementary molecule_metrics table used below.

BEGIN IMMEDIATE;
DROP VIEW IF EXISTS molecule_results;
DROP VIEW IF EXISTS molecule_details;
CREATE VIEW molecule_details AS
SELECT
    m.id AS molecule_id,
    COALESCE(json_extract(m.payload, '$.role'), 'candidate') AS role,
    m.first_round,
    json_extract(m.payload, '$.proposal_id') AS proposal_id,
    json_extract(m.payload, '$.canonical_smiles') AS smiles,
    json_extract(m.payload, '$.proposal.parent_id') AS parent_id,
    json_extract(m.payload, '$.eligible') AS eligible,
    json_extract(m.payload, '$.status') AS screening_status,
    json_extract(m.payload, '$.reasons') AS screening_reasons,
    COALESCE(p.status, 'not_requested') AS prediction_status,
    CASE WHEN p.status = 'completed' THEN json_extract(p.payload, '$.score') END AS predicted_score,
    CASE WHEN p.status = 'completed' THEN json_extract(p.payload, '$.endpoint') END AS prediction_endpoint,
    CASE WHEN p.status = 'completed' THEN json_extract(p.payload, '$.units') END AS prediction_units,
    COALESCE(a.status, 'not_attempted') AS docking_status,
    CASE WHEN a.status = 'completed' THEN json_extract(a.payload, '$.measurement.score') END AS docking_score,
    json_extract(a.payload, '$.measurement.endpoint') AS docking_endpoint,
    json_extract(a.payload, '$.measurement.units') AS docking_units,
    json_extract(ref.payload, '$.candidate_id') AS seed_baseline_id,
    CASE WHEN b.status = 'completed' THEN json_extract(b.payload, '$.measurement.score') END AS seed_baseline_score,
    CASE
        WHEN m.id <> json_extract(ref.payload, '$.candidate_id')
         AND a.status = 'completed' AND b.status = 'completed'
         AND json_extract(a.payload, '$.measurement.endpoint') = json_extract(b.payload, '$.measurement.endpoint')
         AND json_extract(a.payload, '$.measurement.units') = json_extract(b.payload, '$.measurement.units')
         AND json_extract(a.payload, '$.measurement.direction') = json_extract(b.payload, '$.measurement.direction')
        THEN ROUND(
            (json_extract(b.payload, '$.measurement.score') - json_extract(a.payload, '$.measurement.score'))
            * CASE json_extract(a.payload, '$.measurement.direction') WHEN 'minimize' THEN 1 ELSE -1 END, 6)
    END AS improvement_vs_seed,
    d.qed,
    d.sa_score,
    COALESCE(d.status, 'not_calculated') AS metrics_status,
    d.errors AS metrics_errors,
    pp.predicted_pic50,
    CASE WHEN pp.prediction_status='completed' AND ps.prediction_status='completed'
              AND pp.molecule_id<>ps.molecule_id THEN pp.predicted_pic50-ps.predicted_pic50 END AS pic50_vs_seed,
    pp.ensemble_sd AS pic50_ensemble_sd,
    pp.nearest_training_similarity,
    COALESCE(pp.applicability_status, 'not_calculated') AS pic50_applicability,
    COALESCE(pp.prediction_status, 'not_requested') AS pic50_status,
    pp.model_id AS potency_model_id,
    ev.evaluation_status,
    ev.potency_use,
    ev.pareto_status,
    ev.dominated_by,
    ev.review_reason,
    ROUND(json_extract(m.payload, '$.properties.molecular_weight'), 3) AS molecular_weight,
    json_extract(m.payload, '$.properties.heavy_atom_count') AS heavy_atoms,
    json_extract(m.payload, '$.properties.rotatable_bonds') AS rotatable_bonds,
    json_extract(m.payload, '$.properties.hba') AS h_bond_acceptors,
    json_extract(m.payload, '$.properties.hbd') AS h_bond_donors,
    json_extract(m.payload, '$.properties.formal_charge') AS formal_charge,
    json_extract(m.payload, '$.properties.fragment_count') AS fragment_count,
    json_extract(m.payload, '$.properties.radical_electrons') AS radical_electrons,
    json_extract(m.payload, '$.properties.unassigned_stereocenters') AS unassigned_stereocenters,
    json_extract(m.payload, '$.properties.elements') AS elements,
    json_extract(m.payload, '$.proposal.hypothesis') AS designer_hypothesis,
    json_extract(a.payload, '$.artifacts.poses') AS poses_file,
    json_extract(a.payload, '$.artifacts.log') AS docking_log
FROM molecules AS m
LEFT JOIN molecule_metrics AS d
    ON d.molecule_id = m.id
   AND d.canonical_smiles = json_extract(m.payload, '$.canonical_smiles')
LEFT JOIN potency_active_model AS pm ON pm.id=1
LEFT JOIN molecule_potency_predictions AS pp ON pp.molecule_id=m.id AND pp.model_id=pm.model_id
    AND pp.canonical_smiles=json_extract(m.payload,'$.canonical_smiles')
LEFT JOIN attempts AS a ON a.cache_key = (
    SELECT cache_key FROM attempts
    WHERE candidate_id = m.id
    ORDER BY round_id DESC, cache_key LIMIT 1
)
LEFT JOIN stages AS p
    ON p.name = 'prediction:' || m.id
   AND p.round_id = COALESCE(a.round_id, m.first_round)
LEFT JOIN evaluation_active AS ea ON ea.round_id=COALESCE(a.round_id,m.first_round)
LEFT JOIN molecule_evaluations AS ev ON ev.evaluation_id=ea.evaluation_id AND ev.molecule_id=m.id
    AND ev.evaluation_status<>'excluded'
    AND json_extract(ev.payload,'$.smiles')=json_extract(m.payload,'$.canonical_smiles')
LEFT JOIN stages AS ref
    ON ref.name = 'seed_baseline' AND ref.status = 'completed'
   AND ref.round_id = COALESCE(a.round_id, m.first_round)
LEFT JOIN molecules AS sm ON sm.id=json_extract(ref.payload,'$.candidate_id')
LEFT JOIN molecule_potency_predictions AS ps ON ps.molecule_id=sm.id AND ps.model_id=pp.model_id
    AND ps.canonical_smiles=json_extract(sm.payload,'$.canonical_smiles')
LEFT JOIN attempts AS b ON b.cache_key = (
    SELECT cache_key FROM attempts
    WHERE candidate_id = json_extract(ref.payload, '$.candidate_id')
      AND round_id <= ref.round_id
    ORDER BY round_id DESC, cache_key LIMIT 1
);

CREATE VIEW molecule_results AS
SELECT
    CASE WHEN role = 'seed' THEN 'Starting seed'
         ELSE 'Candidate ' || CAST(SUBSTR(proposal_id, 10) AS INTEGER) END AS molecule,
    first_round AS round,
    predicted_score,
    docking_score,
    improvement_vs_seed,
    ROUND(predicted_pic50, 3) AS predicted_pic50,
    ROUND(pic50_vs_seed, 3) AS pic50_vs_seed,
    ROUND(pic50_ensemble_sd, 3) AS pic50_ensemble_sd,
    ROUND(nearest_training_similarity, 3) AS nearest_training_similarity,
    pic50_applicability,
    pic50_status,
    ROUND(qed, 3) AS qed,
    ROUND(sa_score, 3) AS sa_score,
    docking_status,
    metrics_status,
    molecular_weight,
    evaluation_status,
    potency_use,
    pareto_status,
    dominated_by,
    review_reason,
    smiles,
    molecule_id
FROM molecule_details
ORDER BY CASE WHEN role = 'seed' THEN 0 ELSE 1 END, first_round, proposal_id, molecule_id;
COMMIT;
