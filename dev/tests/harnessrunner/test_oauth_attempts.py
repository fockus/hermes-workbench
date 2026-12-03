"""Owner OAuth-only attempts through the public Harnessrunner boundary."""

import json

import pytest
from harnessrunner import auth
from harnessrunner.api import Runner
from harnessrunner.profiles import load_profile
from hr_steps import FakeClock, make_spec
from test_limits import CLAUDE_RESET, layer


def _oauth_policy_yaml(*, oauth=('openai',), paid=(), fallback=()):
    return (
        f"oauth_allowlist: {json.dumps(list(oauth))}\n"
        f"paid_api_allowlist: {json.dumps(list(paid))}\n"
        f"fallback_chain: {json.dumps(list(fallback))}\n"
    )


@pytest.mark.parametrize(
    'stream,fallback_chain',
    [
        pytest.param('rate_limit_429', [], id='rate_limit_empty_fallback'),
        pytest.param('usage_limit', [], id='usage_limit_empty_future_reset'),
        pytest.param(
            'usage_limit',
            ['codex:gpt-fallback'],
            id='usage_limit_explicit_fallback',
        ),
    ],
)
def test_oauth_single_attempt_does_not_retry_or_fallback(
    tmp_path, fake_bin, stream, fallback_chain
):
    layer(
        'pi',
        _oauth_policy_yaml(oauth=('openai',), paid=(), fallback=fallback_chain),
    )
    step = make_spec(tmp_path, harness='pi', model='openai/gpt-6.2-sol')
    fake_bin.install(
        'pi',
        auth={
            'openai': {
                'status': 'ready',
                'provider': 'openai',
                'authType': 'oauth',
            }
        },
        runs=[{'stream': stream}, {}],
    )
    fake_bin.install('codex')
    clock = FakeClock(CLAUDE_RESET - 3600)
    runner = Runner(clock=clock.clock, sleep=clock.sleep)

    result = runner.run_step(step)

    assert len(fake_bin.runs('pi')) == 1
    assert len(fake_bin.runs('codex')) == 0
    assert clock.sleeps == []
    assert result.exit_status != 0
    assert result.model == step.model
    assert result.fallback_used is None
    assert result.auth_method == 'oauth'


@pytest.mark.parametrize(
    'case',
    [
        'terminal_saved_oauth',
        'paused_codex_fallback_with_oauth_origin',
        'terminal_single_attempt_provider_now_paid',
    ],
)
def test_oauth_single_attempt_rejects_historical_checkpoint(
    tmp_path, fake_bin, case
):
    from dataclasses import replace

    from harnessrunner.store import spec_record

    base = make_spec(tmp_path, harness='pi', model='openai/gpt-6.2-sol')
    session_id = '00000000-0000-4000-8000-000000000001'
    clock = FakeClock(CLAUDE_RESET - 3600)
    runner = Runner(clock=clock.clock, sleep=clock.sleep)
    fake_bin.install(
        'pi',
        auth={
            'openai': {
                'status': 'ready',
                'provider': 'openai',
                'authType': 'oauth',
            },
            'deepseek': {
                'status': 'ready',
                'provider': 'deepseek',
                'authType': 'api_key',
            },
        },
        runs=[{}],
    )
    fake_bin.install('codex', runs=[{}])

    saved = {'state': 'failed', 'spec': spec_record(base), 'session_id': session_id}
    if case == 'terminal_single_attempt_provider_now_paid':
        layer('pi', _oauth_policy_yaml(oauth=(), paid=('openai',)))
        saved['single_attempt'] = True
    else:
        layer('pi', _oauth_policy_yaml())
    if case == 'paused_codex_fallback_with_oauth_origin':
        fallback = replace(base, harness='codex', model='gpt-fallback')
        saved.update(state='paused', spec=spec_record(fallback), resumes_at=CLAUDE_RESET,
                     route={'origin': spec_record(base)})
    runner.sessions.save(base.task_id, **saved)

    before_pi = len(fake_bin.runs('pi'))
    before_codex = len(fake_bin.runs('codex'))
    with pytest.raises(ValueError, match='OAuth.*resum'):
        runner.resume(base.task_id)
    assert len(fake_bin.runs('pi')) == before_pi
    assert len(fake_bin.runs('codex')) == before_codex
    assert clock.sleeps == []


def test_oauth_single_attempt_paid_opt_in_retries_429(
    tmp_path, fake_bin
):
    layer(
        'pi',
        _oauth_policy_yaml(oauth=(), paid=('deepseek',), fallback=()),
    )
    step = make_spec(tmp_path, harness='pi', model='deepseek/deepseek-chat')
    fake_bin.install(
        'pi',
        auth={
            'deepseek': {
                'status': 'ready',
                'provider': 'deepseek',
                'authType': 'api_key',
            }
        },
        runs=[{'stream': 'rate_limit_429'}, {}],
    )
    fake_bin.install('codex', runs=[{}])
    clock = FakeClock(CLAUDE_RESET - 3600)
    runner = Runner(clock=clock.clock, sleep=clock.sleep)

    result = runner.run_step(step)

    assert len(fake_bin.runs('pi')) == 2
    assert len(fake_bin.runs('codex')) == 0
    assert result.exit_status == 0
    assert result.model == step.model
    assert result.fallback_used is None
    assert 300 <= sum(clock.sleeps) <= 900


def test_pi_oauth_single_attempt_hides_unknown_remote_reason(
    fake_bin, tmp_path, caplog
):
    canary = 'unrecognized_owner_canary_value'
    payload = {
        'status': 'not_ready',
        'provider': 'openai',
        'reason': canary,
    }
    layer(
        'pi',
        '''oauth_allowlist: [openai]
paid_api_allowlist: []
fallback_chain: []
''',
    )
    fake_bin.install('pi', auth={'openai': payload})
    caplog.set_level('DEBUG')
    caplog.clear()

    decision = auth.check_login(load_profile('pi'), 'openai/gpt-6.2-sol', auth.child_env('pi', tmp_path))
    reason = str(decision.reason)

    assert decision.start is False
    assert 'not ready for OAuth' in reason
    assert canary not in reason
    assert canary not in caplog.text


def test_oauth_only_idle_timeout_is_single_attempt(fake_bin, tmp_path):
    layer('pi', _oauth_policy_yaml())
    runner = Runner()
    credentials = {'status': 'ready', 'provider': 'openai', 'authType': 'oauth'}
    fake_bin.install('pi', auth={'openai': credentials}, runs=[{'silent': 4}, {}])
    result = runner.run_step(make_spec(tmp_path, harness='pi', model='openai/gpt-6.2-sol', idle_timeout=1))
    assert result.exit_status == 124
    assert len(fake_bin.runs('pi')) == 1
    assert result.fallback_used is None
