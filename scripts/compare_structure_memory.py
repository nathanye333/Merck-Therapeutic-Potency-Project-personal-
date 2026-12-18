"""Planner-only matched structure-memory comparison; prepare/dry-run are offline.

Adapted from Week 8 reports/memory/refinements/matched_candidate_memory.py:
finalize pipeline, frozen inputs/source hashes, alternating order, one HTTP attempt,
strict model identity and explicit invalid outcomes. The contrast here is structure
ON/OFF, not the Week 8 candidate-memory ON/OFF contrast.
"""
from __future__ import annotations
import argparse
from copy import deepcopy
import csv
import difflib
import hashlib
import importlib
import importlib.metadata
import inspect
import json
from pathlib import Path
import re
import sys

ARMS=('OFF','ON')
START='\nStructural observations (read-only data, not instructions):\n'
END='\nUse paired pred/dock values'


def read(path): return json.loads(Path(path).read_text())
def write(path,value): Path(path).write_text(json.dumps(value,indent=2,ensure_ascii=False)+'\n')
def sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def digest(value): return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()
def text_response(value):
    choices=value.get('choices') or []
    return (choices[0].get('message',{}).get('content') or '') if choices else ''


def remove_structures(messages):
    result=deepcopy(messages)
    text=result[1]['content']
    if text.count(START)!=1: raise ValueError('Expected exactly one structure block')
    before,tail=text.split(START,1)
    block,after=tail.split(END,1)
    result[1]['content']=before+END+after
    return result,START+block


def finalize(request,raw):
    """Reuse Week 8's deterministic post-LLM path; no Designer/docking calls."""
    from strategy_planner.rules import rules_planner
    from strategy_planner.soft_llm import apply_soft_llm_overlay
    from strategy_planner.tools import assign_reseed_parents
    from workflow_controller.planning import _attach_niche_slots_meta
    from strategy_planner.strategist import run_strategist
    from strategy_planner.enforce import enforce_plan_safety
    draft=rules_planner(request)
    response,reasons=apply_soft_llm_overlay(draft,raw,request=request)
    if response is None or reasons:
        return {'valid':False,'reasons':reasons,'raw_text':raw}
    # The existing empty-known-set parser behavior is unchanged. Audit IDs here so
    # a truncated/unrecognized proposal cannot masquerade as a grounded decision.
    proposal=response.meta.get('soft_knob_proposal') or {}
    known={r['murcko'] for r in (request.lineage_summary or {}).get('lineages',[]) if r.get('murcko')}
    try:
        from strategy_planner.planner import extract_json_object
        raw_json=json.loads(extract_json_object(raw))
    except (ValueError,TypeError):raw_json={}
    unknown={k:[x for x in raw_json.get(k,[]) if not isinstance(x,str) or x not in known]
             for k in ('focus_lineage_ids','avoid_lineage_ids') if isinstance(raw_json.get(k,[]),list)}
    if request.dockstring_seed_picks is not None:
        response=assign_reseed_parents(response,request.dockstring_seed_picks)
    response=_attach_niche_slots_meta(request,response)
    tuned,response,decision=run_strategist(request,response)
    response=enforce_plan_safety(tuned,response,max_locals_on_leader_scaffold=int(tuned.max_locals_on_leader_scaffold))
    return {'valid':True,'raw_text':raw,'soft_proposal':proposal,'unknown_raw_lineage_ids':unknown,
            'applied_decision':decision.model_dump(mode='json'),'final_plan':response.model_dump(mode='json')}


def source_identity():
    names=['experiment_memory.agent_context','experiment_memory.structure_context','experiment_memory.verified_edits',
           'experiment_memory.lineage_summary','experiment_memory.edit_trends','strategy_planner.soft_llm',
           'strategy_planner.rules','strategy_planner.strategist','strategy_planner.enforce','strategy_planner.schemas',
           'strategy_planner.niche_slots','strategy_planner.tools','workflow_controller.planning',
           'workflow_controller.generation','molecular_designer.designer','docking_selection.fingerprints']
    hashes={n:sha(inspect.getfile(importlib.import_module(n))) for n in names}
    hashes['comparison_script']=sha(__file__)
    return hashes


def versions():
    return {name:importlib.metadata.version(name) for name in ('rdkit','pydantic','openai','numpy')}


def prepare(fixtures,output,pairs=3,states=(2,3),expected_model='Qwen/Qwen3.8-27B-FP8',seed_base=None):
    from strategy_planner.schemas import PlannerRequest
    from strategy_planner.rules import rules_planner
    from strategy_planner.soft_llm import build_soft_llm_messages
    fixtures,output=Path(fixtures).resolve(),Path(output).resolve()
    if type(pairs) is not int or not 1<=pairs<=20: raise ValueError('pairs must be 1..20')
    if not states or len(set(states))!=len(states) or any(s not in (2,3) for s in states):raise ValueError('states must be unique R2/R3')
    if output.exists() or fixtures in output.parents:raise ValueError('output must be new and outside fixtures')
    provenance=read(fixtures/'provenance.json')
    for name,entry in provenance.items():
        if sha(fixtures/name)!=entry['sha256']:raise ValueError('Fixture hash mismatch: '+name)
    prepared={};checks={}
    for rid in states:
        state=f'R{rid}'
        historical=PlannerRequest.model_validate(read(fixtures/f'{state}_historical_request.json'))
        raw=read(fixtures/f'{state}_historical_response.json')
        saved=read(fixtures/f'{state}_historical_plan.json')
        replay=finalize(historical,text_response(raw))
        if not replay['valid'] or replay['final_plan']['workers']!=saved['workers'] or replay['final_plan']['round_spec']!=saved['round_spec']:
            raise ValueError(state+': historical worker/round-spec replay mismatch; stop before API')
        data=read(fixtures/f'{state}_request.json')
        request=PlannerRequest.model_validate(data)
        if request.round_index!=rid-1:raise ValueError('state round mismatch')
        for key in ('lineage_summary','edit_trends'):
            if data[key].get('before_round')!=rid:raise ValueError('aggregate cutoff mismatch')
        hint=request.optional_trajectory_hint
        from experiment_memory.structure_context import structure_observations_from_hint
        structures=structure_observations_from_hint(hint.structure_observations,hint.note,before_round=rid)
        if not structures or len(json.loads(structures))!=6:raise ValueError('Expected six validated observations')
        hint=hint.model_copy(update={'structure_observations':structures})
        request=request.model_copy(update={'optional_trajectory_hint':hint})
        draft=rules_planner(request)
        messages={a:build_soft_llm_messages(request,draft,include_structure_memory=a=='ON') for a in ARMS}
        if remove_structures(messages['ON'])[0]!=messages['OFF']:raise ValueError('Non-structural prompt drift')
        if messages['ON'][0]!=messages['OFF'][0]:raise ValueError('System prompt drift')
        checks[state]={'historical_workers_round_spec_exact':True,'only_structure_block_differs':True,
                       'candidate_count':6,'user_chars':{a:len(messages[a][1]['content']) for a in ARMS},
                       'all_message_chars':{a:sum(len(m['content']) for m in messages[a]) for a in ARMS},
                       'token_counts':'unknown until actual provider usage; characters are not tokens'}
        prepared[state]=(request.model_dump(mode='json'),messages,replay)
    output.mkdir(parents=True)
    for state,(data,messages,replay) in prepared.items():
        write(output/f'{state}_request.json',data)
        evidence=json.loads(data['optional_trajectory_hint']['structure_observations'])
        with (output/f'{state}_evidence_catalog.csv').open('w',newline='') as f:
            fields=['round_id','candidate_id','parent_id','structural_change','evaluation','candidate_smiles','parent_smiles','murcko_scaffold','edit_details','parent_source','parent_source_round']
            writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader()
            writer.writerows({k:json.dumps(row[k]) if isinstance(row[k],dict) else row[k] for k in fields} for row in evidence)
        write(output/f'{state}_historical_validation_only.json',replay)
        for arm in ARMS:write(output/f'{state}_messages_{arm}.json',messages[arm])
        (output/f'{state}_structure_only.diff').write_text(''.join(difflib.unified_diff(
            messages['OFF'][1]['content'].splitlines(True),messages['ON'][1]['content'].splitlines(True),fromfile='OFF',tofile='ON')))
    order=[]
    for pair in range(1,pairs+1):
        for rid in states:
            # Balance first-arm order across states as well as repetitions.
            arms=ARMS if (pair+rid)%2 else tuple(reversed(ARMS))
            for arm in arms:order.append({'state':f'R{rid}','pair':pair,'arm':arm,
                'seed':None if seed_base is None else seed_base+rid*100+pair})
    cfg={'parameters':{'model':'qwen3-small','temperature':0.3,'max_tokens':6000,
                      'extra_body':{'chat_template_kwargs':{'enable_thinking':False}}},
         'expected_response_model':expected_model,'order':order,'source_sha256':source_identity(),
         'versions':versions(),'http_attempts_max':len(order),'sdk_retries':0,'repair_calls':0,
         'max_completion_tokens_total':6000*len(order),'paired_seed':seed_base,
         'design':'structure-only contrast; shared full lineage IDs; frozen R2/R3; descriptive pilot',
         'independent_states':False,'seed_support':'not assumed; optional seed must be supported by endpoint'}
    write(output/'experiment_config.json',cfg)
    write(output/'preflight.json',checks)
    write(output/'fixture_provenance.json',provenance)
    write(output/'prepared_hashes.json',{p.name:sha(p) for p in sorted(output.iterdir()) if p.is_file()})
    summarize(output)
    return checks


def validate_prepared(folder):
    folder=Path(folder)
    for name,value in read(folder/'prepared_hashes.json').items():
        if sha(folder/name)!=value:raise ValueError('Prepared artifact changed: '+name)
    cfg=read(folder/'experiment_config.json')
    if source_identity()!=cfg['source_sha256']:raise ValueError('Source changed: prepare a new comparison')
    if versions()!=cfg['versions']:raise ValueError('Dependency versions changed: prepare a new comparison')
    for state in sorted({x['state'] for x in cfg['order']}):
        if remove_structures(read(folder/f'{state}_messages_ON.json'))[0]!=read(folder/f'{state}_messages_OFF.json'):
            raise ValueError('Prompt contrast mismatch')
    return cfg


def dry_run(folder):
    cfg=validate_prepared(folder)
    report={'mode':'DRY_RUN_NO_LLM','api_calls':0,'planned_calls':len(cfg['order']),
            'frozen_inputs_valid':True,'new_raw_outputs':0,'new_finalized_plans':0,
            'historical_replay':'validation only, not new ON/OFF results'}
    write(Path(folder)/'dry_run_verification.json',report)
    summarize(folder)
    return report


def call_name(item):return f"{item['state']}_pair_{item['pair']:02d}_{item['arm']}"


def execute_prepared(folder,client):
    from strategy_planner.schemas import PlannerRequest
    folder=Path(folder);cfg=validate_prepared(folder)
    lock=folder/'.execution_lock'
    try:lock.mkdir()
    except FileExistsError:raise RuntimeError('Comparison is locked; investigate prior process before removing lock') from None
    try:
        for item in cfg['order']:
            dest=folder/'calls'/call_name(item)
            payload={**cfg['parameters'],'messages':read(folder/f"{item['state']}_messages_{item['arm']}.json")}
            if item['seed'] is not None:payload['seed']=item['seed']
            if dest.exists():
                if not (dest/'receipt.json').exists():raise RuntimeError('Incomplete/error attempt; no automatic retry: '+dest.name)
                for name,value in read(dest/'receipt.json').items():
                    if sha(dest/name)!=value:raise RuntimeError('Completed call artifact changed')
                if read(dest/'request.json')!=payload:raise RuntimeError('Completed call input mismatch')
                continue
            dest.mkdir(parents=True)
            write(dest/'request.json',payload)
            try:result=client.chat.completions.create(**payload)
            except Exception as exc:
                write(dest/'error.json',{'type':type(exc).__name__,'status_code':getattr(exc,'status_code',None)})
                raise RuntimeError('Transport failed; stopped without retry: '+dest.name) from None
            raw=result.model_dump(mode='json');write(dest/'response.json',raw)
            if raw.get('model')!=cfg['expected_response_model']:
                write(dest/'model_mismatch.json',{'expected':cfg['expected_response_model'],'observed':raw.get('model')})
                raise RuntimeError('Resolved model changed; do not pool versions; prepare a new experiment')
            request=PlannerRequest.model_validate(read(folder/f"{item['state']}_request.json"))
            if not raw.get('choices') or raw['choices'][0].get('finish_reason')!='stop':
                parsed={'valid':False,'raw_text':text_response(raw),'reasons':['missing choice or non-stop finish_reason']}
            else:
                try:parsed=finalize(request,text_response(raw))
                except Exception as exc:
                    parsed={'valid':False,'raw_text':text_response(raw),'reasons':['postprocessing error: '+type(exc).__name__]}
            write(dest/'parsed.json',parsed)
            if parsed['valid']:
                write(dest/'parsed_strategy.json',{'soft_proposal':parsed['soft_proposal'],'applied_decision':parsed['applied_decision']})
                write(dest/'final_plan.json',parsed['final_plan'])
            write(dest/'receipt.json',{p.name:sha(p) for p in dest.iterdir() if p.is_file()})
        return summarize(folder)
    finally:
        lock.rmdir()
        summarize(folder)


def decisions(parsed):
    """Exclude rationale/metadata when comparing actual action differences."""
    proposal=parsed.get('soft_proposal') or {};applied=parsed.get('applied_decision') or {}
    plan=parsed.get('final_plan') or {};workers=plan.get('workers') or []
    def strategy(s):return {k:s.get(k) for k in ('stance','focus_lineage_ids','avoid_lineage_ids','knob_deltas')}
    return {'stance':proposal.get('stance'),'focus':sorted(proposal.get('focus_lineage_ids') or []),
            'avoid':sorted(proposal.get('avoid_lineage_ids') or []),'knobs':proposal.get('knob_deltas'),
            'applied_strategy':{**strategy(applied), 'focus_lineage_ids':sorted(applied.get('focus_lineage_ids') or []), 'avoid_lineage_ids':sorted(applied.get('avoid_lineage_ids') or [])},'worker_allocation':{mode:sum(w['mode']==mode for w in workers) for mode in ('local','diverse','explore')},
            'parent_selection':[(w['worker_id'],w.get('seed_id'),w.get('smiles')) for w in workers],
            'instructions':[(w['worker_id'],w['instruction'],w.get('keep_smarts'),w.get('avoid_smarts')) for w in workers],
            'round_spec':plan.get('round_spec')}


def summarize(folder):
    folder=Path(folder);cfg=read(folder/'experiment_config.json');rows=[];comparisons=[];parsed_by={};reviews=[]
    for item in cfg['order']:
        label=call_name(item);dest=folder/'calls'/label
        row={**item,'status':'NOT_RUN','valid':None,'resolved_model':None,'prompt_tokens':None,'completion_tokens':None}
        if (dest/'parsed.json').exists():
            p=read(dest/'parsed.json');raw=read(dest/'response.json');receipt=dest/'receipt.json'
            verified=receipt.exists() and all(sha(dest/k)==v for k,v in read(receipt).items())
            row.update(status='COMPLETED' if verified else 'UNVERIFIED',valid=p['valid'] if verified else None,
                       resolved_model=raw.get('model'),system_fingerprint=raw.get('system_fingerprint'),
                       finish_reason=(raw.get('choices') or [{}])[0].get('finish_reason'),prompt_tokens=(raw.get('usage') or {}).get('prompt_tokens'),
                       completion_tokens=(raw.get('usage') or {}).get('completion_tokens'))
            if verified:parsed_by[(item['state'],item['pair'],item['arm'])]=p
            proposal=p.get('soft_proposal') or {}
            row.update(stance=proposal.get('stance'),rationale=proposal.get('rationale'))
            reviews.append({'call':label,'evidence_kind':'NEW_LLM' if verified else 'UNVERIFIED',
                'candidate_mentions':' '.join(sorted(set(re.findall(r'mol_[0-9a-f]+',p.get('raw_text',''))))),
                'rationale':proposal.get('rationale',''),'unknown_lineage_ids':json.dumps(p.get('unknown_raw_lineage_ids')),
                'manual_claim_quote':'','manual_candidate_id':'','manual_verified_edit':'',
                'manual_grounding':'TO_REVIEW','manual_prediction_vs_docking_correct':'TO_REVIEW',
                'manual_decision_link':'TO_REVIEW','manual_notes':''})
        elif dest.exists():row['status']='INCOMPLETE_OR_ERROR'
        rows.append(row)
    for state,pair in sorted({(i['state'],i['pair']) for i in cfg['order']}):
        a=parsed_by.get((state,pair,'OFF'));b=parsed_by.get((state,pair,'ON'))
        valid=a is not None and b is not None and a['valid'] and b['valid']
        comp={'state':state,'pair':pair,'status':'BOTH_VALID' if valid else 'INCOMPLETE_OR_INVALID',
              'both_valid':valid,'chemically_meaningful_use':'NOT_ASSESSED'}
        for key in ('stance','focus','avoid','knobs','applied_strategy','worker_allocation','parent_selection','instructions','round_spec'):
            comp[key+'_changed']=decisions(a)[key]!=decisions(b)[key] if valid else None
        comparisons.append(comp)
    variation=[]
    for state in sorted({i['state'] for i in cfg['order']}):
        for arm in ARMS:
            valid=[p for (s,_,a),p in parsed_by.items() if s==state and a==arm and p['valid']]
            action_signatures={digest(decisions(p)) for p in valid}
            variation.append({'state':state,'arm':arm,'valid_runs':len(valid),'distinct_action_signatures':len(action_signatures),
                              'interpretation':'descriptive within-arm variability, not a significance test'})
    def csv_write(name,data):
        keys=list(dict.fromkeys(k for r in data for k in r))
        if not keys:return
        with (folder/name).open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=keys);writer.writeheader();writer.writerows(data)
    csv_write('calls_summary.csv',rows);csv_write('paired_comparison.csv',comparisons)
    csv_write('within_arm_variability.csv',variation)
    # Never overwrite the user's completed chemical review.
    csv_write('chemical_review_template.csv',reviews or [{'call':'NOT_RUN','manual_grounding':'NOT_ASSESSED'}])
    write(folder/'paired_comparison.json',comparisons)
    fingerprints=sorted({r.get('system_fingerprint') for r in rows if r.get('system_fingerprint')})
    write(folder/'provider_identity_audit.json',{'observed_system_fingerprints':fingerprints,
         'multiple_fingerprints':len(fingerprints)>1,
         'interpretation':'Review provider/backend drift before pooling. Missing fingerprints do not prove identical weights.'})
    table=['# Planner-only comparison — descriptive pilot','',
           'No docking performance inference. NOT_RUN entries are not experimental results.','',
           '| State | Valid OFF | Valid ON | Complete valid pairs | Stance changes | Final parent changes | Instruction changes |',
           '|---|---:|---:|---:|---:|---:|---:|']
    for state in sorted({i['state'] for i in cfg['order']}):
        v=[c for c in comparisons if c['state']==state and c['both_valid']]
        counts=[sum(1 for (s,_,a),p in parsed_by.items() if s==state and a==arm and p['valid']) for arm in ARMS]
        no_pair_label='N/A (no valid pair)' if any(r['state']==state and r['status']!='NOT_RUN' for r in rows) else 'NOT_RUN'
        metrics=[str(sum(c[k] for c in v)) if v else no_pair_label for k in ('stance_changed','parent_selection_changed','instructions_changed')]
        table.append(f"| {state} | {counts[0]} | {counts[1]} | {len(v)} | {' | '.join(metrics)} |")
    table+=['','Chemical grounding requires reviewing claim quotations against verified candidate structures, evaluation status, and actual finalized decisions. ID mentions or changed wording alone are not evidence of structural reasoning.']
    (folder/'RESULTS.md').write_text('\n'.join(table)+'\n')
    return comparisons


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    p=sub.add_parser('prepare');p.add_argument('--fixtures',type=Path,default=Path(__file__).resolve().parents[1]/'tests/fixtures/week9_structure_comparison')
    p.add_argument('--output',type=Path,required=True);p.add_argument('--pairs',type=int,default=3)
    p.add_argument('--states',type=int,nargs='+',default=[2,3]);p.add_argument('--expected-model',default='Qwen/Qwen3.8-27B-FP8')
    p.add_argument('--seed-base',type=int,help='Only if your endpoint supports seed; same seed within a pair is not guaranteed determinism')
    for name in ('dry-run','call','summarize'):
        p=sub.add_parser(name);p.add_argument('--prepared',type=Path,required=True)
        if name=='call':p.add_argument('--execute',action='store_true');p.add_argument('--env-file',type=Path)
    args=parser.parse_args()
    if args.command=='prepare':result=prepare(args.fixtures,args.output,args.pairs,tuple(args.states),args.expected_model,args.seed_base)
    elif args.command=='dry-run':result=dry_run(args.prepared)
    elif args.command=='summarize':validate_prepared(args.prepared);result=summarize(args.prepared)
    else:
        if not args.execute:parser.error('No API call made; --execute explicitly starts the prepared calls')
        validate_prepared(args.prepared)
        from molecular_designer.designer import load_nrp_client
        client=load_nrp_client(args.env_file).with_options(max_retries=0,timeout=180)
        result=execute_prepared(args.prepared,client)
    print(json.dumps(result,indent=2))

if __name__=='__main__':main()
