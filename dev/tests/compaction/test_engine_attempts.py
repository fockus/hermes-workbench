"""The same-session concurrency guard yields to a newer Hermes attempt: when Hermes supersedes a hung
compaction worker and starts its recovery attempt, the recovery compacts instead of being skipped
(Astra review round 1, engine major). Stock's attempt machinery (claim, working marker, the attempt
ContextVar) is real; the only fake is the summary-model boundary ``call_llm``."""
import threading
from types import SimpleNamespace

import cq_contract as cq
import cq_engine_world as world

import compaction.plugin


def attempt(engine, generation, out, messages):
    from agent.conversation_compression import _COMPRESSOR_ATTEMPT_GENERATION, _mark_compressor_working_attempt

    def run():
        _COMPRESSOR_ATTEMPT_GENERATION.set(generation)
        _mark_compressor_working_attempt(engine, generation)
        out.append(engine.compress(messages, force=True))
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_a_recovery_attempt_compacts_while_the_superseded_worker_is_still_alive():
    from agent.conversation_compression import _claim_compressor_attempt

    engine, violations = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    assert not violations
    entered, release, hung, recovered = threading.Event(), threading.Event(), [], []

    def responder(n, kwargs):
        if n == 1:
            entered.set()
            release.wait(20)
        return cq.llm_response("## Goal\nrecovered")

    with cq.fake_llm(responder):
        worker = attempt(engine, _claim_compressor_attempt(engine), hung, world.history())
        assert entered.wait(10)
        recovery = attempt(engine, _claim_compressor_attempt(engine), recovered, world.history())
        recovery.join(10)
        release.set()
        worker.join(10)

    assert recovered and len(recovered[0]) < len(world.history()), "the recovery attempt compacted"


def test_a_second_compaction_of_the_same_attempt_is_still_skipped():
    from agent.conversation_compression import _claim_compressor_attempt

    engine, _ = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    entered, release, first, second = threading.Event(), threading.Event(), [], []

    def responder(n, kwargs):
        entered.set()
        release.wait(20)
        return cq.llm_response("## Goal\nonce")

    with cq.fake_llm(responder) as calls:
        generation = _claim_compressor_attempt(engine)
        one = attempt(engine, generation, first, world.history())
        assert entered.wait(10)
        two = attempt(engine, generation, second, world.history())
        two.join(10)
        release.set()
        one.join(10)

    assert second == [world.history()] and len(calls) == 1


def test_a_second_clone_of_the_same_session_is_skipped_whatever_its_generation():
    """Astra round 2: generations belong to one compressor instance, so the guard's owner is the compressor
    and its generation; another clone of the same session never enters while one compacts."""
    from agent.conversation_compression import _claim_compressor_attempt

    first, _ = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    second, _ = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    first._session_id = second._session_id = "s-shared"
    for _ in range(4):
        _claim_compressor_attempt(first)  # the clones' counters differ: 5 against 1
    entered, release, one, two = threading.Event(), threading.Event(), [], []

    def responder(n, kwargs):
        entered.set()
        release.wait(20)
        return cq.llm_response("## Goal\nonce")

    with cq.fake_llm(responder) as calls:
        worker = attempt(first, _claim_compressor_attempt(first), one, world.history())
        assert entered.wait(10)
        other = attempt(second, _claim_compressor_attempt(second), two, world.history())
        other.join(10)
        release.set()
        worker.join(10)

    assert two == [world.history()] and len(calls) == 1, "the other clone was skipped"


def test_a_superseded_worker_stalled_in_its_flash_retry_leaves_the_recovery_its_own_retry(monkeypatch, tmp_path):
    """The flash retry state belongs to one attempt: a hung worker inside its retry does not suppress the
    recovery attempt's retry on the same compressor."""
    from agent.conversation_compression import _claim_compressor_attempt
    from cq_int_world import private_home

    private_home(monkeypatch, tmp_path, "auxiliary:\n  compression:\n    provider: openai-codex\n"
                 "    model: gpt-6.2-astra\n  goal_judge:\n    provider: opencode-go\n"
                 "    model: deepseek-v4.1-flash\n")
    engine, _ = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    in_retry, release, hung, recovered = threading.Event(), threading.Event(), [], []

    def responder(n, kwargs):
        flash = kwargs.get("model") == "deepseek-v4.1-flash"
        if n == 2 and flash:  # the worker's own flash retry hangs
            in_retry.set()
            release.wait(20)
        if n in (1, 3):
            raise RuntimeError("upstream 503 from summary provider")
        return cq.llm_response("## Goal\nrecovered" if flash else "## Goal\nastra")

    with cq.fake_llm(responder) as calls:
        worker = attempt(engine, _claim_compressor_attempt(engine), hung, world.history())
        assert in_retry.wait(10)
        recovery = attempt(engine, _claim_compressor_attempt(engine), recovered, world.history())
        recovery.join(10)
        release.set()
        worker.join(10)

    assert [c.get("model") for c in calls[2:4]] == [None, "deepseek-v4.1-flash"], "the recovery retried on flash"
    assert recovered and "recovered" in cq.content_of(recovered[0])
