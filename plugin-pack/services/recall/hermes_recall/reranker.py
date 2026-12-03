"""Second look at the best fused hits (REQ-012): a small multilingual cross-encoder reads the query and each
passage together and scores the pair. ``search`` reorders its top hits by these scores.

On 126 questions over the owner's own memory it moved the passage with the answer into the first five results from
72 % to 86 %, and to first place from 44 % to 65 %, for about 0.7 s per search on an M1 Pro.

The model is optional. ``$HERMES_HOME/recall/models/reranker/{model.onnx,tokenizer.json}`` missing means the fused
order stays. ``python -m hermes_recall.reranker fetch`` downloads both (136 MB, Apache-2.0) at a pinned revision and
checks their hashes; ``model.onnx`` is the int8 build for arm64.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

import numpy as np

from hermes_recall.embedders import models_dir
from hermes_recall.embedders_idle import IDLE_SECONDS

log = logging.getLogger(__name__)
REPO = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
REVISION = "1427fd652930e4ba29e8149678df786c240d8825"
FILES = {  # local name -> (path in the repository, sha256)
    "model.onnx": ("onnx/model_qint8_arm64.onnx", "1825907d6c1a9001ff78124780bbde20a614a8c3df3b63409cf3c72c6fe5c8b4"),
    "tokenizer.json": ("tokenizer.json", "62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626"),
}
MAX_TOKENS = 512  # the model's window, query and passage together; the passage is cut
BATCH = 8
PAD = 1  # XLM-RoBERTa <pad>


def folder() -> Path:
    return models_dir() / "reranker"


class OnnxReranker:
    """``reranker(query, passages) -> scores``; loads on first use and unloads after 15 idle minutes."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.monotonic):
        self.path, self._clock = path, clock
        self._lock = threading.Lock()
        self._model: tuple[Any, Any] | None = None
        self._last = 0.0

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def __call__(self, query: str, passages: list[str]) -> list[float]:
        with self._lock:
            try:
                return self._score(query, passages)
            finally:
                self._last = self._clock()

    def check_idle(self) -> bool:
        if not self._lock.acquire(blocking=False):
            return False  # scoring now
        try:
            if self._model is None or self._clock() - self._last < IDLE_SECONDS:
                return False
            self._model = None
            return True
        finally:
            self._lock.release()

    def _load(self) -> tuple[Any, Any]:
        if self._model is None:
            import onnxruntime
            import tokenizers

            tokenizer = tokenizers.Tokenizer.from_file(str(self.path / "tokenizer.json"))
            tokenizer.no_padding()
            tokenizer.enable_truncation(MAX_TOKENS, strategy="longest_first")
            self._model = (onnxruntime.InferenceSession(str(self.path / "model.onnx"),
                                                        providers=["CPUExecutionProvider"]), tokenizer)
        return self._model

    def _score(self, query: str, passages: list[str]) -> list[float]:
        session, tokenizer = self._load()
        encoded = [pair.ids for pair in tokenizer.encode_batch([(query, passage) for passage in passages])]
        order = sorted(range(len(encoded)), key=lambda i: len(encoded[i]))  # equal lengths together: little padding
        names = {i.name for i in session.get_inputs()}
        scores = [0.0] * len(encoded)
        for start in range(0, len(order), BATCH):
            batch = order[start:start + BATCH]
            width = max(len(encoded[i]) for i in batch)
            ids = np.full((len(batch), width), PAD, dtype=np.int64)
            mask = np.zeros((len(batch), width), dtype=np.int64)
            for row, i in enumerate(batch):
                ids[row, :len(encoded[i])], mask[row, :len(encoded[i])] = encoded[i], 1
            feed = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
            logits = session.run(None, {name: feed[name] for name in names})[0]
            for i, value in zip(batch, np.asarray(logits).reshape(len(batch), -1)[:, 0]):
                scores[i] = float(value)
        return scores


def load() -> OnnxReranker | None:
    """The reranker, or None when its files are not installed."""
    path = folder()
    return OnnxReranker(path) if all((path / name).is_file() for name in FILES) else None


def fetch() -> None:
    path = folder()
    path.mkdir(parents=True, exist_ok=True)
    for name, (remote, digest) in FILES.items():
        target = path / name
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            continue
        with urllib.request.urlopen("https://huggingface.co/%s/resolve/%s/%s" % (REPO, REVISION, remote), timeout=60) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise SystemExit("recall: %s does not match its pinned hash; nothing installed" % remote)
        part = target.with_name(target.name + ".part")
        part.write_bytes(data)
        os.replace(part, target)
    print("reranker installed in %s; restart the recall service" % path)


if __name__ == "__main__":
    if sys.argv[1:] != ["fetch"]:
        sys.exit("usage: python -m hermes_recall.reranker fetch")
    fetch()
