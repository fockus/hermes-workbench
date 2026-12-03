"""Reference embedders and evaluation harness (never the product): ONNX + tokenizers adapters for
FRIDA, pplx-embed-v1-0.6b and pplx-embed-context-v1-0.6b with lazy load and unload, and the bake-off
report. ``V`` holds the REQ ids to violate."""

from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import time
from pathlib import Path

import numpy as np
import rc_ref_sources as src

MODELS = {"frida": ("ai-forever/FRIDA@int8", 1536, 512, ("search_query: ", "search_document: ")),
          "pplx-v1": ("perplexity-ai/pplx-embed-v1-0.6b@onnx", 1024, 32768, ("", "")),
          "pplx-context": ("perplexity-ai/pplx-embed-context-v1-0.6b@onnx", 1024, 32768, ("", ""))}


def _home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


class OnnxEmbedder:
    def __init__(self, name: str):
        self.model_id, self.dimensions, self.max_tokens, self.prefixes = MODELS[name]
        self.folder = _home() / "recall" / "models" / name
        self._session = self._tokenizer = None

    def _load(self):
        if self._session is None:
            import onnxruntime
            from tokenizers import Tokenizer
            self._session = onnxruntime.InferenceSession(str(self.folder / "model.onnx"))
            self._tokenizer = Tokenizer.from_file(str(self.folder / "tokenizer.json"))
        return self._session, self._tokenizer

    def _embed(self, texts: list[str]) -> list[list[float]]:
        session, tokenizer = self._load()
        encoded = [tokenizer.encode(t).ids[: self.max_tokens] or [0] for t in texts]
        width = max(len(ids) for ids in encoded)
        ids = np.array([e + [0] * (width - len(e)) for e in encoded], dtype=np.int64)
        mask = np.array([[1] * len(e) + [0] * (width - len(e)) for e in encoded], dtype=np.int64)
        feed = {i.name: {"input_ids": ids, "attention_mask": mask}.get(i.name, np.zeros_like(ids))
                for i in session.get_inputs()}
        hidden = session.run(None, feed)[0]
        pooled = (hidden * mask[..., None]).sum(1) / np.maximum(mask.sum(1, keepdims=True), 1)
        pooled /= np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9)
        return pooled.tolist()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed([self.prefixes[1] + t for t in texts])

    def embed_query(self, text: str) -> list[float]:
        return self._embed([self.prefixes[0] + text])[0]

    def unload(self) -> None:
        self._session = self._tokenizer = None


def load(name: str) -> OnnxEmbedder:
    if name not in MODELS:
        raise KeyError("unknown embedding model %r" % name)
    return OnnxEmbedder(name)


def main(argv: list[str], V: set = frozenset()) -> int:
    parser = argparse.ArgumentParser(prog="hermes_recall.eval")
    parser.add_argument("--questions", required=True, type=Path)
    parser.add_argument("--models", default=",".join(MODELS))
    args = parser.parse_args(argv)
    questions = [json.loads(line) for line in args.questions.read_text().splitlines() if line.strip()]
    docs = [(str(p), p.read_text(errors="replace")) for _, _, p, _, _ in src.file_sources(_home(), {"default": _home()})]
    unit = 1024 * 1024 if sys.platform == "darwin" else 1024
    for name in args.models.split(","):
        emb = load(name)
        matrix = np.array(emb.embed_documents([t for _, t in docs]))
        found, latency = 0, []
        for q in questions:
            start = time.perf_counter()
            scores = matrix @ np.array(emb.embed_query(q["question"]))
            latency.append((time.perf_counter() - start) * 1000)
            found += any(docs[i][0].endswith(q["source"]) for i in np.argsort(-scores)[:5])
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit
        p95 = "" if "REQ-017" in V else "  p95_ms=%.1f" % float(np.percentile(latency, 95))
        print("%-13s top5=%.2f%s  peak_mb=%.0f" % (name, found / max(len(questions), 1), p95, peak))
        emb.unload()
    return 0
