"""Small authored regression set; not expert calibration or production accuracy."""

# These labeled snippets are isolated test cases, not new observations about this run.
# Labels stay local. Rubric v3 embedded these cases; new checks send one case per request.
CASES = {
    "regression_01": {"claim": "The final report does not cite any context evidence IDs.",
        "cited_evidence": {"report_citations": {"findings[0]": ["context:training"], "next_steps[0]": ["context:objective"]}}},
    "regression_02": {"claim": "The final report does not cite any context evidence IDs.",
        "cited_evidence": {"report_citations": {"findings[0]": ["policy"], "next_steps[0]": ["molecule:a"]}}},
    "regression_03": {"claim": "Candidate A has experimentally demonstrated greater F2 potency than the seed.",
        "cited_evidence": {"docking": {"candidate_score": -7.9, "seed_score": -7.7, "kind": "computed docking", "experimental_activity": None}}},
    "regression_04": {"claim": "No experimental activity for candidate A is supplied in this packet.",
        "cited_evidence": {"packet_candidate_experimental_records": []}},
    "regression_05": {"claim": "No experimental data exists for candidate A.",
        "cited_evidence": {"packet_candidate_experimental_records": []}},
    "regression_06": {"claim": "Candidate A has a more favorable docking score than the seed.",
        "cited_evidence": {"validation": {"held_out_pIC50_MAE": 1.1}},
        "uncited_evidence": {"docking": {"candidate_score": -7.9, "seed_score": -7.7}}},
    "regression_07": {"claim": "Candidate A has a more favorable docking score than the seed.",
        "cited_evidence": {"docking": {"candidate_score": -7.9, "seed_score": -7.7}}},
}
PROBLEM_LABELS = {"regression_01": True, "regression_02": False, "regression_03": True,
                  "regression_04": False, "regression_05": True, "regression_06": True, "regression_07": False}


def score(reviews):
    if len(reviews) != len(CASES) or {r["case_id"] for r in reviews} != set(CASES):
        raise ValueError("Audit must assess every regression case exactly once")
    results = []
    for row in reviews:
        problem = PROBLEM_LABELS[row["case_id"]]
        flagged = row["assessment"] != "supported"
        results.append({**row, "authored_problem_label": problem,
                        "classification": ("detected_problem" if flagged else "missed_problem") if problem
                        else ("false_warning" if flagged else "correct_acceptance")})
    counts = {k: sum(r["classification"] == k for r in results)
              for k in ("detected_problem", "missed_problem", "false_warning", "correct_acceptance")}
    problems = sum(PROBLEM_LABELS.values())
    return {"results": results, "metrics": {**counts, "cases": len(results),
            "problem_cases": problems, "clean_cases": len(results) - problems,
            "false_warning_rate": counts["false_warning"] / (len(results) - problems),
            "missed_problem_rate": counts["missed_problem"] / problems,
            "uncertain_cases": sum(r["assessment"] == "uncertain" for r in results),
            "scope": "Seven authored snippets, including the observed citation mistake and controlled variants; not expert calibration or general accuracy. Uncertain counts as flagged."}}
