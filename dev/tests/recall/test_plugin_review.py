"""hermes-recall plugin review fixes (spec Task 7): the Hermes context follows the background work, a delete
keeps its order and ends inside the hook, a multipart message sends its text only, the scope lookup is inside the
start budget, the profile's home is the one captured at register, and the manifest names hooks and config schema."""

import contextvars
import json
import time
from pathlib import Path

import pytest
import yaml
from rc_plugin_fakes import FakeCtx, make_projects_db, serving
from test_plugin import eventually, fire

import recall.plugin as plugin_pkg
from recall.plugin import register

CWD = contextvars.ContextVar("session_cwd", default="/nonexistent")
IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "QUJD" * 300_000}}


class ContextCtx(FakeCtx):
    def session_cwd(self):
        return CWD.get()


@pytest.fixture
def work(tmp_path, monkeypatch):
    (tmp_path / "hermes").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    (tmp_path / "work").mkdir()
    return tmp_path / "work"


def registered(url, cwd, cls=FakeCtx):
    ctx = cls(url, cwd)
    register(ctx)
    return ctx


def test_the_background_index_runs_in_the_context_of_the_hook_caller(work):
    make_projects_db(work.parent / "hermes", "shop", work)
    with serving() as fake:
        ctx = registered(fake.url, "unused", ContextCtx)
        token = CWD.set(str(work))
        try:
            fire(ctx, "post_llm_call", session_id="s-1", user_message="hi", assistant_response="hello")
        finally:
            CWD.reset(token)
        (post,) = eventually(lambda: fake.posts("/v1/index/turn"))
    assert post["body"]["project_id"] == "shop"


def test_a_delete_forwards_every_unique_id_of_a_bulk_delete(work):
    with serving() as fake:
        ctx = registered(fake.url, work)
        fire(ctx, "on_session_delete", session_id="a", reason="delete", profile="coder", deleted_ids=["a", "b", "a", "c"])
    assert sorted(r["path"] for r in fake.requests) == ["/v1/sessions/a", "/v1/sessions/b", "/v1/sessions/c"]
    assert {r["query"] for r in fake.requests} == {"profile=coder"}


def test_a_delete_ends_inside_the_hook_after_the_pending_turn_and_nothing_comes_back(work):
    with serving() as fake:
        fake.delay = 0.4
        ctx = registered(fake.url, work)
        fire(ctx, "post_llm_call", session_id="s-1", user_message="hi", assistant_response="hello")
        fire(ctx, "on_session_delete", session_id="s-1")
        seen = [(r["method"], r["path"]) for r in fake.requests]
        time.sleep(0.6)
    assert seen[-1] == ("DELETE", "/v1/sessions/s-1") and ("POST", "/v1/index/turn") not in seen[seen.index(
        ("DELETE", "/v1/sessions/s-1")) + 1:]
    assert [(r["method"], r["path"]) for r in fake.requests] == seen


def test_a_turn_after_a_delete_is_indexed_again(work):
    with serving() as fake:
        ctx = registered(fake.url, work)
        fire(ctx, "on_session_delete", session_id="s-1", reason="archive")
        fire(ctx, "post_llm_call", session_id="s-1", user_message="hi", assistant_response="hello")
        assert eventually(lambda: fake.posts("/v1/index/turn"))


def test_a_multipart_message_sends_its_text_parts_only(work):
    message = [{"type": "text", "text": "what is in this picture"}, IMAGE, {"type": "text", "text": "and why"}]
    with serving() as fake:
        ctx = registered(fake.url, work)
        fire(ctx, "pre_llm_call", session_id="s", user_message=message, is_first_turn=True)
        fire(ctx, "post_llm_call", session_id="s", user_message=message, assistant_response="a cat")
        (post,) = eventually(lambda: fake.posts("/v1/index/turn"))
    (search,) = fake.posts("/v1/search")
    assert search["body"]["query"] == "what is in this picture\nand why"
    assert [m["text"] for m in post["body"]["messages"]] == ["what is in this picture\nand why", "a cat"]
    assert "base64" not in json.dumps(fake.requests)


def test_a_slow_scope_lookup_counts_against_the_start_budget(work, monkeypatch):
    with serving() as fake:
        ctx = registered(fake.url, work)
        monkeypatch.setattr(plugin_pkg.scope, "resolve", lambda *_a: time.sleep(3) or {"kind": "general"})
        start = time.perf_counter()
        (out,) = fire(ctx, "pre_llm_call", session_id="s", user_message="x", is_first_turn=True)
        took = time.perf_counter() - start
    assert out is None and took <= 1.3


def test_the_scope_reads_the_home_of_the_profile_captured_at_register(work, tmp_path):
    hermes_constants = pytest.importorskip("hermes_constants")
    other = tmp_path / "profile-home"
    other.mkdir()
    make_projects_db(other, "shop", work)
    with serving() as fake:
        token = hermes_constants.set_hermes_home_override(str(other))
        try:
            ctx = registered(fake.url, work)
        finally:
            hermes_constants.reset_hermes_home_override(token)
        ctx.tools["recall_search"].handler({"query": "x"}, task_id="t")
    assert fake.posts("/v1/search")[0]["body"]["scope"] == {"kind": "project", "project_id": "shop"}


def test_the_manifest_names_the_hooks_and_a_config_schema():
    manifest = yaml.safe_load((Path(plugin_pkg.__file__).parent / "plugin.yaml").read_text())
    assert set(manifest["provides_hooks"]) == {"pre_llm_call", "post_llm_call", "post_compaction", "on_session_finalize", "on_session_delete"}
    assert "config" not in manifest and set(manifest["config_schema"]) == {
        "service_url", "wiki_runtime_root", "keeper_schedule", "keeper_deliver"}
    assert all(isinstance(spec, dict) and "default" in spec for spec in manifest["config_schema"].values())
