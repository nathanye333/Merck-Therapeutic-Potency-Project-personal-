from dataclasses import replace
import csv
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock

from workflow_controller import Components, Measurement, RoundConfig, run_round
from workflow_controller.controller import (
    _register_local_parents,
    _screen,
    molecule_id,
)
from workflow_controller.docking import split_docking_config
from workflow_controller.generation import NRPGenerator
from workflow_controller.state import ExperimentStore, run_lock, write_json


def proposal(smiles, parent=None):
    return {"smiles": smiles, "parent_id": parent, "hypothesis": "test"}


class Generator:
    signature = {"backend": "test_generator"}

    def __init__(self, proposals):
        self.proposals, self.calls = proposals, 0

    def generate(self, context, workdir):
        self.calls += 1
        return {"proposals": self.proposals, "usage": {"api_calls": 0}}


class Chemistry:
    signature = {"backend": "test_chemistry"}

    def screen(self, smiles):
        if smiles == "invalid":
            raise ValueError("invalid_smiles")
        return {"canonical_smiles": smiles.upper(), "eligible": smiles != "filtered",
                "reasons": ["filtered"] if smiles == "filtered" else [], "properties": {}}


class Predictor:
    signature = {"backend": "test_predictor"}

    def __init__(self):
        self.calls = 0

    def predict(self, smiles):
        self.calls += 1
        return Measurement(float(len(smiles)), "predicted_potency", "pIC50", "maximize")


class Selector:
    signature = {"backend": "test_selector"}

    def select(self, rows, limit):
        return [{"candidate_id": r["candidate_id"], "reason": "test selection"} for r in rows[:limit]]


class Docker:
    signature = {"backend": "test_docker"}

    def __init__(self, fail=None, interrupt=None, save_before_interrupt=False, delay=0.0, max_workers=1):
        self.calls = []
        self._calls_lock = threading.Lock()
        self.fail, self.interrupt = fail, interrupt
        self.save_before_interrupt = save_before_interrupt
        self.delay = delay
        self.max_workers = max_workers
        self._inflight = 0
        self._peak_inflight = 0
        self._inflight_lock = threading.Lock()

    def dock(self, smiles, workdir):
        with self._inflight_lock:
            self._inflight += 1
            self._peak_inflight = max(self._peak_inflight, self._inflight)
        try:
            if self.delay:
                time.sleep(self.delay)
            with self._calls_lock:
                self.calls.append(smiles)
            if smiles == self.fail:
                raise RuntimeError("test failure")
            result = {"measurement": Measurement(-float(len(smiles)), "F2_docking_score", "kcal/mol").to_dict(),
                      "artifacts": {}}
            if smiles == self.interrupt:
                self.interrupt = None
                if self.save_before_interrupt:
                    write_json(workdir / "result.json", result)
                raise KeyboardInterrupt()
            write_json(workdir / "result.json", result)
            return result
        finally:
            with self._inflight_lock:
                self._inflight -= 1

    def recover(self, smiles, workdir):
        path = workdir / "result.json"
        return json.loads(path.read_text()) if path.exists() else None


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = RoundConfig("test", max_proposals=20, docking_budget=3)
        self.generator = Generator([proposal(s) for s in ["a", "bb", "ccc", "dddd", "a", "invalid", "filtered"]])
        self.predictor, self.docker = Predictor(), Docker()
        self.components = Components(self.generator, Chemistry(), self.predictor, Selector(), self.docker)

    def test_register_local_parents_makes_backtrack_parent_ids_known(self):
        """Niche/backtrack elites used as local parents must pass screening parent_id checks."""
        store = ExperimentStore(self.root / "ledger.sqlite")
        chemistry = Chemistry()
        parent_smi = "c1ccccc1"
        parent_id = molecule_id(parent_smi.upper())  # Chemistry.screen uppercases
        # Starter seeds only — parent not registered yet.
        seeds = [{
            "candidate_id": molecule_id("CCO".upper()),
            "canonical_smiles": "CCO",
            "eligible": True,
            "reasons": [],
            "properties": {},
        }]
        store.add_molecule(0, {**seeds[0], "role": "seed"})
        proposals = [proposal("CCN", parent=parent_id)]
        rejected = _screen(proposals, chemistry, store.molecule_ids())
        self.assertEqual(rejected[0]["status"], "invalid")
        self.assertEqual(rejected[0]["reasons"], ["invalid_hypothesis_or_unknown_parent"])

        n = _register_local_parents(
            store,
            chemistry,
            seeds=seeds,
            plan_payload={
                "workers": [
                    {"worker_id": "W01", "seed_id": parent_id, "smiles": parent_smi, "mode": "local"},
                ]
            },
        )
        self.assertGreaterEqual(n, 1)
        self.assertIn(parent_id, store.molecule_ids())
        accepted = _screen(proposals, chemistry, store.molecule_ids())
        self.assertEqual(accepted[0]["status"], "eligible")
        self.assertTrue(accepted[0]["eligible"])

    def test_screen_duplicate_only_if_docked(self):
        """Undocked ledger molecules may be re-proposed; docked ones are duplicates."""
        store = ExperimentStore(self.root / "dup.sqlite")
        chemistry = Chemistry()
        undocked = {
            "candidate_id": molecule_id("CCO".upper()),
            "canonical_smiles": "CCO",
            "eligible": True,
            "reasons": [],
            "properties": {},
        }
        docked = {
            "candidate_id": molecule_id("CCN".upper()),
            "canonical_smiles": "CCN",
            "eligible": True,
            "reasons": [],
            "properties": {},
        }
        store.add_molecule(1, undocked)
        store.add_molecule(1, docked)
        # Simulate a docking attempt only for CCN.
        store.db.execute(
            "INSERT INTO attempts VALUES (?,?,?,?,?)",
            (
                "dock:CCN",
                1,
                docked["candidate_id"],
                "completed",
                json.dumps(
                    {
                        "candidate_id": docked["candidate_id"],
                        "canonical_smiles": "CCN",
                        "round_id": 1,
                        "status": "completed",
                    }
                ),
            ),
        )
        store.db.commit()

        known = store.molecule_ids()
        docked_ids = store.docked_molecule_ids()
        self.assertIn(docked["candidate_id"], docked_ids)
        self.assertNotIn(undocked["candidate_id"], docked_ids)

        rows = _screen(
            [proposal("CCO"), proposal("CCN"), proposal("CCO")],
            chemistry,
            known,
            docked_ids=docked_ids,
        )
        self.assertEqual(rows[0]["status"], "eligible")  # undocked leftover OK
        self.assertEqual(rows[1]["status"], "duplicate")  # previously docked
        self.assertEqual(rows[2]["status"], "duplicate")  # within-batch repeat
        self.assertIn("duplicate_molecule", rows[1]["reasons"])

    @property
    def output(self):
        return self.root / "test/round_001"

    def run_round(self):
        return run_round(self.config, self.components, self.root)

    def test_full_round_keeps_rejections_and_enforces_budget(self):
        summary = self.run_round()
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["counts"]["proposed"], 7)
        self.assertEqual(summary["counts"]["duplicates"], 1)
        self.assertEqual(summary["counts"]["invalid"], 1)
        self.assertEqual(summary["counts"]["filtered"], 1)
        self.assertEqual(summary["budget"]["remaining"], 0)
        self.assertEqual(self.docker.calls, ["A", "BB", "CCC"])
        self.assertEqual(summary["best_predicted"]["measurement"]["score"], 4)
        self.assertEqual(summary["best_docked_this_round"]["measurement"]["score"], -3)
        rows = json.loads((self.output / "candidates.json").read_text())
        self.assertEqual(len(rows), 7)
        self.assertIsNone(rows[0]["parent_improvement"])

    def test_resume_rebuilds_exports_without_any_component_calls(self):
        original = self.run_round()
        exports = {path: path.read_bytes() for path in self.output.iterdir() if path.is_file()}
        for path in exports:
            path.unlink()
        repeat = self.run_round()
        self.assertEqual(original, repeat)
        self.assertEqual(self.generator.calls, 1)
        self.assertEqual(self.predictor.calls, 4)
        self.assertEqual(len(self.docker.calls), 3)
        self.assertEqual(exports, {path: path.read_bytes() for path in exports})

    def test_csv_exports_keep_scores_statuses_and_rejections(self):
        self.docker.fail = "BB"
        self.run_round()
        with (self.output / "candidates.csv").open() as handle:
            reader = csv.DictReader(handle)
            self.assertEqual(reader.fieldnames, [
                "proposal_id", "candidate_id", "original_smiles", "canonical_smiles", "parent_id", "hypothesis",
                "status", "reasons", "prediction_status", "prediction_error_type", "predicted_score",
                "prediction_endpoint", "prediction_units", "prediction_direction", "selected", "selection_reason",
                "docking_status", "docking_score", "docking_endpoint", "docking_units", "parent_improvement"])
            rows = list(reader)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]["predicted_score"], "1.0")
        self.assertEqual(rows[0]["prediction_direction"], "maximize")
        self.assertEqual(rows[0]["docking_score"], "-1.0")
        self.assertEqual(rows[0]["docking_units"], "kcal/mol")
        self.assertEqual(rows[1]["docking_status"], "failed")
        self.assertEqual(rows[1]["docking_score"], "")
        self.assertEqual(rows[3]["docking_status"], "not_selected")
        self.assertEqual(rows[5]["status"], "invalid")
        self.assertEqual(rows[5]["predicted_score"], "")
        self.assertEqual(json.loads(rows[5]["reasons"]), ["invalid_smiles"])
        with (self.output / "docking_results.csv").open() as handle:
            attempts = list(csv.DictReader(handle))
        self.assertEqual(len(attempts), 3)
        self.assertEqual(json.loads(attempts[0]["measurement"])["score"], -1.0)
        self.assertEqual(attempts[1]["measurement"], "")
        self.assertEqual(attempts[1]["error_type"], "RuntimeError")

    def test_docking_failure_does_not_become_a_score_or_stop_batch(self):
        self.docker.fail = "BB"
        summary = self.run_round()
        self.assertEqual(summary["status"], "completed_with_errors")
        self.assertEqual(summary["counts"]["docking_succeeded"], 2)
        self.assertEqual(summary["budget"]["used"], 3)
        rows = json.loads((self.output / "candidates.json").read_text())
        self.assertIsNone(rows[1]["docking"]["measurement"])
        self.assertEqual(len(self.docker.calls), 3)
        self.run_round()
        self.assertEqual(len(self.docker.calls), 3)

    def test_interrupted_attempt_stays_charged_and_is_not_repeated(self):
        self.docker.interrupt = "BB"
        with self.assertRaises(KeyboardInterrupt):
            self.run_round()
        summary = self.run_round()
        self.assertEqual(self.docker.calls, ["A", "BB", "CCC"])
        self.assertEqual(self.generator.calls, 1)
        self.assertEqual(summary["counts"]["docking_succeeded"], 2)
        self.assertEqual(summary["counts"]["docking_failed_or_interrupted"], 1)
        self.assertEqual(summary["budget"]["used"], 3)

    def test_crash_after_worker_saved_result_recovers_it(self):
        self.docker.interrupt = "BB"
        self.docker.save_before_interrupt = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_round()
        summary = self.run_round()
        self.assertEqual(self.docker.calls, ["A", "BB", "CCC"])
        self.assertEqual(summary["counts"]["docking_succeeded"], 3)
        self.assertEqual(summary["status"], "completed")

    def test_empty_shortlist_writes_usable_empty_exports(self):
        self.generator.proposals = [proposal("invalid")]
        summary = self.run_round()
        self.assertEqual(summary["status"], "no_candidates")
        self.assertEqual(self.docker.calls, [])
        self.assertIn("candidate_id", (self.output / "docking_results.csv").read_text())

    def test_zero_budget_does_not_call_generator(self):
        self.config = replace(self.config, docking_budget=0)
        summary = self.run_round()
        self.assertEqual(summary["status"], "budget_exhausted")
        self.assertEqual(self.generator.calls, 0)

    def test_failed_generation_reports_nrp_finish_reason_and_usage(self):
        for label, choices, reason in [
            ("truncated", [{"finish_reason": "length"}], "length"),
            ("bad_json", [{"finish_reason": "stop", "message": {"content": "not JSON"}}], "stop"),
            ("no_choices", [], None),
            ("null_choices", None, None),
            ("bad_choices", {"unexpected": "value"}, None),
            ("bad_choice", [None], None),
        ]:
            with self.subTest(label=label):
                self.config = replace(self.config, run_id=f"generation_{label}")
                client = Mock()
                client.chat.completions.create.return_value.model_dump.return_value = {
                    "id": "nrp-test", "model": "qwen3-small", "usage": {"total_tokens": 42}, "choices": choices}
                self.components = replace(self.components, generator=NRPGenerator(client=client))
                with self.assertRaises(RuntimeError):
                    self.run_round()
                summary = json.loads((self.root / self.config.run_id / "round_001/summary.json").read_text())
                self.assertEqual(summary["status"], "failed")
                self.assertEqual(summary["generation_usage"], {
                    "api_calls": 1, "response_id": "nrp-test", "response_model": "qwen3-small",
                    "tokens": {"total_tokens": 42}, "finish_reason": reason})
                self.assertEqual(summary["budget"]["used"], 0)
                self.assertEqual(self.docker.calls, [])
                client.chat.completions.create.assert_called_once()

    def test_generation_without_a_response_keeps_usage_unknown_on_resume(self):
        client = Mock()
        client.chat.completions.create.side_effect = RuntimeError("test transport failure")
        self.components = replace(self.components, generator=NRPGenerator(client=client))
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.run_round()
            summary = json.loads((self.output / "summary.json").read_text())
            self.assertEqual(summary["status"], "failed")
            self.assertEqual(summary["generation_usage"], {
                "api_calls": 1, "response_id": None, "response_model": None, "tokens": None, "finish_reason": None})
        client.chat.completions.create.assert_called_once()
        self.assertEqual(self.docker.calls, [])

    def test_changed_config_is_rejected_without_resetting_budget(self):
        self.run_round()
        self.config = replace(self.config, docking_budget=10)
        with self.assertRaisesRegex(ValueError, "configuration"):
            self.run_round()
        self.assertEqual(len(self.docker.calls), 3)

    def test_new_round_gets_fresh_docking_budget(self):
        self.config = replace(self.config, docking_budget_scope="round")
        self.run_round()
        self.generator.proposals = [proposal(s) for s in ["e", "ff", "ggg"]]
        config = replace(self.config, round_id=2)
        summary = run_round(config, self.components, self.root)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["budget"]["remaining"], 0)
        self.assertEqual(self.generator.calls, 2)
        self.assertEqual(len(self.docker.calls), 6)

    def test_bad_selector_cannot_dock_unknown_ids(self):
        self.components.selector.select = lambda rows, limit: [{"candidate_id": "made_up", "reason": "bad"}]
        with self.assertRaises(ValueError):
            self.run_round()
        self.assertEqual(self.docker.calls, [])
        self.assertEqual(json.loads((self.output / "summary.json").read_text())["status"], "failed")

    def test_selector_cannot_exceed_budget(self):
        self.config = replace(self.config, docking_budget=1)
        self.components.selector.select = lambda rows, limit: [
            {"candidate_id": r["candidate_id"], "reason": "bad"} for r in rows]
        with self.assertRaises(ValueError):
            self.run_round()
        self.assertEqual(self.docker.calls, [])

    def test_invalid_parent_and_malformed_proposals_are_saved(self):
        self.generator.proposals = [proposal("a", "missing"), "bad", {"smiles": "a"}]
        summary = self.run_round()
        self.assertEqual(summary["counts"]["invalid"], 3)
        self.assertEqual(len(json.loads((self.output / "candidates.json").read_text())), 3)

    def test_nonfinite_measurements_are_rejected(self):
        for score in [float("nan"), float("inf"), True]:
            with self.assertRaises(ValueError):
                Measurement(score, "endpoint", "units")

    def test_prediction_errors_are_exported_and_do_not_stop_other_candidates(self):
        original = self.predictor.predict
        def sometimes_fails(smiles):
            if smiles == "BB":
                raise ValueError("bad prediction")
            return original(smiles)
        self.predictor.predict = sometimes_fails
        summary = self.run_round()
        self.assertEqual(summary["status"], "completed_with_errors")
        self.assertEqual(summary["counts"]["prediction_failed"], 1)
        self.assertEqual(self.docker.calls, ["A", "CCC", "DDDD"])
        rows = json.loads((self.output / "candidates.json").read_text())
        self.assertEqual(rows[1]["prediction_error_type"], "ValueError")

    def test_run_lock_prevents_two_controllers(self):
        with run_lock(self.root / "test"):
            with self.assertRaisesRegex(RuntimeError, "already running"):
                self.run_round()

    def test_duplicate_from_previous_round_preserves_parent_lineage(self):
        self.config = replace(self.config, docking_budget=5, docking_batch_size=1)
        first = self.run_round()
        parent = first["best_docked_this_round"]["candidate_id"]
        self.generator.proposals = [proposal("a"), proposal("abcdef", parent)]
        summary = run_round(replace(self.config, round_id=2), self.components, self.root)
        self.assertEqual(summary["counts"]["duplicates"], 1)
        rows = json.loads((self.root / "test/round_002/candidates.json").read_text())
        self.assertEqual(rows[1]["parent_improvement"], 5.0)

    def test_parallel_docking_runs_concurrent_workers(self):
        self.docker.max_workers = 3
        self.docker.delay = 0.15
        summary = self.run_round()
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(set(self.docker.calls), {"A", "BB", "CCC"})
        self.assertGreaterEqual(self.docker._peak_inflight, 2)
        self.assertEqual(summary["counts"]["docking_succeeded"], 3)

    def test_split_docking_config_keeps_max_workers_off_docker_kwargs(self):
        kwargs, workers = split_docking_config({"pH": 7.4, "num_cpus": 1, "max_workers": 8})
        self.assertEqual(workers, 8)
        self.assertEqual(kwargs, {"pH": 7.4, "num_cpus": 1})
        self.assertEqual(split_docking_config({})[1], 1)
        with self.assertRaises(ValueError):
            split_docking_config({"max_workers": 0})
        with self.assertRaises(ValueError):
            split_docking_config({"max_workers": True})


class ChempropCeilingBatchTests(unittest.TestCase):
    def test_round_config_requires_ceiling_knobs_together(self):
        with self.assertRaisesRegex(ValueError, "set together"):
            RoundConfig(
                "ceil",
                docking_budget=16,
                docking_batch_size=10,
                chemprop_ceiling_threshold=-11.0,
            )

    def test_round_config_ceiling_batch_needs_budget_headroom(self):
        with self.assertRaisesRegex(ValueError, "cannot exceed docking_budget"):
            RoundConfig(
                "ceil",
                docking_budget=10,
                docking_batch_size=10,
                chemprop_ceiling_threshold=-11.0,
                chemprop_ceiling_batch_size=16,
            )

    def test_ceiling_batch_cap_raises_when_pred_at_or_below_threshold(self):
        from workflow_controller.controller import _chemprop_ceiling_batch_cap

        config = RoundConfig(
            "ceil",
            docking_budget=16,
            docking_batch_size=10,
            chemprop_ceiling_threshold=-11.0,
            chemprop_ceiling_batch_size=16,
        )
        scored = [
            {"prediction": {"score": -10.5}},
            {"prediction": {"score": -11.2}},
        ]
        cap, n = _chemprop_ceiling_batch_cap(scored, config, base_cap=10)
        self.assertEqual((cap, n), (16, 1))

    def test_ceiling_batch_cap_stays_base_when_no_ceiling_preds(self):
        from workflow_controller.controller import _chemprop_ceiling_batch_cap

        config = RoundConfig(
            "ceil",
            docking_budget=16,
            docking_batch_size=10,
            chemprop_ceiling_threshold=-11.0,
            chemprop_ceiling_batch_size=16,
        )
        scored = [{"prediction": {"score": -10.2}}, {"prediction": {"score": -9.8}}]
        cap, n = _chemprop_ceiling_batch_cap(scored, config, base_cap=10)
        self.assertEqual((cap, n), (10, 0))

    def test_ceiling_fields_omitted_from_to_dict_when_disabled(self):
        config = RoundConfig("ceil", docking_budget=10, docking_batch_size=10)
        payload = config.to_dict()
        self.assertNotIn("chemprop_ceiling_threshold", payload)
        self.assertNotIn("chemprop_ceiling_batch_size", payload)


if __name__ == "__main__":
    unittest.main()
