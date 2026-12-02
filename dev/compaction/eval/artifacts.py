"""Per-session artifacts of a ``gate`` run (``--out``; gate2 diagnosis §5, fix 1).

``Recorder(folder, model)`` appends one JSONL row per (session, engine) to a new file in ``folder``: the
compacted transcript the probes saw (``live.bounded``: redacted whole), the probe answers, what each
category was graded against (``LiveModel.references``) and each verdict, every string redacted again
before it is written. ``refusal(folder)`` says why a folder cannot take them (under a live profile).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from compaction.eval import live
from compaction.plugin import spill


def refusal(folder: Path) -> Optional[str]:
    from compaction.eval.synth import live_profile  # synth imports run, which imports this module

    profile = live_profile(folder)
    return None if profile is None else "%s is under the live profile %s; artifacts go outside it" % (folder, profile)


def _redacted(value: Any) -> Any:
    if isinstance(value, str):
        return spill.redact(value)
    if isinstance(value, dict):
        return {k: _redacted(v) for k, v in value.items()}
    return [_redacted(v) for v in value] if isinstance(value, (list, tuple)) else value


class Recorder:
    def __init__(self, folder: Path, model: live.LiveModel):
        self.path = Path(folder) / ("gate-%s-%d.jsonl" % (time.strftime("%Y%m%dT%H%M%S"), os.getpid()))
        self._model = model
        self.path.parent.mkdir(parents=True, exist_ok=True)  # a bad folder fails here, before any model call
        self.path.touch(exist_ok=False)

    def record(self, engine: str, full: Any, compacted: Any, answers: dict, verdicts: dict) -> None:
        row = {"session_id": getattr(full, "session_id", ""), "engine": engine, "transcript": live.bounded(compacted),
               "answers": answers, "references": self._model.references(full), "verdicts": verdicts}
        with self.path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(_redacted(row)) + "\n")
