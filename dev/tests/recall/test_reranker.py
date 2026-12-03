"""hermes-recall: the ONNX cross-encoder behind the search's second look. Only the ONNX session is a fake."""

from types import SimpleNamespace

import numpy as np
import pytest
from rc_embed_fakes import _vocab


class PairSession:
    """Scores a pair by how many passage tokens equal the query's first token; padding would count if unmasked."""

    batches: list = []

    def __init__(self, path, *args, **kwargs):
        self.path = path

    get_inputs = staticmethod(lambda: [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")])

    def run(self, _outputs, feed):
        PairSession.batches.append(feed["input_ids"].shape)
        ids, mask = feed["input_ids"], feed["attention_mask"]
        return [np.array([[float(((row == row[0]) * m).sum())] for row, m in zip(ids, mask)], dtype=np.float32)]


@pytest.fixture
def model(recall_home, monkeypatch):
    import onnxruntime
    from tokenizers import Tokenizer, models, pre_tokenizers

    folder = recall_home / "recall" / "models" / "reranker"
    folder.mkdir(parents=True)
    tok = Tokenizer(models.WordLevel(_vocab(), unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.save(str(folder / "tokenizer.json"))
    (folder / "model.onnx").write_bytes(b"fake-onnx")
    PairSession.batches = []
    monkeypatch.setattr(onnxruntime, "InferenceSession", PairSession)
    return folder


def test_scores_come_back_in_the_order_of_the_passages(model):
    from hermes_recall import reranker

    passages = ["otter " * n + "beta " * (12 - n) * (n % 3) for n in range(1, 12)]  # lengths out of order, two batches

    scores = reranker.load()("otter", passages)

    assert scores == [n + 1.0 for n in range(1, 12)]  # the query's own token and n in the passage
    assert len(PairSession.batches) == 2


def test_a_long_passage_is_cut_to_the_model_window_and_the_query_kept(model):
    from hermes_recall import reranker

    (score,) = reranker.load()("otter", ["heron " * 5000])

    assert PairSession.batches == [(1, reranker.MAX_TOKENS)] and score == 1.0


def test_unloads_after_idle_minutes_and_loads_again(model):
    from hermes_recall import reranker

    now = [0.0]
    rerank = reranker.OnnxReranker(model, clock=lambda: now[0])
    rerank("otter", ["otter"])
    assert rerank.loaded and not rerank.check_idle()
    now[0] = reranker.IDLE_SECONDS + 1.0

    assert rerank.check_idle() and not rerank.loaded
    assert rerank("otter", ["otter"]) == [2.0]


def test_missing_files_mean_no_reranker(recall_home):
    from hermes_recall import reranker

    assert reranker.load() is None
