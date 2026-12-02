"""The conforming reference product of the hermes-recall checker unit tests (service ``rc_ref_*`` and
plugin ``rc_ref_plugin``); ``violations`` names the REQ ids the reference breaks on purpose."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import rc_ref_embed
import rc_ref_plugin
import rc_ref_server
from rc_contract_harness import Env


class Reference:
    """Same surfaces as ``rc_contract_harness.Product``."""

    def __init__(self, env: Env, violations: set):
        self.env, self.V = env, set(violations)
        self.req = min(self.V) if self.V else "REQ-000"

    def create_server(self, home: Path, *, embedder, reranker=None):
        return rc_ref_server.create_server(home, port=0, embedder=embedder, reranker=reranker, V=self.V)

    def plugin(self):
        return SimpleNamespace(register=lambda ctx: rc_ref_plugin.register(ctx, self.V))

    def load_embedder(self, name: str):
        return rc_ref_embed.load(name)

    def run_eval(self, argv: list[str]) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            rc_ref_embed.main(argv, self.V)
        return out.getvalue()


def reference_loader(env: Env, violations: set) -> Reference:
    return Reference(env, violations)
