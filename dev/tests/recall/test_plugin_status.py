"""``/recall status`` of the plugin (spec Task 7; REQ-029 plugin half): one line per index, one line when the
service is unavailable."""

import socket

from rc_plugin_fakes import FakeCtx, serving

from recall.plugin import register

REPORT = {"model": "fake/model", "loaded": True, "rebuild": {"state": "running", "index": "default", "progress": 0.4},
          "indexes": [{"profile": "default", "chunks": 7, "sources": 2, "last_indexed": "2026-11-22T10:00:00",
                       "last_error": None},
                      {"profile": "coder", "chunks": 11, "sources": 3, "last_indexed": None, "last_error": "boom"}],
          "eval": {"frida": {"top5": 0.8, "p95_ms": 41.5, "peak_mb": 612}}}


def status(url, raw="status"):
    ctx = FakeCtx(url, "/tmp")
    register(ctx)
    return ctx.commands["recall"](raw)


def test_status_shows_one_line_per_index_with_the_model_and_the_rebuild_state():
    with serving() as fake:
        fake.status = REPORT
        lines = status(fake.url).splitlines()
    default, coder = [line for line in lines if line.startswith(("default", "coder"))]
    for needle in ("7 chunks", "2026-11-22T10:00:00", "fake/model", "running"):
        assert needle in default
    assert "never indexed" in coder and "boom" in coder
    assert any("frida" in line and "0.8" in line and "41.5" in line and "612" in line for line in lines)


def test_status_of_a_service_without_indexes_is_still_one_line_with_the_model():
    with serving() as fake:
        fake.status = {"model": "fake/model", "loaded": False, "rebuild": {"state": "idle"}, "indexes": [], "eval": {}}
        assert status(fake.url).splitlines() == ["no indexes yet: model fake/model, rebuild idle"]


def test_an_unavailable_service_prints_one_line_saying_so():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = "http://127.0.0.1:%d" % sock.getsockname()[1]
    sock.close()
    out = status(url)
    assert out.startswith("recall_unavailable") and "\n" not in out


def test_another_argument_prints_the_usage():
    assert status("http://127.0.0.1:1", "frobnicate") == "usage: /recall status"


def test_a_running_rebuild_shows_on_its_own_index_only_and_the_global_error_is_a_line_of_its_own():
    with serving() as fake:
        fake.status = dict(REPORT, last_error="catch-up failed")
        lines = status(fake.url).splitlines()
    default, coder = [line for line in lines if line.startswith(("default", "coder"))]
    assert "rebuild running (0.4)" in default and "rebuild idle" in coder and "running" not in coder
    assert "service last error: catch-up failed" in lines


def test_a_rebuild_of_an_index_not_listed_is_still_shown():
    with serving() as fake:
        fake.status = dict(REPORT, rebuild={"state": "running", "index": "shared-wiki", "progress": 0.1})
        out = status(fake.url)
    assert "rebuild running (shared-wiki, 0.1)" in out and "default" in out
