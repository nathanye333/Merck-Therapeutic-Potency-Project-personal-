#!/usr/bin/env python3
"""Reconstruct ONLY saved historical data; never call any model or docking engine.

Usage from repository root:
  PYTHONPATH=src:. python scripts/replay_week9_planner_memory.py ARCHIVE_ROOT OUTPUT
Run this same script against the baseline and patched source trees separately.
ARCHIVE_ROOT is the extracted Week8_Integrated_Research folder. The archived DB
is absent: the temporary ledger below is explicitly an artifact reconstruction.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

from workflow_controller.state import ExperimentStore
from experiment_memory.planner_integration import attach_memory_to_planner_request
from strategy_planner.schemas import PlannerRequest, PlannerResponse
from strategy_planner.soft_llm import build_soft_llm_messages, SOFT_SYSTEM_PROMPT


def main():
    archive, output = map(lambda x: Path(x).resolve(), sys.argv[1:])
    output.mkdir(parents=True, exist_ok=True)
    live = archive / 'evidence/memory/live_run'
    provenance = {}

    def read(path):
        provenance[str(path.relative_to(archive))] = hashlib.sha256(path.read_bytes()).hexdigest()
        return json.loads(path.read_text())

    def write(name, value):
        (output/name).write_text(json.dumps(value, indent=2)+'\n')

    with tempfile.TemporaryDirectory() as temporary:
        run_dir=Path(temporary)
        store=ExperimentStore(run_dir/'state.sqlite')
        outcomes=archive/'reports/memory/refinements/R3_prepared/corrected_memory/edit_outcomes.jsonl'
        shutil.copyfile(outcomes,run_dir/'edit_outcomes.jsonl')
        provenance[str(outcomes.relative_to(archive))]=hashlib.sha256(outcomes.read_bytes()).hexdigest()
        # No round 3 candidate results are needed or imported for an R3 prompt.
        for rid in (1,2):
            folder=live/f'round_{rid:03d}'
            candidates=read(folder/'candidates.json')
            store.set_stage(rid,'screening','completed',candidates)
            plan=read(folder/'round_spec.json')
            plan['_planner_request']=read(folder/'planner_request.json')
            store.set_stage(rid,'planning','completed',plan)
            responses=[read(p) for p in sorted((folder/'generation').glob('*/designer_response.json'))]
            store.set_stage(rid,'generation','completed',{'designer_responses':responses})
            for row in candidates:
                cid=row.get('candidate_id')
                if cid and row.get('canonical_smiles'):
                    store.add_molecule(rid,row)
                status=row.get('prediction_status')
                if cid and status and status!='not_requested':
                    store.set_stage(rid,f'prediction:{cid}',status,row.get('prediction'))
                dock=row.get('docking')
                if isinstance(dock,dict):
                    # Preserve score, status, SMILES and provenance verbatim.
                    store.db.execute('INSERT OR REPLACE INTO attempts VALUES (?,?,?,?,?)',
                        (f'{rid}:{cid}',rid,cid,dock['status'],json.dumps(dock)))
        store.db.commit()
        store.db.execute('PRAGMA query_only=ON')
        summary=[]
        for rid in (1,2,3):
            folder=live/f'round_{rid:03d}'
            request_path=(archive/'evidence/memory/matched_R3/planner_request_corrected.json'
                          if rid==3 else folder/'planner_request.json')
            request=PlannerRequest.model_validate(read(request_path))
            # Rebuild Memory from historical rows, retaining the saved Planner inputs.
            request=request.model_copy(update={'optional_trajectory_hint':None})
            request=attach_memory_to_planner_request(request,store,before_round=rid,enabled=True,run_dir=run_dir)
            draft=PlannerResponse.model_validate(read(folder/'round_spec.json'))
            original_path=(archive/'evidence/memory/matched_R3/messages_B_ON.json'
                           if rid==3 else folder/'planning/attempt_01/request.json')
            original=read(original_path)
            original=original.get('messages') if isinstance(original,dict) else original
            # Use the exact archived pre-overlay rule hint, not a generated strategy.
            user=original[1]['content']
            hint_text=user.split('Rules stance hint (optional):\n',1)[1].split('\n\n',1)[0]
            draft=draft.model_copy(update={'meta':{'strategy_decision':json.loads(hint_text)}})
            messages=build_soft_llm_messages(request,draft)
            write(f'R{rid}_messages.json',messages)
            write(f'R{rid}_original_messages.json',original)
            write(f'R{rid}_request.json',request.model_dump(mode='json'))
            text=messages[1]['content']
            start=text.find('Candidate evaluation examples')
            section=text[start:text.rfind('Return soft-knob JSON only.')].rstrip() if start>=0 else '(No candidate memory before round 1.)'
            (output/f'R{rid}_memory.txt').write_text(section+'\n')
            # Read actual outputs only; do not generate a new answer.
            response_path=(folder/'planning/attempt_02/response.json' if rid==3
                           else folder/'planning/attempt_01/response.json')
            response=read(response_path)
            content=response['choices'][0]['message']['content']
            (output/f'R{rid}_historical_output.txt').write_text(content+'\n')
            hint=request.optional_trajectory_hint
            summary.append({'round':rid,'user_message_chars':len(text),'memory_section_chars':len(section),
                'note_chars':len(hint.note or '') if hint else 0,
                'structure_chars':len(getattr(hint,'structure_observations',None) or '') if hint else 0,
                'original_messages_equal':messages==original,
                'historical_output_source':str(response_path.relative_to(archive))})
        store.close()
    (output/'soft_system_prompt.txt').write_text(SOFT_SYSTEM_PROMPT)
    write('summary.json',summary)
    write('input_sha256.json',provenance)
    print(json.dumps(summary,indent=2))


if __name__=='__main__':
    main()
