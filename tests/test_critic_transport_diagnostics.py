"""Offline transport failures: useful recorded facts without provider secrets or retries."""
import errno
import json
import socket
import ssl

import httpcore
import httpx
import openai
import pytest

from tests.test_evaluation import populated
from tests.test_critic_investigation import Scripted, execute, hop, report_for
from workflow_controller import critic_diagnostics as diagnostics, critic_trace
from workflow_controller.evaluation import ensure_schema
from workflow_controller.state import encode


SECRET = 'DO_NOT_PERSIST_PROVIDER_SECRET'


def connection_error(cause):
    req = httpx.Request('POST', 'https://diagnostic.invalid/' + SECRET,
                        headers={'Authorization': 'Bearer ' + SECRET}, content=SECRET)
    exc = openai.APIConnectionError(message=SECRET, request=req)
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize('cause,category', [
    (socket.gaierror(socket.EAI_NONAME, SECRET), 'dns_error'),
    (ssl.SSLCertVerificationError(1, SECRET), 'tls_certificate_error'),
    (ssl.SSLError(1, SECRET), 'tls_error'),
    (ConnectionResetError(errno.ECONNRESET, SECRET, SECRET), 'connection_reset'),
    (ConnectionRefusedError(errno.ECONNREFUSED, SECRET), 'connection_refused'),
    (BrokenPipeError(errno.EPIPE, SECRET), 'broken_pipe'),
    (httpx.RemoteProtocolError(SECRET), 'remote_protocol_error'),
    (httpx.LocalProtocolError(SECRET), 'local_protocol_error'),
    (httpx.ConnectTimeout(SECRET), 'connect_timeout'),
    (httpx.ReadTimeout(SECRET), 'read_timeout'),
    (httpx.WriteTimeout(SECRET), 'write_timeout'),
    (httpx.PoolTimeout(SECRET), 'pool_timeout'),
    (httpx.ProxyError(SECRET), 'proxy_error'),
    (httpx.ConnectError(SECRET), 'connect_error'),
    (RuntimeError(SECRET), 'unknown'),
])
def test_failure_category_comes_from_types_not_exception_prose(cause, category):
    code, summary, details = diagnostics.describe(connection_error(cause), provider=True)
    assert code == 'request_error' and 'No automatic retry' in summary
    assert details['failure_category'] == category
    assert details['exception_chain'][0] == {'type': 'openai.APIConnectionError', 'relation': 'raised'}
    assert details['exception_chain'][1]['relation'] == 'cause'
    assert SECRET not in encode((code, summary, details))


@pytest.mark.parametrize('status', [401, 403, 429, 500, 503])
def test_http_errors_keep_only_numeric_status(status):
    req = httpx.Request('POST', 'https://diagnostic.invalid/' + SECRET)
    response = httpx.Response(status, request=req, headers={'x-request-id': SECRET}, text=SECRET)
    exc = openai.APIStatusError(SECRET, response=response, body={'secret': SECRET})
    code, summary, details = diagnostics.describe(exc, provider=True)
    assert details['http_status'] == status and details['failure_category'] == 'http_error'
    assert f'HTTP {status}' in summary and SECRET not in encode((code, summary, details))


def test_specific_timeout_phase_survives_nested_generic_timeout():
    exc = httpx.ReadTimeout(SECRET)
    exc.__cause__ = httpcore.ReadTimeout(SECRET)
    exc.__cause__.__cause__ = TimeoutError(errno.ETIMEDOUT, SECRET)
    details = diagnostics.provider_details(connection_error(exc))
    assert details['failure_category'] == 'read_timeout'
    assert details['os_errno'] == errno.ETIMEDOUT
    assert details['cause_type'] == 'builtins.TimeoutError'


def test_context_explicit_cause_cycles_and_depth_limits():
    outer = connection_error(httpx.ConnectError(SECRET))
    outer.__context__ = httpx.ReadTimeout(SECRET)  # Explicit cause takes precedence.
    outer.__cause__.__context__ = socket.gaierror(socket.EAI_NONAME, SECRET)
    details = diagnostics.provider_details(outer)
    assert details['failure_category'] == 'dns_error'
    assert [x['relation'] for x in details['exception_chain']] == ['raised', 'cause', 'context']
    outer.__cause__.__suppress_context__ = True
    assert diagnostics.provider_details(outer)['failure_category'] == 'connect_error'
    outer.__cause__.__cause__ = outer
    assert diagnostics.provider_details(outer)['chain_end'] == 'cycle'
    for _ in range(20):
        outer = connection_error(outer)
    details = diagnostics.provider_details(outer)
    assert details['chain_end'] == 'depth_limit'
    assert len(details['exception_chain']) == diagnostics.MAX_EXCEPTION_DEPTH


def test_unknown_exception_names_and_messages_are_not_copied_or_interpreted():
    exc = type(SECRET, (Exception,), {})(SECRET)
    assert diagnostics.provider_exception_type(exc) == 'unrecognized_exception'
    result = diagnostics.describe(connection_error(exc), provider=True)
    assert SECRET not in encode(result) and result[2]['failure_category'] == 'unknown'
    # A phrase in an arbitrary message is not proof of a network diagnosis.
    assert diagnostics.provider_details(RuntimeError('connection reset DNS TLS timeout'))['failure_category'] == 'unknown'


def test_real_sdk_records_nested_failure_in_view_trace_and_export_without_retry(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        scripted = Scripted(report, [hop('training_neighbors', 'proposal_0001')])
        sends = []

        def respond(request):
            sends.append(request)
            if len(sends) == 1:
                raw = scripted.create(**json.loads(request.content)).model_dump(mode='json')
                return httpx.Response(200, json=raw)
            try:
                raise ConnectionResetError(errno.ECONNRESET, SECRET, SECRET)
            except OSError as cause:
                raise httpx.ReadError(SECRET, request=request) from cause

        # The actual SDK and recorder run, with every HTTP request intercepted locally.
        with openai.OpenAI(api_key=SECRET, base_url='https://diagnostic.invalid/v1', max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(respond))) as client:
            result = execute(store, report, tmp_path, client)
            assert execute(store, report, tmp_path, client) == result
        assert len(sends) == 2 and result['stop_reason'] == 'request_error'
        assert result['audit_status'] == 'incomplete'
        row = critic_trace.rows(store.db, 'SELECT * FROM critic_steps WHERE step_number=2')[0]
        assert row['failure_category'] == 'connection_reset'
        assert row['cause_type'] == 'builtins.ConnectionResetError'
        assert row['os_errno'] == errno.ECONNRESET and row['http_status'] is None
        assert row['total_tokens'] is None and row['error_type'] == 'APIConnectionError'
        details = json.loads(row['error_details'])
        assert [x['type'] for x in details['exception_chain']] == [
            'openai.APIConnectionError', 'httpx.ReadError', 'builtins.ConnectionResetError']
        trace = critic_trace.compact_trace(store.db, result['investigation_id'])
        assert trace[-1]['diagnostic']['details'] == details
        calls = critic_trace.calls_for(store.db, result['investigation_id'])
        assert all(c['role'] == 'critic' for c in calls)
        assert calls[-1]['usage_status'] == 'unknown' and critic_trace.charged_tokens(calls) > 150
        from pathlib import Path
        exported = json.loads(Path(result['export']).read_text())
        assert exported['trace'][-1]['diagnostic']['details'] == details
        assert SECRET not in encode([row, trace, calls, exported])


def test_backfill_does_not_invent_lost_transport_details(tmp_path):
    def fail(*args):
        raise RuntimeError(SECRET)
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        execute(store, report, tmp_path, Scripted(report, alter=fail))
        store.db.execute('DELETE FROM critic_call_diagnostics')
        original = list(store.db.execute('SELECT * FROM critic_agent_calls'))
        assert diagnostics.backfill(store.db) == 1
        assert diagnostics.backfill(store.db) == 0
        ensure_schema(store.db)
        row = critic_trace.rows(store.db, 'SELECT * FROM critic_steps')[0]
        details = json.loads(row['error_details'])
        assert details['exception_chain'] == [] and details['chain_end'] == 'unavailable'
        assert row['failure_category'] == 'unknown' and row['cause_type'] is None
        assert row['os_errno'] is None and row['http_status'] is None
        assert list(store.db.execute('SELECT * FROM critic_agent_calls')) == original
