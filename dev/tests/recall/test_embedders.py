"""hermes-recall Task 3: embedders and lazy load. Unit cases use a fake ONNX session and a small real
``tokenizers`` vocabulary in a temporary HERMES_HOME (``rc_embed_fakes``); idle unload and integration
cases live in ``test_embedders_idle.py``."""

from pathlib import Path

import numpy as np
import pytest
from rc_embed_fakes import (
    NAMES,
    FakeSession,
    _fed_ids,
    _model,
    _one_hot_mean,
    _session,
    _vocab,
    build_models_home,
)


@pytest.fixture
def models_home(recall_home, monkeypatch):
    return build_models_home(recall_home, monkeypatch)


# --- identity and registry -------------------------------------------------------------------------

def test_three_models_have_distinct_stable_ids_and_lookup_by_model_id(models_home):
    from hermes_recall import embedders

    ids = [embedders.load(name).model_id for name in NAMES]
    assert len(set(ids)) == 3
    assert ids[0] == "ai-forever/FRIDA@int8"
    assert [embedders.load(name).model_id for name in NAMES] == ids
    for name, model_id in zip(NAMES, ids):
        assert embedders.name_for(model_id) == name
        assert embedders.load(model_id).model_id == model_id


def test_load_opens_own_files_lazily_on_first_embed(models_home):
    from hermes_recall.embedders import load

    for name in NAMES:
        emb = load(name)
        assert not emb.loaded and not any(Path(p).parent.name == name for p in FakeSession.opened)
        emb.embed_query("alpha")
        assert emb.loaded
        assert FakeSession.opened[-1] == str(models_home / "recall" / "models" / name / "model.onnx")
        emb.unload()
        assert not emb.loaded


def test_load_unknown_name_fails_with_expected_path(models_home):
    from hermes_recall.embedders import load

    with pytest.raises(ValueError, match=r"recall/models/nope"):
        load("nope")


def test_load_missing_file_fails_with_path(models_home):
    from hermes_recall.embedders import load

    (models_home / "recall" / "models" / "pplx-v1" / "tokenizer.json").unlink()
    with pytest.raises(FileNotFoundError, match=r"recall/models/pplx-v1/tokenizer\.json"):
        load("pplx-v1")


# --- prefixes, dimensions, pooling, limits ---------------------------------------------------------

def test_frida_prefixes_reach_tokenizer(models_home):
    from hermes_recall.embedders import load

    vocab, emb = _vocab(), load("frida")
    emb.embed_query("alpha")
    assert vocab["search_query"] in _fed_ids() and vocab["search_document"] not in _fed_ids()
    FakeSession.feeds = []
    emb.embed_documents(["alpha", "beta"])
    assert vocab["search_document"] in _fed_ids() and vocab["search_query"] not in _fed_ids()


@pytest.mark.parametrize("name", ["pplx-v1", "pplx-context"])
def test_pplx_prefixes_default_empty_and_read_from_model_files(models_home, name):
    from hermes_recall.embedders import load

    vocab = _vocab()
    load(name).embed_query("alpha")
    assert set(_fed_ids()) == {vocab["alpha"]}
    prompts = {"prompts": {"query": "search_query: ", "document": "search_document: "}}
    _model(models_home, name, **{"config_sentence_transformers.json": prompts})
    FakeSession.feeds = []
    load(name).embed_documents(["alpha"])
    assert vocab["search_document"] in _fed_ids()


@pytest.mark.parametrize("name", NAMES)
def test_output_dimensions_equal_dimensions_and_vectors_normalised(models_home, name):
    from hermes_recall.embedders import load

    emb = load(name)
    docs, vec = emb.embed_documents(["alpha beta", "gamma"]), emb.embed_query("otter")
    assert [len(v) for v in docs] + [len(vec)] == [emb.dimensions] * 3
    assert all(abs(np.linalg.norm(v) - 1.0) < 1e-6 for v in [*docs, vec])


@pytest.mark.parametrize("name", ["pplx-v1", "pplx-context"])
def test_pplx_dimensions_and_limit_from_model_files(models_home, name):
    from hermes_recall.embedders import load

    _model(models_home, name, **{"config.json": {"hidden_size": 64},
                                 "sentence_bert_config.json": {"max_seq_length": 3}})
    emb = load(name)
    assert (emb.dimensions, emb.max_tokens) == (64, 3)
    assert len(emb.embed_query("alpha beta")) == 64
    with pytest.raises(ValueError, match="3 tokens"):
        emb.embed_query("alpha beta gamma delta")



@pytest.mark.parametrize("name", ["pplx-v1", "pplx-context"])
def test_mean_pooling_ignores_padded_positions(models_home, name):
    from hermes_recall.embedders import load

    emb = load(name)
    alone = emb.embed_documents(["alpha beta"])[0]
    batched = emb.embed_documents(["alpha beta", "alpha beta gamma delta otter heron"])[0]
    assert np.allclose(alone, batched)
    assert np.allclose(alone, _one_hot_mean([_vocab()["alpha"], _vocab()["beta"]], emb.dimensions))


def test_frida_pools_first_token_by_default(models_home):
    from hermes_recall.embedders import load

    emb = load("frida")
    vec = emb.embed_documents(["alpha beta", "alpha beta gamma delta otter heron"])[0]
    assert np.allclose(vec, _one_hot_mean([_vocab()["search_document"]], emb.dimensions))


def test_pooling_mode_read_from_model_files(models_home):
    from hermes_recall.embedders import load

    _model(models_home, "frida", **{"1_Pooling__config.json": {"pooling_mode_mean_tokens": True}})
    vec = load("frida").embed_documents(["alpha"])[0]
    ids = [_vocab()[w] for w in ("search_document", ":", "alpha")]
    assert np.allclose(vec, _one_hot_mean(ids, 1536))


def test_frida_refuses_input_above_512_tokens(models_home):
    from hermes_recall.embedders import load

    emb = load("frida")
    emb.embed_documents([" ".join(["alpha"] * 510)])  # 510 + "search_document" + ":" = 512
    with pytest.raises(ValueError, match="512 tokens"):
        emb.embed_documents([" ".join(["alpha"] * 511)])
    with pytest.raises(ValueError, match="512 tokens"):
        emb.embed_query(" ".join(["alpha"] * 600))


def test_frida_ignores_conflicting_metadata(models_home):
    from hermes_recall.embedders import load

    _model(models_home, "frida", **{"tokenizer_config.json": {"model_max_length": 2048},
                                    "config_sentence_transformers.json": {"prompts": {"query": "", "document": ""}}})
    emb = load("frida")
    assert (emb.dimensions, emb.max_tokens) == (1536, 512)
    emb.embed_query("alpha")
    assert _fed_ids()[:2] == [_vocab()["search_query"], _vocab()[":"]]
    with pytest.raises(ValueError, match="512 tokens"):
        emb.embed_query(" ".join(["alpha"] * 511))  # 511 + "search_query" + ":" = 513


def test_unreadable_parameter_file_fails_with_path(models_home):
    from hermes_recall.embedders import load

    folder = models_home / "recall" / "models" / "pplx-v1"
    (folder / "config_sentence_transformers.json").write_text("{")
    with pytest.raises(ValueError, match=r"pplx-v1/config_sentence_transformers\.json"):
        load("pplx-v1")
    (folder / "config_sentence_transformers.json").write_text("[]")
    with pytest.raises(ValueError, match=r"pplx-v1/config_sentence_transformers\.json.*JSON object"):
        load("pplx-v1")



def test_position_ids_fed_as_positions(models_home, monkeypatch):
    import onnxruntime
    from hermes_recall.embedders import load

    def run(self, names, feed):
        return [np.ones(feed["input_ids"].shape + (self.hidden,), dtype=np.float32)]

    monkeypatch.setattr(onnxruntime, "InferenceSession",
                        _session(["input_ids", "attention_mask", "position_ids"], ["last_hidden_state"], run))
    load("pplx-v1").embed_query("alpha beta")
    assert FakeSession.feeds[-1]["position_ids"].tolist() == [[0, 1]]


def test_unknown_onnx_input_is_refused(models_home, monkeypatch):
    import onnxruntime
    from hermes_recall.embedders import load

    monkeypatch.setattr(onnxruntime, "InferenceSession",
                        _session(["input_ids", "attention_mask", "past_key_values"], ["last_hidden_state"],
                                 FakeSession.run))
    with pytest.raises(ValueError, match="unsupported ONNX input 'past_key_values'"):
        load("pplx-v1").embed_query("alpha")


def test_last_hidden_state_preferred_over_pooler_output(models_home, monkeypatch):
    import onnxruntime
    from hermes_recall.embedders import load

    def run(self, names, feed):
        hidden = FakeSession.run(self, names, feed)[0]
        pooler = np.full((hidden.shape[0], self.hidden), 3.0, dtype=np.float32)
        outs = {"last_hidden_state": hidden, "pooler_output": pooler}
        return [outs[n] for n in (names or ["last_hidden_state", "pooler_output"])]

    monkeypatch.setattr(onnxruntime, "InferenceSession",
                        _session(["input_ids", "attention_mask"], ["last_hidden_state", "pooler_output"], run))
    emb = load("pplx-v1")
    vec = emb.embed_documents(["alpha beta"])[0]
    assert np.allclose(vec, _one_hot_mean([_vocab()["alpha"], _vocab()["beta"]], emb.dimensions))


