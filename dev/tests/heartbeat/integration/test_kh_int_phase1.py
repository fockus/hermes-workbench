"""kanban-heartbeat Task 8, phase 1 scenarios over the real wiring: the committed ``tick.main`` with the real store,
detect, policy, act, messengers and questions on stock boards in a temporary HERMES_HOME (kh_int_scenarios.py)."""

import kh_int_scenarios as scenarios
from kh_int_world import World


def test_REQ_001__tick_recovers_a_dead_executor_without_a_model(hb_env, monkeypatch):
    scenarios.req_001(hb_env, monkeypatch, lambda settings: World(hb_env, settings))


def test_REQ_005__autonomy_limits_hold(hb_env, monkeypatch):
    scenarios.req_005(hb_env, monkeypatch, lambda settings: World(hb_env, settings))


def test_REQ_009__one_question_per_task_with_quiet_hours_and_one_reminder(hb_env):
    scenarios.req_009(hb_env, lambda settings: World(hb_env, settings))


def test_REQ_001__tick_assigns_the_unassigned_one_within_its_role(hb_env):
    scenarios.req_001_assign(hb_env, lambda settings: World(hb_env, settings))
