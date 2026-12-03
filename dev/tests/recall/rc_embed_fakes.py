"""Shared fakes for the hermes-recall embedder tests: a fake ONNX session, a small real ``tokenizers``
vocabulary written into a temporary HERMES_HOME, and a controllable clock."""

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

NAMES = ("frida", "pplx-v1", "pplx-context")
WORDS = "alpha beta gamma delta otter heron".split()


class FakeSession:
    """``onnxruntime.InferenceSession`` stand-in: one-hot hidden states per token id, garbage for pads."""

    opened: list = []
    feeds: list = []

    def __init__(self, path, *args, **kwargs):
        self.path = str(path)
        config = Path(self.path).parent / "config.json"
        default = 1536 if Path(self.path).parent.name == "frida" else 1024
        self.hidden = json.loads(config.read_text())["hidden_size"] if config.exists() else default
        FakeSession.opened.append(self.path)

    get_inputs = staticmethod(lambda: [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")])
    get_outputs = staticmethod(lambda: [SimpleNamespace(name="last_hidden_state")])

    def run(self, output_names, feed):
        FakeSession.feeds.append(feed)
        ids, mask = feed["input_ids"], feed["attention_mask"]
        out = np.zeros(ids.shape + (self.hidden,), dtype=np.float32)
        for b, row in enumerate(ids):
            for t, tok in enumerate(row):
                if mask[b, t]:
                    out[b, t, (int(tok) * 13 + 1) % self.hidden] = 1.0
                else:
                    out[b, t, :] = 7.0  # garbage at padded positions
        return [out]


def _vocab():
    vocab = {"[UNK]": 0, "<pad>": 1, "search_query": 2, "search_document": 3, ":": 4}
    for word in WORDS:
        vocab.setdefault(word, len(vocab))
    return vocab


def _model(home: Path, name: str, **files) -> Path:
    from tokenizers import Tokenizer, models, pre_tokenizers

    folder = home / "recall" / "models" / name
    folder.mkdir(parents=True, exist_ok=True)
    tok = Tokenizer(models.WordLevel(_vocab(), unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.save(str(folder / "tokenizer.json"))
    (folder / "model.onnx").write_bytes(b"fake-onnx")
    for fname, data in files.items():
        path = folder / fname.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    return folder


def build_models_home(recall_home, monkeypatch):
    """Write fake model folders for every name and patch ``onnxruntime.InferenceSession``."""
    import onnxruntime

    for name in NAMES:
        _model(recall_home, name)
    FakeSession.opened, FakeSession.feeds = [], []
    monkeypatch.setattr(onnxruntime, "InferenceSession", FakeSession)
    return recall_home


def _fed_ids():
    return [int(i) for feed in FakeSession.feeds for row in feed["input_ids"] for i in row]


def _one_hot_mean(ids, dims):
    expected = np.zeros(dims)
    for i in ids:
        expected[(i * 13 + 1) % dims] += 1.0
    return expected / np.linalg.norm(expected)


def _session(inputs, outputs, run):
    class Session(FakeSession):
        get_inputs = staticmethod(lambda: [SimpleNamespace(name=n) for n in inputs])
        get_outputs = staticmethod(lambda: [SimpleNamespace(name=n) for n in outputs])

    Session.run = lambda self, names, feed: (FakeSession.feeds.append(feed), run(self, names, feed))[1]
    return Session


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now
