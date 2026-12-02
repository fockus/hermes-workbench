"""Shared helpers and fixtures of the hermes-recall summary and attachment tests (test_summaries_attachments.py,
test_summaries_review.py): a temporary Hermes home, the plugin registered on a fake ctx with a fake llm, the
session's own model as the route, and an llm-wiki runtime."""

import pytest
from rc_trigger_fakes import LlmCtx, fire, wiki_runtime

from recall.plugin import attachments, register, summaries

ANSWER = "Summary: the team chose exponential backoff for retries."
SCOPE = {"kind": "general", "project_id": None}


MAIN = ("anthropic", "claude-main-5")  # the session's own (provider, model); any name but the old pin
TASK_BLOCK = {"reasoning_effort": "low"}  # what the task's defaults make the effective block: no provider/model


@pytest.fixture(autouse=True)
def main_route(monkeypatch):
    """The host's effective route of the task: effort low only, no fallback chain, a readable main agent model."""
    monkeypatch.setattr(summaries, "_host_route", lambda: (TASK_BLOCK, MAIN))


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "hermes"
    path.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(path))
    (tmp_path / "work").mkdir()
    return path


def registered(url, home, cwd=None, **settings):
    ctx = LlmCtx(url, cwd or home.parent / "work", answer=ANSWER, **settings)
    register(ctx)
    ctx.answered_by = MAIN  # the (provider, model) the fake result reports, as Hermes's result object does
    answer = ctx.llm.complete

    def complete(*args, **kw):
        result = answer(*args, **kw)
        result.provider, result.model = ctx.answered_by
        return result

    ctx.llm.complete = complete
    return ctx


def finalize(ctx, session):
    fire(ctx, "on_session_finalize", session_id=session, platform="cli")


def note(path, name="spec.pdf"):
    return ("[The user sent a document: '%s'. It is saved at: %s. Its text is not inlined here "
            "(it's a binary format such as PDF or DOCX).]\nplease keep this spec" % (name, path))


@pytest.fixture
def docs(home):
    return home / "cache" / "documents"


@pytest.fixture
def runtime(tmp_path):
    return wiki_runtime(tmp_path / "wiki-runtime")


def ingest(ctx, text, home, scope=SCOPE):
    attachments.ingest(ctx, text, scope, home)
