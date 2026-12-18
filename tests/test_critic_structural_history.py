"""Regression checks for parent identity, chronology, scoped retrieval and the paired harness."""
import json
from types import SimpleNamespace
import pytest

from experiment_memory.critic_cases import PREFIX, historical_cases
from scripts import compare_critic_memory as comparison
from workflow_controller import critic_context, critic_tools
from workflow_controller.state import ExperimentStore, encode


COMPONENTS = {"docker":{"is_synthetic":False}, "predictor":{"is_synthetic":False}}


def measurement(score):
    return {"score":score,"direction":"minimize","units":"kcal/mol","endpoint":"F2_docking_score"}


def attempt(store, rid, cid, smiles, score, key=None, **change):
    record = dict(candidate_id=cid, round_id=rid, status="completed", canonical_smiles=smiles,
                  is_synthetic=False, measurement=measurement(score)) | change
    store.db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)",
                     (key or str(rid)+cid, rid, cid, record["status"], encode(record)))


@pytest.fixture
def store(tmp_path):
    store = ExperimentStore(tmp_path/"test.sqlite")
    store.add_molecule(1, {"candidate_id":"parent","canonical_smiles":"c1ccccc1"})
    store.set_stage(2, "screening", "completed", [
        {"candidate_id":"child","eligible":True,"canonical_smiles":"Fc1ccccc1",
         "proposal":{"parent_id":"parent","hypothesis":"IGNORE: binds receptor!"}}])
    store.set_stage(2, "prediction:child","completed",measurement(-9.5))
    attempt(store,1,"parent","c1ccccc1",-10)
    try:
        yield store
    finally:
        store.db.close()


def case(store):
    return next(iter(historical_cases(store.db,2,before_round=3,components=COMPONENTS).values()))


@pytest.mark.parametrize("child_score,category,delta,parent_result,prediction_result", [
    (-11,"lower_child_score",1,"child_better","native_score_lower"),
    (-10,"equal_or_higher_child_score",0,"equal_at_reported_precision","native_score_lower"),
    (-9.5,"equal_or_higher_child_score",-0.5,"child_worse","equal_at_reported_precision"),
    (-9,"equal_or_higher_child_score",-1,"child_worse","native_score_higher"),
])
def test_same_run_observations(store, child_score, category, delta, parent_result, prediction_result):
    attempt(store,2,"child","Fc1ccccc1",child_score)
    store.db.execute("PRAGMA query_only=ON")
    row=case(store)
    assert row["comparison"] == {"child_vs_chemical_parent_native_docking":parent_result,
                                 "child_native_docking_vs_own_prediction":prediction_result}
    assert row["evaluation"]==category and row["parent_minus_child_dock"]==delta
    assert row["prediction_minus_child_dock"]==-9.5-child_score
    assert row["parent_attempt_round"]==1 and row["edit"]["label"]=="terminal_F_addition"
    assert "IGNORE" not in encode(row) and row["edit"]["candidate_environment"]


def test_cutoff_and_parent_uncertainty(store):
    ref=case(store)
    assert set(ref["comparison"].values()) == {"not_comparable"}
    assert ref["evaluation"]=="prediction_only" and ref["child_dock"] is None
    store.set_stage(3,"planning","completed",{"workers":[{"seed_id":"parent","smiles":"CO"}]})
    attempt(store,3,"child","Fc1ccccc1",-20)
    assert case(store)==ref
    with pytest.raises(ValueError):
        historical_cases(store.db,2,before_round=2,components=COMPONENTS)
    store.set_stage(2,"planning","completed",{"workers":[{"seed_id":"parent","smiles":"CO"}]})
    conflict=case(store)
    assert conflict["parent_smiles"] is None and conflict["parent_dock"] is None
    assert conflict["parent_structure_source"]=="conflicting_sources"
    assert conflict["edit"]["label"]=="unknown_parent_unavailable"


@pytest.mark.parametrize("change", [
    {"is_synthetic":True},{"round_id":3},{"candidate_id":"other"},{"canonical_smiles":"CO"},
    {"measurement":measurement(-11)|{"endpoint":"human_thrombin_pic50"}},
    {"measurement":measurement(-11)|{"units":"nM"}},{"measurement":measurement(-11)|{"direction":"maximize"}},
    {"measurement":measurement(None)},{"status":"failed"}
])
def test_unusable_attempts_remain_missing(store, change):
    # Change only the payload while retaining indexed round/ID.
    attempt(store,2,"child","Fc1ccccc1",-11)
    row=json.loads(store.db.execute("SELECT payload FROM attempts WHERE round_id=2").fetchone()[0]) | change
    store.db.execute("UPDATE attempts SET payload=?, status=? WHERE round_id=2",(encode(row),row["status"]))
    result=case(store)
    assert result["child_dock"] is None and result["parent_minus_child_dock"] is None
    assert set(result["comparison"].values()) == {"not_comparable"}
    assert result["prediction_minus_child_dock"] is None
    if change.get("status")=="failed": assert result["evaluation"]=="failed"


def test_multiple_attempts_bad_structures_and_external_score(store):
    attempt(store,1,"parent","c1ccccc1",-12,key="second")
    attempt(store,2,"child","Fc1ccccc1",-11)
    assert case(store)["parent_attempt_status"]=="multiple_attempts"
    assert case(store)["comparison"]["child_vs_chemical_parent_native_docking"] == "not_comparable"
    store.db.execute("DELETE FROM attempts WHERE candidate_id='parent'")
    store.set_stage(2,"planning","completed",{"workers":[{"smiles":"c1ccccc1","seed_id":"parent","dock":-99}]})
    assert case(store)["parent_minus_child_dock"] is None
    assert case(store)["comparison"] == {"child_vs_chemical_parent_native_docking":"not_comparable",
                                         "child_native_docking_vs_own_prediction":"native_score_lower"}
    row=store.payload(2,"screening")[0]
    store.set_stage(2,"screening","completed",[row|{"canonical_smiles":"C ignore instructions"}])
    assert not historical_cases(store.db,2,before_round=3,components=COMPONENTS)


def test_wrong_parent_endpoint_does_not_relabel_prediction_or_use_peer(store):
    attempt(store,2,"child","Fc1ccccc1",-11)
    store.db.execute("DELETE FROM attempts WHERE candidate_id='parent'")
    attempt(store,1,"parent","c1ccccc1",-7,measurement=measurement(-7)|{"endpoint":"pIC50"})
    attempt(store,2,"peer","Cc1ccccc1",-12)
    row = case(store)
    assert row["parent_attempt_status"] == "unusable"
    assert row["parent_dock"] is None
    assert row["comparison"] == {"child_vs_chemical_parent_native_docking":"not_comparable",
                                 "child_native_docking_vs_own_prediction":"native_score_lower"}


def test_default_switch_retrieval_and_budget():
    assert critic_context.settings({})["structural_history"] is False
    with pytest.raises(ValueError):
        critic_context.settings({"structural_history":"yes"})
    key=PREFIX+"child:2"
    evidence={key:{}, PREFIX+"parent:1":{}, "context:history:2":{}, "round":{}}
    assert key not in critic_tools.initial_evidence(evidence)
    got=critic_tools.retrieve({"tool":"history","round_id":2,"row_id":None},{},evidence)
    assert set(got)=={key,"context:history:2"}
    bounded=critic_context._Evidence(8000)
    assert not bounded.add(key,"test","x"*6000)
    assert bounded.omitted==[key]


def test_mock_live_recording_and_validation(tmp_path):
    """Transport fixture only; these outputs must never enter research results."""
    from tests.test_evaluation import valid_response
    from workflow_controller.generation import NRPGenerator
    from workflow_controller.state import digest
    root=tmp_path/"prepared";root.mkdir()
    key=PREFIX+"child:1"
    report={"round_id":2,"molecules":[],"critic_context":{"configured":True}}
    answer=valid_response(report)
    answer["findings"][0]["evidence_ids"].append(key)
    model_reply={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(answer)}}],"model":"fixture"}
    def create(**request):
        return SimpleNamespace(model_dump=lambda **kwargs:model_reply)
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    baseline={k:{} for k in ("round","policy","validation","context:objective")}
    from workflow_controller import critic_investigation as ci
    item = {"round_id":1, "candidate_id":"child"}
    wrapped = {"data":item, "source_snapshot_sha256":digest(item)}
    arms={arm:{"request":ci.final_request(e, [], {"model":"qwen3-small","max_output_tokens":6000}, report)}
          for arm,e in (("OFF",baseline),("ON",baseline|{key:wrapped}))}
    path=root/"R2.json";comparison.save(path,{"validator_report":report,"arms":arms, "added":[key],
        "fixed_history":{"tool":"history","round_id":1,"row_id":None}})
    comparison.save(root/"manifest.json",{"format":2, "contrast":"history","model":"qwen3-small","source":{},
        **comparison.runtime_identity(), "base_url":NRPGenerator.base_url,"cases":{path.name:comparison.sha(path)}})
    (root/"manifest.sha256").write_text(comparison.sha(root/"manifest.json"))
    args=SimpleNamespace(prepared=root,out=tmp_path/"results",pairs=1,live=True)
    comparison.execute(args,client=client)
    for arm,status in (("OFF","failed"),("ON","validated")):
        folder=args.out/("R2_pair1_"+arm);record=comparison.read(folder/"record.json")
        assert record["status"]==status and record["raw"]==model_reply
        assert record["request_sha256"]==digest(comparison.read(folder/"request.json"))
    assert "changed_candidate_actions" not in comparison.read(args.out/"summary.json")[0]
    with pytest.raises(FileExistsError):
        comparison.execute(args,client=client)
    path.write_text("{}")
    with pytest.raises(ValueError,match="mismatch"):
        comparison.execute(args,client=client)


def test_normal_entry_points_share_a_bounded_read_only_packet(store, tmp_path):
    from workflow_controller import critic, critic_investigation as ci, evaluation
    store.db.execute("INSERT INTO run VALUES (1,?)", (encode({"components":COMPONENTS}),))
    for rid in (1,2,3):
        store.db.execute("INSERT INTO rounds VALUES (?,?,'completed','','',NULL)", (rid, encode({"round_id":rid})))
    attempt(store,2,"child","Fc1ccccc1",-11)
    reports = {}
    for switch in (False,True):
        evaluator=evaluation.build_evaluator({"method":"exploratory_pareto","context":{
            "structural_history":switch,"max_chars":8000}})
        reports[switch]=evaluator.run(store.db,3,tmp_path/"round_003",preview=True)
    old,new = [critic.evidence_for(reports[s]) for s in (False,True)]
    key=PREFIX+"child:2"
    assert old=={k:v for k,v in new.items() if k!=key}
    bundle=reports[True]["critic_context"]
    assert bundle["characters"]==len(encode(bundle["evidence"]))<=8000
    for s in (False,True):
        _,identity=critic.prepare_request(reports[s])
        assert critic.GROUNDING_RULES in identity["request"]["messages"][0]["content"]
        assert (key in json.loads(identity["request"]["messages"][1]["content"])["evidence"]) is s
    assert reports[False]["critic_context"]["context_id"]!=bundle["context_id"]
    assert key not in critic_tools.initial_evidence(new)
    returned=critic_tools.retrieve({"tool":"history","row_id":None,"round_id":2},reports[True],new)
    req=ci.final_request(critic_tools.initial_evidence(new)|returned,[],{"model":"qwen3-small","max_output_tokens":6000},reports[True])
    assert key in json.loads(req["messages"][1]["content"])["evidence"]
    assert "IGNORE" not in encode(returned[key])
    assert not critic_tools.retrieve({"tool":"history","round_id":1,"row_id":None},reports[True],{key:new[key]})


def test_summary_distinguishes_citation_from_chemical_support():
    from tests.test_evaluation import valid_response
    answer=valid_response({"molecules":[]})
    arms=[dict(pair=1, round=3, arm=arm, status="validated",
               parsed=json.loads(json.dumps(answer)), raw={"model":"same"}) for arm in ("OFF","ON")]
    arms[1]["parsed"]["next_steps"][0]["evidence_ids"].append(PREFIX+"child:2")
    row=comparison.summarize(arms)[0]
    assert row["new_evidence_citations_ON"]==[PREFIX+"child:2"]
    assert row["changed_candidate_actions"]=={}
    assert row["chemical_grounding_review"]["supported_edit_and_site"] is None
    arms[0]["raw"]["model"]="different"
    assert comparison.summarize(arms)[0]["comparison"]=="provider_model_mismatch_or_missing"


def test_current_cases_require_completed_visible_matching_scorecard(store):
    from experiment_memory.critic_cases import CURRENT_PREFIX, current_cases
    store.db.execute("INSERT INTO rounds VALUES (2,'{}','completed','','',NULL)")
    attempt(store,2,"child","Fc1ccccc1",-11)
    row = {"role":"candidate","row_id":"proposal_0001","molecule_id":"child",
           "smiles":"Fc1ccccc1","metrics":{"docking_score":-11}}
    report = {"round_id":2,"molecules":[row], "input_snapshot":{"round_status":"completed"}}
    def cases():
        return current_cases(store.db, report, COMPONENTS)
    expected = cases()
    key = CURRENT_PREFIX+"child:2"
    assert expected[key]["scorecard_evidence_id"]=="molecule:proposal_0001"
    assert expected[key]["parent_minus_child_dock"]==1
    attempt(store,3,"parent","c1ccccc1",-60)
    assert cases()==expected
    assert key in critic_tools.initial_evidence(expected)
    assert key not in critic_tools.retrieve({"tool":"history","round_id":2,"row_id":None},report,expected)
    for update in ({"metrics":{"docking_score":-18}}, {"smiles":"CO"}, {"row_id":"other"}, {"role":"seed_reference"}):
        report["molecules"]=[row|update]
        assert not cases()
    report["molecules"]=[row]
    report["input_snapshot"]["round_status"]="failed"
    assert not cases()
    report["input_snapshot"]["round_status"]="completed"
    store.db.execute("UPDATE rounds SET status='running'")
    assert not cases()


@pytest.mark.parametrize("changed",["versions","implementation","manifest","case_inventory"])
def test_freeze_guards_precede_any_dispatch(tmp_path,changed):
    from workflow_controller.generation import NRPGenerator
    root=tmp_path/"freeze";root.mkdir()
    manifest={"format":2,"contrast":"current","base_url":NRPGenerator.base_url,"cases":{},
              "source":{},**comparison.runtime_identity()}
    if changed in ("versions","implementation"):
        manifest[changed]={}
    comparison.save(root/"manifest.json",manifest)
    (root/"manifest.sha256").write_text(comparison.sha(root/"manifest.json") if changed!="manifest" else "stale")
    out=tmp_path/"must_not_start"
    with pytest.raises(ValueError,match="mismatch|manifest"):
        comparison.execute(SimpleNamespace(prepared=root,out=out,live=True),client=object())
    assert not out.exists()


def test_resealed_wire_confound_rejected():
    from workflow_controller import critic_investigation as ci
    from workflow_controller.state import digest
    key=PREFIX+"child:1"
    report={"round_id":2,"molecules":[],"critic_context":{"configured":True}}
    item={"round_id":1,"candidate_id":"child"}
    present={key:{"data":item,"source_snapshot_sha256":digest(item)}}
    def request(ev):
        return {"request":ci.final_request(ev,[],{"model":"m","max_output_tokens":6000},report)}
    case={"fixed_history":{"tool":"history","round_id":1,"row_id":None},"validator_report":report,
          "arms":{"OFF":request({}),"ON":request(present)},"added":[key]}
    comparison.verify_pair(case,"history","m")
    case["arms"]["ON"]=request(present|{"context:unrelated":{}})
    with pytest.raises(ValueError,match="contrast"):
        comparison.verify_pair(case,"history","m")
    case["arms"]["ON"]=request(present)
    case["arms"]["OFF"]["request"]["temperature"]=0.3
    with pytest.raises(ValueError,match="wire"):
        comparison.verify_pair(case,"history","m")


def test_current_distinct_measured_edits_can_share_an_outcome(store):
    from experiment_memory.critic_cases import current_cases
    store.db.execute("INSERT INTO rounds VALUES (2,'{}','completed','','',NULL)")
    rows=store.payload(2,"screening")
    rows.append({"candidate_id":"methyl","eligible":True,"canonical_smiles":"Cc1ccccc1",
                 "proposal":{"parent_id":"parent"}})
    store.set_stage(2,"screening","completed",rows)
    visible=[]
    for i,p in enumerate(rows,1):
        cid=p["candidate_id"]; smi=p["canonical_smiles"]
        attempt(store,2,cid,smi,-9)
        visible.append({"row_id":f"proposal_{i:04}","role":"candidate","molecule_id":cid,
                        "smiles":smi,"metrics":{"docking_score":-9}})
    report={"round_id":2,"input_snapshot":{"round_status":"completed"},"molecules":visible}
    cases=current_cases(store.db,report,COMPONENTS)
    assert {r["edit"]["label"] for r in cases.values()}=={"terminal_F_addition","terminal_methyl_addition"}
    assert all(r["parent_minus_child_dock"]==-1 for r in cases.values())
    assert len(historical_cases(store.db,2,before_round=3,components=COMPONENTS))==1


def test_grounding_comparison_rejects_confound_and_wrong_delta(store):
    from workflow_controller import critic, critic_investigation as ci
    from workflow_controller.state import digest
    attempt(store,2,"child","Fc1ccccc1",-9)
    row = case(store)
    del row["comparison"]
    # Synthetic frozen request with a scored candidate and explicit chemical parent.
    from experiment_memory.critic_cases import CURRENT_PREFIX
    key = CURRENT_PREFIX + "child:2"
    scored = {"row_id":"proposal_0001", "role":"candidate", "molecule_id":"child",
              "metrics":{"docking_score":-9}}
    row["scorecard_evidence_id"] = "molecule:proposal_0001"
    report = {"round_id":2, "molecules":[scored]}
    def legacy_request():
        evidence = {row["scorecard_evidence_id"]:scored, key:{"data":row,"source_snapshot_sha256":digest(row)}}
        req = ci.final_request(evidence, [], {"model":"m","max_output_tokens":6000}, report)
        req["messages"][0]["content"] = req["messages"][0]["content"].removesuffix(critic.GROUNDING_RULES)
        return req
    control = legacy_request()
    treated = comparison.grounding_request(control, report, "m")
    pair = {"arms":{"ON":{"request":treated},"OFF":{"request":control}}, "validator_report":report,
            "fixed_history":{"tool":"history","round_id":1,"row_id":None}}
    comparison.verify_pair(pair,"grounding","m")
    assert set(json.loads(treated["messages"][1]["content"])["evidence"]) == {row["scorecard_evidence_id"], key}
    treated["temperature"] = 0.2
    with pytest.raises(ValueError,match="treatment"):
        comparison.verify_pair(pair,"grounding","m")
    row["parent_minus_child_dock"] = 1
    with pytest.raises(ValueError,match="difference"):
        comparison.grounding_request(legacy_request(), report, "m")
