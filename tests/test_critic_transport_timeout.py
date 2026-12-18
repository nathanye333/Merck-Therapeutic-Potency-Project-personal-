from unittest.mock import patch

import pytest

from tests.test_critic_isolation import source
from tests.test_critic_investigation import Scripted
from workflow_controller import critic_investigation as ci, critic_tools as ct


@pytest.mark.parametrize('timeout', [29, 1801, 600.0, True])
def test_invalid_critic_timeout_rejected(timeout):
    with pytest.raises(ValueError, match='critic_timeout_seconds'):
        ct.settings({'critic_timeout_seconds': timeout})


def test_default_timeout_unchanged():
    assert ct.settings({})['critic_timeout_seconds'] == 180


def test_critic_and_auditor_use_separate_timeouts_without_sdk_retries(source):
    store, report, _, directory = source
    cfg = ct.settings({'max_hops': 1, 'critic_timeout_seconds': 600, 'audit_timeout_seconds': 300})
    client = Scripted(report)
    with patch('workflow_controller.critic_investigation.read_api_key', return_value='offline-fixture-key'), \
         patch('openai.OpenAI', return_value=client) as constructor:
        result = ci.run(store.db, report, directory, config=cfg, critic_settings={'model':'fixture', 'max_output_tokens':4000})
    assert result['status'] == 'completed'
    assert result['audit_status'] == 'completed'
    assert [c.kwargs['timeout'] for c in constructor.call_args_list] == [600, 600, 300]
    assert all(c.kwargs['max_retries'] == 0 for c in constructor.call_args_list)
