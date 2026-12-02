"""Print output of a script (REQ-015; hardening G1): up to the cap it is kept whole for result
shaping to redact and spill; past the cap only the head is kept, cut at a record boundary, with the
exact count of what was not kept. A cut can then only separate a value from a key before it, so no
value reaches the context or the spill without its key. Real Monty where the executor is used."""

import pytest

SECRET = "Zq8vN3pLw7Rt2Kx9"
KEY_LINE, VALUE_LINE = '{"password":\n', '  "%s"}\n' % SECRET


@pytest.fixture
def executor(monty, monkeypatch):
    from codemode import executor as ex
    from codemode import repl, sdk

    monkeypatch.setattr(repl, "LOG_CHARS", 1000)
    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([], {}, {}))
    yield runner
    runner.close()


def shaped(outcome, session):
    import json
    from pathlib import Path

    from codemode.result import shape

    wire = json.loads(shape(outcome, session).to_json())
    return wire, "".join(Path(p).read_text() for p in wire["spill_paths"])


def _retained(obj, seen=None) -> int:
    """Characters of every string reachable from ``obj``'s attributes."""
    seen = set() if seen is None else seen
    if id(obj) in seen:
        return 0
    seen.add(id(obj))
    if isinstance(obj, str):
        return len(obj)
    if isinstance(obj, dict):
        return sum(_retained(v, seen) for v in obj.values())
    if isinstance(obj, (list, tuple, set, frozenset)) or type(obj).__name__ == "deque":
        return sum(_retained(v, seen) for v in obj)
    return _retained(vars(obj), seen) if hasattr(obj, "__dict__") else 0


def test_print_capture_many_small_prints_keep_the_head_and_say_what_was_dropped(executor):
    out = executor.run("pc-1", 'print("FIRST-MARK")\nfor i in range(500):\n    print("line", i)\nprint("FINAL-MARK")',
                       lambda c: [])

    assert out.error is None and out.logs.startswith("FIRST-MARK\n") and "FINAL-MARK" not in out.logs
    assert "were not kept; they are not in the spill either" in out.logs and len(out.logs) < 1200


def test_print_capture_pretty_printed_secret_crossing_the_cap_is_absent_from_logs_and_spill(executor, hermes):
    # 1500 characters of filler, then the record; 470 more after it put the old tail's start inside
    # the key line, so a kept tail would hold the value line without its key
    code = ('for i in range(30):\n    print("h" * 49)\nprint(%r, end="")\nprint(%r, end="")\n'
            'for i in range(9):\n    print("t" * 49)\nprint("t" * 19)' % (KEY_LINE, VALUE_LINE))
    out = executor.run("pc-3", code, lambda c: [])
    wire, spilled = shaped(out, "pc-3")

    assert out.error is None
    assert SECRET not in out.logs and SECRET not in wire["logs"] and SECRET not in spilled


def test_print_capture_secret_crossing_the_real_16m_ceiling_is_absent():
    from codemode import repl
    from codemode.capture import Printed

    cap, filler = repl.LOG_CHARS, "x" * 99 + "\n"
    key_at = cap - 5  # the cap falls inside the key line
    before = filler * (key_at // 100) + "y" * (key_at % 100 - 1) + "\n"
    after = filler * 79_999 + "z" * 70  # the old tail would have started inside the key line
    stream = before + KEY_LINE + VALUE_LINE + after
    printed = Printed(16_000_000)
    for start in range(0, len(stream), 1_000_000):
        printed("stdout", stream[start:start + 1_000_000])

    assert cap == 16_000_000 and SECRET not in printed.text()


def test_print_capture_one_callback_of_three_caps_retains_at_most_the_cap():
    from codemode.capture import Printed

    printed = Printed(1000)
    printed("stdout", ("w" * 49 + "\n") * 60)

    assert _retained(printed) <= 1000


def test_print_capture_marker_past_the_cap_is_absent_and_the_note_counts_exactly():
    from codemode.capture import Printed

    printed = Printed(100)
    for text in ("a" * 50 + "\n", "b" * 60 + "\n", "PAST-MARK\n"):
        printed("stdout", text)
    shown = printed.text()

    assert shown.startswith("a" * 50 + "\n") and "PAST-MARK" not in shown and "b" not in shown
    assert "[codemode: 71 characters of print output after this point were not kept" in shown


def test_print_capture_output_within_the_cap_is_returned_unchanged():
    from codemode.capture import Printed

    printed = Printed(100)
    printed("stdout", "no newline at the end")

    assert printed.text() == "no newline at the end"


def test_print_output_past_the_old_capture_size_keeps_its_middle_for_the_spill(monty, hermes):
    from codemode import executor as ex
    from codemode import sdk

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([], {}, {}))
    try:
        out = runner.run("pc-4", 'print("m" * 2500000)\nprint("MIDDLE-MARK")\nprint("n" * 2500000)', lambda c: [])
    finally:
        runner.close()
    wire, spilled = shaped(out, "pc-4")

    assert "MIDDLE-MARK" not in wire["logs"] and "MIDDLE-MARK" in spilled


def test_print_capture_many_callbacks_past_the_cap_stay_fast():
    import time

    from codemode.capture import Printed

    printed = Printed(8_000_000)
    printed("stdout", "a" * 7_999_999 + "\n")
    start = time.monotonic()
    for _ in range(50_000):
        printed("stdout", "b" * 49 + "\n")
    elapsed = time.monotonic() - start

    assert elapsed < 1.0 and "2500000 characters" in printed.text()
