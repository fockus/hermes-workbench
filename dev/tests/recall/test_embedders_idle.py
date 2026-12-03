"""hermes-recall Task 3: idle unload of embedders, plus integration cases that need real model files in
``$RECALL_MODELS_DIR/<name>/``. Unit cases use the shared fakes from ``rc_embed_fakes``."""

import os
from pathlib import Path

import numpy as np
import pytest
from rc_embed_fakes import NAMES, Clock, FakeSession, _model, build_models_home


@pytest.fixture
def models_home(recall_home, monkeypatch):
    return build_models_home(recall_home, monkeypatch)


# --- idle unload -----------------------------------------------------------------------------------



@pytest.fixture
def idle(models_home):
    from hermes_recall.embedders import IdleEmbedder, load

    clock = Clock()
    return IdleEmbedder(load("frida"), clock=clock), clock


def test_idle_wrapper_keeps_identity_and_is_lazy(idle):
    emb, _ = idle
    assert (emb.model_id, emb.dimensions, emb.max_tokens) == ("ai-forever/FRIDA@int8", 1536, 512)
    assert emb.loaded is False and emb.check_idle() is False
    assert FakeSession.opened == []


def test_idle_unload_after_30_minutes_not_before_and_reload_on_call(idle):
    emb, clock = idle
    emb.embed_query("alpha")
    assert emb.loaded is True
    clock.now += 29 * 60 + 59
    assert emb.check_idle() is False and emb.loaded is True
    clock.now += 1
    assert emb.check_idle() is True and emb.loaded is False
    assert emb.inner.loaded is False
    opened = len(FakeSession.opened)  # a call after the unload loads the model again
    assert len(emb.embed_query("alpha")) == 1536
    assert emb.loaded is True and len(FakeSession.opened) == opened + 1


def test_idle_timer_resets_on_every_call(idle):
    emb, clock = idle
    emb.embed_query("alpha")
    clock.now += 20 * 60
    emb.embed_documents(["beta"])
    clock.now += 20 * 60
    assert emb.check_idle() is False and emb.loaded is True
    clock.now += 10 * 60
    assert emb.check_idle() is True and emb.loaded is False


def test_idle_empty_batch_does_not_report_loaded(idle):
    emb, clock = idle
    assert emb.embed_documents([]) == []
    assert emb.loaded is False
    clock.now += 30 * 60
    assert emb.check_idle() is False


def test_idle_default_clock_is_time_monotonic(models_home, monkeypatch):
    import time

    from hermes_recall.embedders import IdleEmbedder, load

    now = [50.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    emb = IdleEmbedder(load("pplx-v1"))
    emb.embed_query("alpha")
    now[0] += 30 * 60
    assert emb.check_idle() is True and emb.loaded is False


# --- integration (real model files only) -----------------------------------------------------------

def _model_source(name: str) -> Path:
    """$RECALL_MODELS_DIR/<name>, or skip: never read the real ~/.hermes, never run without files."""
    source = Path(os.environ.get("RECALL_MODELS_DIR", "/nonexistent")) / name
    real = Path(os.path.realpath(os.path.expanduser("~/.hermes")))
    if any(p.resolve().is_relative_to(real) for p in (source, source / "model.onnx", source / "tokenizer.json")):
        pytest.skip("RECALL_MODELS_DIR points into the real ~/.hermes")
    if not ((source / "model.onnx").is_file() and (source / "tokenizer.json").is_file()):
        pytest.skip("no model files in $RECALL_MODELS_DIR/%s/ (model.onnx, tokenizer.json)" % name)
    return source


def test_model_source_skips_dir_under_real_hermes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    models = home / ".hermes" / "recall" / "models"
    _model(home / ".hermes", "pplx-v1")
    (tmp_path / "link").symlink_to(models)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RECALL_MODELS_DIR", str(tmp_path / "link"))
    with pytest.raises(pytest.skip.Exception, match="real ~/.hermes"):
        _model_source("pplx-v1")


@pytest.mark.parametrize("name", NAMES)
def test_real_model_embeds_when_files_present(recall_home, name):
    source = _model_source(name)
    from hermes_recall.embedders import load

    (recall_home / "recall" / "models").mkdir(parents=True)
    (recall_home / "recall" / "models" / name).symlink_to(source.resolve())
    emb = load(name)
    docs = emb.embed_documents(["the otter builds a dam on the river", "quarterly tax filing deadline"])
    query = emb.embed_query("where do otters build dams?")
    assert [len(v) for v in [*docs, query]] == [emb.dimensions] * 3
    assert np.dot(query, docs[0]) > np.dot(query, docs[1])
    emb.unload()
