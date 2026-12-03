"""Task 10 (REQ-027, REQ-028): ``bulk(items, write, verify, key)`` on a fake store, and in a real Monty
script through the prelude.

``verify(item)`` re-reads the object and answers ``"applied"``, ``"not_applied"`` or ``"changed"`` (changed
outside the job since the frozen version); a raising ``write`` is a lost response.
"""

import asyncio
import json

import pytest
from cm_script_tools import Tools, fake_executor

from codemode.bulk import bulk
from codemode.result import shape

CATEGORIES = ("confirmed", "verify_failed", "unknown", "not_processed")


class Store:
    def __init__(self, items):
        self.rows = {it["id"]: {"version": it["version"], "label": None} for it in items}
        self.writes: dict[str, int] = {}
        self.keys: dict[str, str] = {}
        self.ignore: set[str] = set()  # writes the store accepts but never applies

    def verify(self, item):
        row = self.rows[item["id"]]
        if row["version"] != item["version"]:
            return "changed"
        return "applied" if row["label"] == "triaged" else "not_applied"

    def write(self, item, retry_key):
        self.writes[item["id"]] = self.writes.get(item["id"], 0) + 1
        self.keys[item["id"]] = retry_key
        if item["id"] not in self.ignore:
            self.rows[item["id"]]["label"] = "triaged"


def _items(n):
    return [{"id": "issue-%02d" % i, "version": 1} for i in range(n)]


def _run(*args):
    return asyncio.run(bulk(*args))


def _key(item):
    return item["id"]


def test_bulk_stops_at_an_outside_change_and_partitions_every_item():
    items = _items(40)
    ids, store = [it["id"] for it in items], Store(items)

    def write(item, retry_key):
        store.write(item, retry_key)
        if item["id"] == "issue-05":
            items.append({"id": "issue-extra", "version": 1})  # the caller's list grows mid-run
        if item["id"] == "issue-20":
            store.rows["issue-25"]["version"] = 2  # someone else edits a later item

    out = _run(items, write, store.verify, _key)

    placed = [k for cat in CATEGORIES for k in out[cat]]
    assert sorted(placed) == sorted(ids)
    assert out["confirmed"] == ids[:25]
    assert out["not_processed"] == ids[25:]
    assert "issue-extra" not in store.writes and "issue-25" not in store.writes
    assert len(set(store.keys.values())) == 25
    assert any(e["key"] == "issue-25" and e["event"] == "changed" for e in out["journal"])


def test_bulk_puts_a_write_that_did_not_take_into_verify_failed_and_goes_on():
    items = _items(3)
    store = Store(items)
    store.ignore.add("issue-01")

    out = _run(items, store.write, store.verify, _key)

    assert out["confirmed"] == ["issue-00", "issue-02"]
    assert out["verify_failed"] == ["issue-01"]
    assert out["unknown"] == [] and out["not_processed"] == []


def test_a_lost_response_is_unknown_and_the_retry_rereads_instead_of_writing_twice():
    items = _items(5)
    store, state = Store(items), {"drop": True}

    def write(item, retry_key):
        store.write(item, retry_key)
        if item["id"] == "issue-02" and state["drop"]:
            raise TimeoutError("the response to the write was lost")

    first = _run(list(items), write, store.verify, _key)
    state["drop"] = False
    second = _run(list(items), write, store.verify, _key)

    assert first["unknown"] == ["issue-02"]
    assert second["confirmed"] == [it["id"] for it in items]
    assert store.writes == {it["id"]: 1 for it in items}
    assert any(e["key"] == "issue-02" and e["event"] == "lost" for e in first["journal"])


def test_bulk_awaits_async_write_and_verify():
    items = _items(2)
    store = Store(items)

    async def write(item, retry_key):
        store.write(item, retry_key)

    async def verify(item):
        return store.verify(item)

    out = _run(items, write, verify, _key)

    assert out["confirmed"] == ["issue-00", "issue-01"]


SCRIPT = '''
written = {}

async def write(item, retry_key):
    r = await tools.cm_echo(i=item["n"])
    written[item["id"]] = r["i"]

async def verify(item):
    return "applied" if item["id"] in written else "not_applied"

items = [{"id": "a", "n": 1}, {"id": "b", "n": 2}, {"id": "c", "n": 3}]
out = await bulk(items, write, verify, lambda it: it["id"])
[out["confirmed"], len(out["journal"]) > 0]
'''


@pytest.fixture
def executor(monty, hermes):
    runner = fake_executor(monty)
    yield runner
    runner.close()


def test_a_monty_script_calls_bulk_through_the_prelude(executor):
    tools = Tools()

    out = executor.run("cm-bulk-script", SCRIPT, tools)

    assert out.error is None, out.error
    assert out.value == [["a", "b", "c"], True]
    assert [args["i"] for _, args in tools.ran] == [1, 2, 3]


def test_a_bad_key_raises_before_any_write_and_a_duplicate_lands_only_in_confirmed():
    store = Store([{"id": "A", "version": 1}])

    with pytest.raises(KeyError):
        _run([{"id": "A", "version": 1}, {}], store.write, store.verify, _key)
    assert store.writes == {}

    out = _run([{"id": "A", "version": 1}, {"id": "A", "version": 1}], store.write, store.verify, _key)

    assert out["confirmed"] == ["A"] and out["not_processed"] == [] and store.writes == {"A": 1}
    assert any(e["key"] == "A" and e["event"] == "duplicate" for e in out["journal"])


def test_a_duplicate_after_the_stop_stays_only_in_its_first_category():
    store = Store([{"id": "A", "version": 1}, {"id": "B", "version": 1}])
    store.rows["B"]["version"] = 2  # B changed outside the job: the batch stops there

    out = _run([{"id": "A", "version": 1}, {"id": "B", "version": 1}, {"id": "A", "version": 1}],
               store.write, store.verify, _key)

    assert out["confirmed"] == ["A"] and out["not_processed"] == ["B"]
    placed = [k for cat in CATEGORIES for k in out[cat]]
    assert sorted(placed) == ["A", "B"]
    assert any(e["key"] == "A" and e["event"] == "duplicate" for e in out["journal"])


LIMITED = '''
store = {}

async def verify(item):
    await tools.cm_echo(i=item["n"])
    return "applied" if item["id"] in store else "not_applied"

async def write(item, retry_key):
    await tools.cm_echo(i=item["n"])
    store[item["id"]] = retry_key

items = [{"id": "k%02d" % n, "n": n} for n in range(40)]
out = await bulk(items, write, verify, lambda it: it["id"])
[[out[c] for c in ("confirmed", "verify_failed", "unknown", "not_processed")], len(store)]
'''


def test_bulk_over_the_call_limit_still_returns_every_key_in_one_category(executor):
    tools = Tools()

    out = executor.run("cm-bulk-limit", LIMITED, tools)

    (confirmed, verify_failed, unknown, not_processed), written = out.value
    placed = confirmed + verify_failed + unknown + not_processed
    assert sorted(placed) == ["k%02d" % n for n in range(40)]
    assert (len(confirmed), unknown, written) == (33, ["k33"], 33)
    assert out.error.startswith("call limit reached")
    shaped = json.loads(shape(out, "cm-bulk-limit").result_json)
    assert [sorted(c) for c in shaped[0]] == [sorted(c) for c in (confirmed, verify_failed, unknown, not_processed)]
    assert shape(out, "cm-bulk-limit").error.startswith("call limit reached")


REFUSED = '''
async def verify(item):
    return "not_applied"

async def write(item, retry_key):
    await tools.terminal(command="rm -rf " + item["id"])

out = await bulk([{"id": "build"}], write, verify, lambda it: it["id"])
marker = 9
marker
'''


def test_a_human_refusal_inside_bulk_stops_the_whole_script(executor):
    from codemode.repl import refusal_message

    tools = Tools()

    out = executor.run("cm-bulk-refused", REFUSED, tools)
    after = executor.run("cm-bulk-refused", "marker", Tools())

    assert out.stopped == "refused" and out.value is None
    assert out.error.startswith(refusal_message("tools.terminal", "").split(" (")[0])
    assert after.value is None and "`marker` used when not defined" in after.error, after
