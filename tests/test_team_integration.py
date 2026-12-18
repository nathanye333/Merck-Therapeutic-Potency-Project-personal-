"""Exercise the real teammate APIs with controlled NRP/CLI boundaries, never live calls."""
import json
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from chemistry_scoring.descriptors import DEFAULT_DESCRIPTOR_NAMES
from molecular_designer.chemistry import validate_candidate_batch
from molecular_designer.schemas import DesignerRequest
from workflow_controller.adapters import DiverseSelector
from workflow_controller.contracts import Components, RoundConfig
from workflow_controller.controller import molecule_id, run_round
from workflow_controller.demo import DemoDocker
from workflow_controller.state import ExperimentStore, file_hash
from workflow_controller.team_generation import TeamGenerator
from workflow_controller.team_scoring import ChempropPredictor, TeamChemistry


def completion(smiles, *, finish="stop"):
    payload = {
        "id": "test-response", "model": "test-nrp-model",
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        "choices": [{"finish_reason": finish, "message": {"content": json.dumps({
            "candidates": [{"smiles": s, "note": "test edit"} for s in smiles],
        })}}],
    }
    return SimpleNamespace(model_dump=lambda **kwargs: payload)


@pytest.fixture
def chemistry():
    return TeamChemistry({"min_mw": 40})


def context(chemistry, count=2):
    seed = chemistry.screen("c1ccccc1")
    seed["candidate_id"] = molecule_id(seed["canonical_smiles"])
    return {"target": "F2", "max_proposals": count, "seeds": [seed], "previous_results": []}


def test_team_repair_cache_and_parent_mapping(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.side_effect = [
        completion(["CCO", "invalid"]), completion(["OCC", "CCCO"]),
    ]
    generator = TeamGenerator(chemistry, client=client, max_attempts=2, search_mode="local")
    work = tmp_path / "round_001/generation"
    ctx = context(chemistry)
    first = generator.generate(ctx, work)
    assert first == generator.generate(ctx, work)
    assert client.chat.completions.create.call_count == 2
    assert first["usage"]["tokens"]["total_tokens"] == 60
    assert all(p["parent_id"] == ctx["seeds"][0]["candidate_id"] for p in first["proposals"])
    validation = json.loads((work / "seed_001/attempt_01/validation.json").read_text())
    assert validation["rejected"] and validation["reasons"]
    repair = json.loads((work / "seed_001/attempt_02/validation.json").read_text())
    assert [row["smiles"] for row in repair["accepted"]] == ["CCO", "CCCO"]
    assert repair["rejected"][0]["reason"] == "duplicate of a retained candidate"
    assert not repair["reasons"]
    assert "exactly 1 new" in client.chat.completions.create.call_args.kwargs["messages"][-1]["content"]
    assert client.chat.completions.create.call_args.kwargs["max_tokens"] == 6000
    with pytest.raises(RuntimeError, match="differs"):
        generator.generate(context(chemistry, 1), work)
    assert client.chat.completions.create.call_count == 2


def test_team_default_has_one_attempt_and_retains_failed_cost(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.return_value = completion(["invalid"])
    generator = TeamGenerator(chemistry, client=client)
    for _ in range(2):
        result = generator.generate(context(chemistry), tmp_path)
        assert result["proposals"] == []
        assert result["designer_responses"][0]["meta"]["accepted"] == 0
        assert any("worker failed" in w for w in result["designer_responses"][0]["meta"]["warnings"])
    # Failed attempt is cached; resume must not re-bill NRP.
    assert client.chat.completions.create.call_count == 1
    assert json.loads((tmp_path / "usage.json").read_text())["tokens"]["total_tokens"] == 30


class _FakeInternalServerError(Exception):
    status_code = 500


def test_transport_error_consumes_one_reserved_attempt(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.side_effect = [
        _FakeInternalServerError(),
        completion(["CCO", "CCCO"]),
    ]
    generator = TeamGenerator(chemistry, client=client, max_attempts=1, search_mode="local")
    work = tmp_path / "round_001/generation"
    result = generator.generate(context(chemistry), work)
    assert result["proposals"] == []
    assert any("worker failed" in w for w in result["designer_responses"][0]["meta"]["warnings"])
    assert client.chat.completions.create.call_count == 1
    assert (work / "seed_001/attempt_01/error.json").exists()


def test_transport_error_is_not_resent_on_resume(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.side_effect = _FakeInternalServerError()
    generator = TeamGenerator(chemistry, client=client, max_attempts=1, search_mode="local")
    work = tmp_path / "round_001/generation"
    result = generator.generate(context(chemistry), work)
    assert result["proposals"] == []
    assert client.chat.completions.create.call_count == 1
    assert (work / "seed_001/attempt_01/error.json").exists()
    client.chat.completions.create.reset_mock()
    client.chat.completions.create.side_effect = None
    client.chat.completions.create.return_value = completion(["CCO", "CCCO"])
    # Soft worker path: resume keeps empty worker; reserved attempt is never resent.
    result2 = generator.generate(context(chemistry), work)
    assert result2["proposals"] == []
    assert any("no automatic retry" in w for w in result2["designer_responses"][0]["meta"]["warnings"])
    assert client.chat.completions.create.call_count == 0


def test_unknown_nrp_runtime_error_is_soft_and_never_resent(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.side_effect = RuntimeError("PRIVATE_TEST_VALUE")
    generator = TeamGenerator(chemistry, client=client, max_attempts=2)
    result = generator.generate(context(chemistry), tmp_path)
    assert result["proposals"] == []
    assert any("worker failed" in w for w in result["designer_responses"][0]["meta"]["warnings"])
    result2 = generator.generate(context(chemistry), tmp_path)
    assert result2["proposals"] == []
    assert any("no automatic retry" in w for w in result2["designer_responses"][0]["meta"]["warnings"])
    assert client.chat.completions.create.call_count == 1
    usage = json.loads((tmp_path / "usage.json").read_text())
    assert usage["api_calls"] == 1 and usage["tokens"] is None
    assert usage["token_usage_complete"] is False
    assert "PRIVATE_TEST_VALUE" not in "".join(p.read_text() for p in tmp_path.rglob("*.json"))


def test_keyboard_interrupt_still_aborts_generation(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.side_effect = KeyboardInterrupt()
    generator = TeamGenerator(chemistry, client=client, max_attempts=2)
    with pytest.raises(KeyboardInterrupt):
        generator.generate(context(chemistry), tmp_path)
    # Resume: reserved attempt with no response is soft-failed, never resent.
    result = generator.generate(context(chemistry), tmp_path)
    assert result["proposals"] == []
    assert any("no automatic retry" in w for w in result["designer_responses"][0]["meta"]["warnings"])
    assert client.chat.completions.create.call_count == 1


def test_truncated_response_triggers_repair(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.side_effect = [
        completion(["CCO", "CCCO"], finish="length"),
        completion(["CCO", "CCCO"]),
    ]
    generator = TeamGenerator(chemistry, client=client, max_attempts=2)
    result = generator.generate(context(chemistry), tmp_path)
    assert len(result["proposals"]) == 2
    assert client.chat.completions.create.call_count == 2


def test_truncated_response_allow_partial_avoids_round_abort(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.return_value = completion(["CCO", "CCCO"], finish="length")
    generator = TeamGenerator(chemistry, client=client, max_attempts=1, allow_partial=True)
    result = generator.generate(context(chemistry), tmp_path)
    assert result["proposals"] == []
    warnings = result["designer_responses"][0]["meta"]["warnings"]
    assert any("partial" in w for w in warnings)


def test_one_hard_failed_seed_does_not_abort_generation(tmp_path, chemistry):
    """A seed that exhausts retries returns 0 candidates; other seeds still contribute."""
    ctx = context(chemistry, 3)
    second = chemistry.screen("CCN")
    second["candidate_id"] = molecule_id(second["canonical_smiles"])
    ctx["seeds"].append(second)
    client = Mock()
    # Seed 1 (2 proposals): both attempts unparseable → empty stub.
    # Seed 2 (1 proposal): success.
    client.chat.completions.create.side_effect = [
        SimpleNamespace(model_dump=lambda **kw: {
            "id": "bad1", "model": "m", "usage": {},
            "choices": [{"finish_reason": "stop", "message": {"content": "{"}}],
        }),
        SimpleNamespace(model_dump=lambda **kw: {
            "id": "bad2", "model": "m", "usage": {},
            "choices": [{"finish_reason": "stop", "message": {"content": "not-json"}}],
        }),
        completion(["CCCCO"]),
    ]
    generator = TeamGenerator(chemistry, client=client, max_attempts=2)
    result = generator.generate(ctx, tmp_path)
    assert len(result["designer_responses"]) == 2
    assert result["designer_responses"][0]["meta"]["accepted"] == 0
    assert any("worker failed" in w for w in result["designer_responses"][0]["meta"]["warnings"])
    assert len(result["proposals"]) == 1
    assert result["proposals"][0]["smiles"]


def test_multi_seed_allocation_and_provenance(tmp_path, chemistry):
    ctx = context(chemistry, 3)
    second = chemistry.screen("CCN")
    second["candidate_id"] = molecule_id(second["canonical_smiles"])
    ctx["seeds"].append(second)
    client = Mock()
    client.chat.completions.create.side_effect = [completion(["CCO", "CCCO"]), completion(["CCCCO"])]
    result = TeamGenerator(chemistry, client=client).generate(ctx, tmp_path)
    assert [r["meta"]["requested"] for r in result["designer_responses"]] == [2, 1]
    assert len(result["proposals"]) == 3
    assert all(p["parent_id"] is None for p in result["proposals"])
    assert result["designer_responses"][1]["seed_id"] == second["candidate_id"]


def test_shared_filters_and_charge_preservation(chemistry):
    assert chemistry.screen("C[NH2+]CC")["canonical_smiles"] == "CC[NH2+]C"
    for smiles, reason in [("CC(O)F", "unspecified_tetrahedral_stereochemistry"),
                           ("[CH2]CC", "radical"), ("CCO.CCN", "multiple_fragments")]:
        assert reason in chemistry.screen(smiles)["reasons"]
    request = DesignerRequest.model_validate({
        "round_id": "r1", "goal": {}, "global_constraints": {"mw": [40, 500]},
        "seed": {"seed_id": "seed", "mode": "diverse", "instruction": "test"}, "n_for_this_seed": 1,
    })
    result = validate_candidate_batch([{"smiles": "CC(O)F"}], request, chemistry.filter_config)
    assert not result.ok and "stereochemistry" in result.rejected[0].reason


@pytest.fixture
def predictor_files(tmp_path, monkeypatch):
    checkpoint = tmp_path / "model.ckpt"
    checkpoint.write_bytes(b"test fixture; not a trained model")
    metadata = {
        "model_sha256": file_hash(checkpoint), "training_reference": "test fixture",
        "rdkit_version": version("rdkit"), "chemprop_version": "2.3.1",
        "descriptor_names": list(DEFAULT_DESCRIPTOR_NAMES),
        "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize",
    }
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(json.dumps(metadata))
    monkeypatch.setattr("workflow_controller.team_scoring.version",
                        lambda name: "2.3.1" if name == "chemprop" else "test" if name == "torch" else version(name))
    monkeypatch.setattr("workflow_controller.team_scoring.expected_descriptor_dim_from_checkpoint", lambda p: 10)
    monkeypatch.setattr("workflow_controller.team_scoring._find_chemprop_executable", lambda: "chemprop-test")
    monkeypatch.setattr("chemistry_scoring.scoring.expected_descriptor_dim_from_checkpoint", lambda p: 10)
    monkeypatch.setattr("chemistry_scoring.scoring._find_chemprop_executable", lambda: "chemprop-test")
    return checkpoint, metadata_path


def fake_cli(monkeypatch, *, reverse=False, fail=False):
    def run(command, **kwargs):
        if fail:
            raise TimeoutError("test timeout")
        frame = pd.read_csv(command[command.index("--test-path") + 1])
        features = np.load(command[command.index("--descriptors-path") + 1])["arr_0"]
        assert features.shape == (len(frame), 10)
        assert kwargs["timeout"] == 300
        frame["F2"] = [-7.0 - i for i in range(len(frame))]
        if reverse:
            frame = frame.iloc[::-1]
        frame.to_csv(command[command.index("--preds-path") + 1], index=False)
    mocked = Mock(side_effect=run)
    monkeypatch.setattr("chemistry_scoring.scoring.subprocess.run", mocked)
    return mocked


def make_components(chemistry, predictor_files, client):
    return Components(TeamGenerator(chemistry, client=client), chemistry,
                      ChempropPredictor(*predictor_files), DiverseSelector(chemistry), DemoDocker())


def test_integrated_round_and_resume(tmp_path, chemistry, predictor_files, monkeypatch):
    cli = fake_cli(monkeypatch)
    client = Mock()
    client.chat.completions.create.return_value = completion(["CCO", "CCCO"])
    components = make_components(chemistry, predictor_files, client)
    config = RoundConfig("team_test", max_proposals=2, docking_budget=1, docking_batch_size=1, seeds=("c1ccccc1",))
    first = run_round(config, components, tmp_path)
    assert first["status"] == "completed" and first["is_synthetic"] is True
    assert first["counts"]["predicted"] == 2 and first["counts"]["docking_succeeded"] == 1
    assert first["best_predicted"]["canonical_smiles"] == "CCCO"
    artifacts = {p.name: p.read_bytes() for p in (tmp_path / "team_test/round_001").glob("*.*")}
    assert run_round(config, components, tmp_path) == first
    assert artifacts == {p.name: p.read_bytes() for p in (tmp_path / "team_test/round_001").glob("*.*")}
    assert cli.call_count == client.chat.completions.create.call_count == 1


def test_resume_partial_prediction_write_reuses_batch(tmp_path, chemistry, predictor_files, monkeypatch):
    cli = fake_cli(monkeypatch)
    client = Mock()
    client.chat.completions.create.return_value = completion(["CCO", "CCCO"])
    components = make_components(chemistry, predictor_files, client)
    config = RoundConfig("resume_batch", max_proposals=2, docking_budget=1, seeds=("c1ccccc1",))
    original = ExperimentStore.set_stage
    writes = []
    def interrupted(self, rid, name, status, payload):
        if name.startswith("prediction:") and status == "completed":
            writes.append(name)
            if len(writes) == 2:
                raise KeyboardInterrupt()
        return original(self, rid, name, status, payload)
    with monkeypatch.context() as scoped:
        scoped.setattr(ExperimentStore, "set_stage", interrupted)
        with pytest.raises(KeyboardInterrupt):
            run_round(config, components, tmp_path)
    assert run_round(config, components, tmp_path)["counts"]["predicted"] == 2
    assert cli.call_count == client.chat.completions.create.call_count == 1


def test_batch_failure_records_every_candidate_without_docking(tmp_path, chemistry, predictor_files, monkeypatch):
    cli = fake_cli(monkeypatch, fail=True)
    client = Mock()
    client.chat.completions.create.return_value = completion(["CCO", "CCCO"])
    components = make_components(chemistry, predictor_files, client)
    config = RoundConfig("failed_batch", max_proposals=2, docking_budget=1, seeds=("c1ccccc1",))
    result = run_round(config, components, tmp_path)
    assert result["status"] == "completed_with_errors"
    assert result["counts"]["prediction_failed"] == 2 and result["budget"]["used"] == 0
    assert run_round(config, components, tmp_path) == result
    assert cli.call_count == 1


def test_chemprop_reordered_output_is_rejected(predictor_files, monkeypatch):
    fake_cli(monkeypatch, reverse=True)
    with pytest.raises(ValueError, match="SMILES/order"):
        ChempropPredictor(*predictor_files).predict_many(["CCO", "CCCO"])


@pytest.mark.parametrize("field,value", [
    ("model_sha256", "wrong"), ("training_reference", ""), ("rdkit_version", "wrong"),
    ("descriptor_names", list(reversed(DEFAULT_DESCRIPTOR_NAMES))),
    ("units", "pIC50"), ("chemprop_version", "wrong"),
])
def test_unverified_model_metadata_is_rejected(predictor_files, field, value):
    checkpoint, metadata_path = predictor_files
    metadata = json.loads(metadata_path.read_text())
    metadata[field] = value
    metadata_path.write_text(json.dumps(metadata))
    with pytest.raises(ValueError):
        ChempropPredictor(checkpoint, metadata_path)


def test_explicit_prediction_column_cannot_fall_back(predictor_files, monkeypatch):
    fake_cli(monkeypatch)
    predictor = ChempropPredictor(*predictor_files, prediction_column="missing")
    with pytest.raises(ValueError, match="column is missing"):
        predictor.predict_many(["CCO"])


def test_team_cli_wires_actual_generator_and_relative_model_paths(tmp_path, monkeypatch):
    from workflow_controller.__main__ import load_config
    predictor = Mock()
    docker = Mock()
    monkeypatch.setattr("workflow_controller.team_scoring.ChempropPredictor", predictor)
    monkeypatch.setattr("workflow_controller.docking.DockstringDocker", docker)
    config_path = tmp_path / "team.json"
    config_path.write_text(json.dumps({
        "mode": "team", "round": {"run_id": "configured", "seeds": ["c1ccccc1"]},
        "scoring": {"model_path": "model.ckpt", "metadata_path": "metadata.json"},
    }))
    _, components, _ = load_config(config_path, env_file=tmp_path / "private.env")
    assert isinstance(components.generator, TeamGenerator)
    assert isinstance(components.chemistry, TeamChemistry)
    assert components.generator.chemistry is components.chemistry
    assert components.generator.env_file == tmp_path / "private.env"
    predictor.assert_called_once_with(model_path=tmp_path / "model.ckpt", metadata_path=tmp_path / "metadata.json")


def test_missing_model_fails_before_loading_key(tmp_path, monkeypatch):
    from workflow_controller.__main__ import load_config
    key_reader = Mock(side_effect=AssertionError("must not access a key"))
    monkeypatch.setattr("workflow_controller.team_generation.read_api_key", key_reader)
    config_path = tmp_path / "team.json"
    config_path.write_text(json.dumps({
        "mode": "team", "round": {"run_id": "missing_model", "seeds": ["c1ccccc1"]},
        "scoring": {"model_path": "absent.ckpt", "metadata_path": "metadata.json"},
    }))
    with pytest.raises(FileNotFoundError, match="checkpoint not found"):
        load_config(config_path)
    key_reader.assert_not_called()


def test_failed_team_generation_exports_usage(tmp_path, chemistry):
    client = Mock()
    client.chat.completions.create.return_value = completion(["invalid"])
    components = Components(TeamGenerator(chemistry, client=client), chemistry,
                            SimpleNamespace(signature={"backend": "unused"}),
                            DiverseSelector(chemistry), DemoDocker())
    config = RoundConfig("bad_generation", max_proposals=2, docking_budget=1, seeds=("c1ccccc1",))
    summary = run_round(config, components, tmp_path)
    # Soft worker failure → empty proposals → round ends without docking spend.
    assert summary["status"] == "no_candidates" and summary["budget"]["used"] == 0
    assert summary["generation_usage"]["api_calls"] == 1
    assert summary["generation_usage"]["tokens"]["total_tokens"] == 30
    saved = json.loads((tmp_path / "bad_generation/round_001/summary.json").read_text())
    assert saved["status"] == "no_candidates"
