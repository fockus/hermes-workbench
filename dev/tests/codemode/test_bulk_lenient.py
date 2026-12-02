"""CM-BULK: the verify before a write reads leniently, the one after stays strict; misuse says how to call."""

import pytest
from cm_script_tools import Tools, fake_executor
from test_bulk import Store, _items, _key, _run


def _flaky_before(store, bad):
    """A verify whose first call per item (the pre-write read) misbehaves: raises or returns ``bad``."""
    seen = set()

    def verify(item):
        if item["id"] not in seen:
            seen.add(item["id"])
            if isinstance(bad, Exception):
                raise bad
            return bad
        return store.verify(item)

    return verify


def test_a_raising_verify_before_the_write_still_writes_once_and_a_rerun_does_not_write_again():
    items = _items(2)
    store = Store(items)
    verify = _flaky_before(store, KeyError("no such file yet"))

    first = _run(list(items), store.write, verify, _key)
    second = _run(list(items), store.write, verify, _key)

    assert first["confirmed"] == ["issue-00", "issue-01"] and first["not_processed"] == []
    assert any(e["event"] == "pre_read_failed" and "no such file yet" in e["detail"] for e in first["journal"])
    assert second["confirmed"] == ["issue-00", "issue-01"]
    assert store.writes == {"issue-00": 1, "issue-01": 1}
    assert set(store.keys.values()) == {"bulk:issue-00", "bulk:issue-01"}


@pytest.mark.parametrize("falsy", [None, False, "", 0])
def test_a_falsy_verify_before_the_write_counts_as_not_applied(falsy):
    items = _items(1)
    store = Store(items)

    out = _run(items, store.write, _flaky_before(store, falsy), _key)

    assert out["confirmed"] == ["issue-00"] and store.writes == {"issue-00": 1}
    assert [e["event"] for e in out["journal"]] == ["pre_read_failed", "written"]


def test_a_wrong_answer_before_the_write_stops_the_batch_and_names_the_expected_values():
    items = _items(2)
    store = Store(items)

    out = _run(items, store.write, _flaky_before(store, "maybe"), _key)

    assert out["not_processed"] == ["issue-00", "issue-01"] and store.writes == {}
    detail = [e["detail"] for e in out["journal"] if e["event"] == "changed"][0]
    assert "'maybe'" in detail and '"applied"' in detail and '"not_applied"' in detail


def test_a_raising_verify_after_the_write_is_still_unknown():
    items = _items(1)
    store = Store(items)
    calls = []

    def verify(item):
        calls.append(1)
        if len(calls) == 1:
            return "not_applied"
        raise RuntimeError("re-read failed")

    out = _run(items, store.write, verify, _key)

    assert out["unknown"] == ["issue-00"] and store.writes == {"issue-00": 1}


@pytest.mark.parametrize("which", ["write", "verify", "key"])
def test_a_non_callable_argument_raises_a_type_error_that_shows_the_signature(which):
    store = Store(_items(1))
    args = {"write": store.write, "verify": store.verify, "key": _key}
    args[which] = "not a function"

    with pytest.raises(TypeError) as err:
        _run(_items(1), args["write"], args["verify"], args["key"])

    text = str(err.value)
    assert "bulk(items, write, verify, key)" in text and which in text
    assert "async def write(item, retry_key)" in text
    assert 'async def verify(item) -> "applied" | "not_applied"' in text
    assert "key(item)" in text
    assert store.writes == {}


def test_a_coroutine_passed_as_verify_raises_a_type_error_before_any_write():
    items = _items(2)
    store = Store(items)

    async def verify(item):
        return store.verify(item)

    coroutine = verify(items[0])  # verify(item) written where verify belongs
    with pytest.raises(TypeError) as err:
        _run(items, store.write, coroutine, _key)
    coroutine.close()

    assert "bulk(items, write, verify, key)" in str(err.value) and "verify" in str(err.value)
    assert store.writes == {}


def test_a_call_limit_during_the_pre_write_read_still_stops_the_batch():
    items = _items(2)
    store = Store(items)

    def verify(item):
        raise RuntimeError("call limit of 5 reached")

    out = _run(items, store.write, verify, _key)

    assert out["not_processed"] == ["issue-00", "issue-01"] and store.writes == {}
    assert any(e["event"] == "stopped" for e in out["journal"])


READS = '''
store = {}

async def verify(item):
    r = await tools.cm_echo(i=item["n"])
    if item["id"] not in store:
        raise FileNotFoundError("no backup yet for " + item["id"])
    return "applied"

async def write(item, retry_key):
    store[item["id"]] = retry_key

items = [{"id": "a", "n": 1}, {"id": "b", "n": 2}]
out = await bulk(items, write, verify, lambda it: it["id"])
[out["confirmed"], [e["event"] for e in out["journal"]], sorted(store)]
'''

BAD = '''
await bulk([{"id": "a"}], "write", lambda it: "applied", lambda it: it["id"])
'''


@pytest.fixture
def executor(monty, hermes):
    runner = fake_executor(monty)
    yield runner
    runner.close()


def test_a_monty_script_writes_after_a_raising_pre_read_and_confirms_after_the_write(executor):
    out = executor.run("cm-bulk-lenient", READS, Tools())

    assert out.error is None, out.error
    assert out.value == [["a", "b"], ["pre_read_failed", "written", "pre_read_failed", "written"], ["a", "b"]]


def test_a_monty_script_that_passes_a_string_as_write_gets_the_signature_back(executor):
    out = executor.run("cm-bulk-bad", BAD, Tools())

    assert "bulk(items, write, verify, key)" in out.error and "async def write(item, retry_key)" in out.error


COROUTINE = '''
writes = []

async def write(item, retry_key):
    writes.append(item["id"])

async def verify(item):
    return "not_applied"

items = [{"id": "a"}, {"id": "b"}]
try:
    await bulk(items, write, verify(items[0]), lambda it: it["id"])
    seen = "no error"
except TypeError as exc:
    seen = str(exc)
[seen, writes]
'''


def test_a_monty_script_that_passes_verify_item_writes_nothing_and_gets_the_signature(executor):
    out = executor.run("cm-bulk-coroutine", COROUTINE, Tools())

    assert out.error is None, out.error
    assert "bulk(items, write, verify, key)" in out.value[0] and out.value[1] == []


def test_a_wrong_answer_after_the_write_stays_strict_and_stops_the_batch():
    items = _items(2)
    store = Store(items)
    calls = []

    def verify(item):
        calls.append(1)
        return "not_applied" if len(calls) == 1 else "maybe"

    out = _run(items, store.write, verify, _key)

    assert out["verify_failed"] == ["issue-00"] and out["not_processed"] == ["issue-01"]
    detail = [e["detail"] for e in out["journal"] if e["event"] == "changed"][0]
    assert "'maybe'" in detail and '"applied"' in detail and '"not_applied"' in detail


def test_an_interrupt_during_a_write_goes_up_and_is_not_absorbed():
    store = Store(_items(1))

    def write(item, retry_key):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        _run(_items(1), write, store.verify, _key)
