import json
from types import SimpleNamespace

import pytest

from experiment_memory.designer_context import MAX_CHARS, worker_lineages
from molecular_designer.prompts import build_designer_messages
from scripts import compare_designer_memory as comparison
from tests.test_critic_structural_history import attempt, measurement, store
from tests.test_designer import make_local_request
from workflow_controller.state import encode
from workflow_controller.team_generation import TeamGenerator, worker_to_designer_request
from strategy_planner.schemas import WorkerPacket

COMPONENTS = {"docker":{"is_synthetic":False},
              "predictor":{"is_synthetic":False,"backend":"team_chemprop_batch_v1"}}
WORKER = {"worker_id":"W01","mode":"local","seed_id":"parent","smiles":"c1ccccc1",
          "instruction":"Try a different substituent.","sim_to_parent":[0.4,0.7]}


@pytest.fixture
def history(store):
    for rid in (1,2):
        store.db.execute("INSERT INTO rounds VALUES (?, '{}','completed','','',NULL)", (rid,))
    store.set_stage(2,"planning","completed",{"workers":[WORKER]})
    row = store.payload(2,"screening")[0]
    row["proposal"]["smiles"] = row["canonical_smiles"]
    store.set_stage(2,"screening","completed",[row])
    return store


def get(store, workers=None, rid=3, components=COMPONENTS):
    return worker_lineages(store.db, workers or [WORKER],before_round=rid,components=components)


@pytest.mark.parametrize("child,outcome", [(-11,"child better"),(-10,"child equal"),(-9,"child worse"),
                                          (None,"no comparable native pair")])
def test_exact_parent_and_native_comparisons(history, child, outcome):
    if child is not None:
        attempt(history,2,"child","Fc1ccccc1",child)
    history.db.execute("PRAGMA query_only=ON")
    row, = get(history)["W01"]
    assert outcome in row["note"] and "terminal_F_addition" in row["note"]
    assert "IGNORE" not in encode(row) and row["dock"] == child and row["chemprop"] == -9.5


@pytest.mark.parametrize("has_parent_attempt", [False, True])
def test_seed_display_score_cannot_supply_or_override_child_baseline(history, has_parent_attempt):
    if not has_parent_attempt:
        history.db.execute("DELETE FROM attempts WHERE candidate_id='parent'")
    attempt(history,2,"child","Fc1ccccc1",-11)
    worker = WorkerPacket.model_validate(WORKER | {"dock":-13.5})
    row, = get(history, [worker.model_dump()])["W01"]
    req = worker_to_designer_request(worker,round_id="r3",target="F2",soft_threshold=None,
                                     global_avoid_smarts=[],mw=(0,1000),neighbors=[],lineage=[row])
    prompt = build_designer_messages(req)[1]["content"]
    assert '"dock": -13.5' in prompt and '"dock": -11' in prompt
    assert "Unlisted edits may already have been tried" in prompt
    if has_parent_attempt:
        assert "child better vs chemical parent (same-run R1 native -10 kcal/mol)" in prompt
    else:
        assert "THIS SEED.dock is not a verified same-run parent baseline for this child" in prompt
        assert all(f"child {result} vs" not in row["note"] for result in ("better","worse","equal"))


def test_failed_docking_and_incompatible_parent(history):
    history.db.execute("DELETE FROM attempts")
    attempt(history,2,"child","Fc1ccccc1",-90,status="failed")
    row, = get(history)["W01"]
    assert "native=failed" in row["note"] and row["dock"] is None
    history.db.execute("DELETE FROM attempts")
    attempt(history,1,"parent","c1ccccc1",-9,measurement=measurement(-9)|{"direction":"maximize"})
    attempt(history,2,"child","Fc1ccccc1",-10)
    row, = get(history)["W01"]
    assert row["dock"] == -10 and "no comparable native pair" in row["note"]
    assert get(history,components=COMPONENTS | {"docker":{"is_synthetic":True}}) == {}
    assert get(history,components=COMPONENTS | {"predictor":{"is_synthetic":True}})["W01"][0]["chemprop"] is None


def test_cutoff_worker_scope_and_conflicting_binding(history):
    workers = [WORKER] + [WORKER|{"worker_id":str(i)}|change for i,change in enumerate([
        {"mode":"diverse"},{"mode":"explore"},{"seed_id":"other"},{"smiles":"Cc1ccccc1"}])]
    before = get(history,workers)
    assert list(before)==["W01"] and not get(history,rid=2)
    history.set_stage(3,"planning","completed",{"workers":[{"seed_id":"parent","smiles":"CC"}]})
    attempt(history,3,"child","Fc1ccccc1",-80)
    assert get(history,workers)==before
    history.set_stage(2,"planning","completed",{"workers":[{"seed_id":"parent","smiles":"CC"}]})
    assert not get(history)


def test_ignore_incomplete_invalid_duplicate_or_unbound(history):
    row = history.payload(2,"screening")[0]
    for records in ([row,row],[row|{"eligible":False}], [row|{"canonical_smiles":"bad!"}],
                    [row|{"proposal":row["proposal"]|{"smiles":"CC"}}]):
        history.set_stage(2,"screening","completed",records)
        assert not get(history)
    history.set_stage(2,"screening","completed",[row])
    history.db.execute("UPDATE rounds SET status='running' WHERE id=2")
    assert not get(history)


def test_earlier_reseed_or_missing_plan_is_not_a_verified_local_parent(history):
    for workers in ([], [WORKER|{"mode":"explore"}], [WORKER|{"smiles":"C"}]):
        history.set_stage(2,"planning","completed",{"workers":workers})
        assert not get(history)


def test_budget_and_only_lineage_changes(history):
    row = history.payload(2,"screening")[0]
    children = ["Fc1ccccc1","Clc1ccccc1","Brc1ccccc1","Cc1ccccc1","Ic1ccccc1"]
    history.set_stage(2,"screening","completed",[
        row|{"candidate_id":f"child{i}","canonical_smiles":s,"proposal":{"smiles":s,"parent_id":"parent"}}
        for i,s in enumerate(children)])
    lineage = get(history)["W01"]
    assert len(lineage)==3 and len(json.dumps(lineage,indent=2))<=MAX_CHARS
    assert sum("Unlisted edits may already have been tried" in row["note"] for row in lineage) == 1
    args = dict(round_id="r3",target="F2",soft_threshold=None,global_avoid_smarts=[],mw=(0,1000),neighbors=[])
    worker = WorkerPacket.model_validate(WORKER)
    control = worker_to_designer_request(worker, **args)
    on = worker_to_designer_request(worker,**args,lineage=lineage)
    assert control.model_dump(exclude={"lineage"}) == on.model_dump(exclude={"lineage"})
    actual = build_designer_messages(on)
    assert actual[0] == build_designer_messages(control)[0]
    assert actual[1]["content"].replace(json.dumps(lineage,indent=2),"[]") == build_designer_messages(control)[1]["content"]


def test_off_by_default_and_strict_switch():
    chemistry = SimpleNamespace(signature={})
    assert not TeamGenerator(chemistry).use_designer_memory
    assert TeamGenerator(chemistry,use_designer_memory=True).signature["designer_memory"]
    with pytest.raises(ValueError,match="boolean"):
        TeamGenerator(chemistry,use_designer_memory="false")


def test_evaluation_keeps_repeats_edits_and_claims_separate():
    req = make_local_request(n_for_this_seed=2,seed=
                             {"seed_id":"parent","smiles":"c1ccccc1","mode":"local","instruction":"Edit","sim_to_parent":[0,1]})
    case = {"request":req.model_dump(mode="json"),"filters":{"mw_range":[0,1000]},"observed_prior_proposals":["Fc1ccccc1"]}
    result = comparison.assess(json.dumps({"candidates":[{"smiles":"Fc1ccccc1","note":"binds strongly"},
                                                          {"smiles":"c1ccccc1"}]}),case)
    assert result["batch_valid"] and result["accepted"][0]["seen_in_prior_proposals"]
    assert result["accepted"][0]["verified_edit"]["label"]=="terminal_F_addition"
    assert result["accepted"][0]["unverified_note"]=="binds strongly"
    assert result["accepted"][1]["same_as_seed"] and result["distinct_ring_scaffolds"]==1


def test_comparison_stops_before_network_on_drift(tmp_path,monkeypatch):
    monkeypatch.setattr(comparison,"freeze",lambda root: {"new":"evidence"})
    monkeypatch.setattr(comparison,"load_nrp_client",lambda path: pytest.fail("dispatch before verification"))
    comparison.save(tmp_path/"freeze.json",{"old":"evidence"})
    with pytest.raises(ValueError,match="changed"):
        comparison.run(SimpleNamespace(command="run",archive=tmp_path,prepared=tmp_path,out=tmp_path/"new",live=True))
    assert not (tmp_path/"new").exists()


def test_planned_generator_dispatches_worker_specific_lineage_without_llm(history,tmp_path,monkeypatch):
    from workflow_controller.team_scoring import TeamChemistry
    workers = [WORKER] + [dict(worker_id=f"W{i:02d}",mode="explore",instruction="Explore") for i in range(2,11)]
    plan = {"round_id":"r3","workers":workers,"round_spec":{"mix":{"local":1,"diverse":0,"explore":9},"dock_k":10}}
    ctx = {"planner_response":plan, "max_proposals":50,"target":"F2",
           "designer_lineages":get(history,workers)}
    for enabled in (False,True):
        actual = {}
        gen = TeamGenerator(TeamChemistry(),use_designer_memory=enabled,max_workers=1)
        def capture(index,worker,request,directory):
            actual[worker.worker_id] = request
            stub = gen._empty_worker_response(request,reasons=["test capture"])
            return index,worker,stub.model_dump(),stub
        monkeypatch.setattr(gen,"_run_one_worker",capture)
        gen.generate(ctx,tmp_path/str(enabled)/"round_003"/"generation")
        assert bool(actual["W01"].lineage) == enabled
        assert all(not req.lineage for key, req in actual.items() if key!="W01")


def test_matched_runner_records_raw_assessment_and_backend_mismatch(tmp_path,monkeypatch):
    req = make_local_request(n_for_this_seed=1)
    case = {"request":req.model_dump(mode="json"), "filters":{"mw_range":[0,1000]}, "observed_prior_proposals":[],
            "arms":{"OFF":{"messages":[]},"ON":{"messages":[]}}}
    data = {"cases":{"fixture":case}}
    comparison.save(tmp_path/"freeze.json",data)
    monkeypatch.setattr(comparison,"freeze",lambda root:data)
    fingerprints = iter(["one","two"])
    def create(**kwargs):
        raw = {"model":"fixture","system_fingerprint":next(fingerprints),
               "choices":[{"finish_reason":"stop","message":{"content":json.dumps({"candidates":[{"smiles":"CCO"}]})}}]}
        return SimpleNamespace(model_dump=lambda **kwargs:raw)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(comparison,"load_nrp_client",lambda path:client)
    out = tmp_path/"out"
    comparison.run(SimpleNamespace(command="run",archive=tmp_path,prepared=tmp_path,out=out,
                                   live=True,env_file=None,pairs=1))
    for arm in case["arms"]:
        record = comparison.read(out/f"fixture_pair1_{arm}"/"record.json")
        assert record["status"]=="assessed" and record["raw"] and record["assessment"]["batch_valid"]
    assert not comparison.read(out/"summary.json")[0]["same_backend_verified"]
