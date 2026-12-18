from contextlib import closing
from dataclasses import replace
import json

import pytest

from workflow_controller.contracts import RoundConfig
from workflow_controller.state import ExperimentStore


def signatures(limit):
    return {'generator': {'backend': 'team', 'planner': {'max_rounds': limit, 'use_previous_critic': True}},
            'docking': {'seed': 42}, 'chemistry': {'max_mw': 500}}


def test_extension_preserves_original_and_records_effective_round(tmp_path):
    with closing(ExperimentStore(tmp_path/'state.sqlite')) as store:
        config = RoundConfig('extension')
        store.initialize(config, signatures(3))
        original = store.db.execute('SELECT manifest FROM run').fetchone()[0]
        store.initialize(replace(config, round_id=2), signatures(3))
        rounds = store.db.execute('SELECT * FROM rounds ORDER BY id').fetchall()
        store.initialize(replace(config, round_id=3), signatures(5))
        assert store.db.execute('SELECT manifest FROM run').fetchone()[0] == original
        assert store.db.execute('SELECT * FROM rounds WHERE id<3 ORDER BY id').fetchall() == rounds
        extension = dict(store.db.execute('SELECT * FROM run_round_limit_extensions').fetchone())
        assert extension['first_round'] == 3 and extension['previous_manifest'] == original
        assert json.loads(extension['manifest'])['components']['generator']['planner']['max_rounds'] == 5
        store.initialize(replace(config, round_id=4), signatures(5))
        store.initialize(config, signatures(3))
        assert store.db.execute('SELECT count(*) FROM run_round_limit_extensions').fetchone()[0] == 1
        store.initialize(replace(config, round_id=5), signatures(8))
        assert store.db.execute('SELECT count(*) FROM run_round_limit_extensions').fetchone()[0] == 2


@pytest.mark.parametrize('fault', ['decrease', 'science', 'feedback', 'same_round', 'below_round', 'budget'])
def test_extension_never_allows_other_changes_or_rewrites_history(tmp_path, fault):
    with closing(ExperimentStore(tmp_path/'state.sqlite')) as store:
        config = RoundConfig('extension')
        store.initialize(config, signatures(3))
        requested = replace(config, round_id=2)
        sigs = signatures(5)
        if fault == 'decrease': sigs = signatures(2)
        if fault == 'science': sigs['docking']['seed'] = 43
        if fault == 'feedback': sigs['generator']['planner']['use_previous_critic'] = False
        if fault == 'same_round': requested = config
        if fault == 'below_round': requested = replace(config, round_id=6)
        if fault == 'budget': requested = replace(requested, docking_budget=30)
        with pytest.raises(ValueError, match='component version changed'):
            store.initialize(requested, sigs)
        assert store.db.execute('SELECT count(*) FROM run_round_limit_extensions').fetchone()[0] == 0
        assert store.db.execute('SELECT count(*) FROM rounds').fetchone()[0] == 1


def test_new_round_cannot_revert_to_original_limit_after_extension(tmp_path):
    with closing(ExperimentStore(tmp_path/'state.sqlite')) as store:
        config = RoundConfig('extension')
        store.initialize(config, signatures(3))
        store.initialize(replace(config, round_id=2), signatures(5))
        with pytest.raises(ValueError, match='component version changed'):
            store.initialize(replace(config, round_id=3), signatures(3))
