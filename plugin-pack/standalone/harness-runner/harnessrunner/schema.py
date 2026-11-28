"""Output schemas (REQ-006, D-05).

The step schema goes to Claude Code as `--json-schema`, to Codex as an `--output-schema` file and to
Pi inside the prompt. Every answer is validated with jsonschema; the step returns the structured
answer or the schema errors and is never retried — callers resume the session with the errors.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from jsonschema.validators import validator_for

_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n\s*```\s*$", re.DOTALL)


def apply(harness: str, schema: dict, prompt: str, workdir: Path) -> tuple[str, tuple[str, ...]]:
    """The prompt and the extra CLI flags that hand `schema` to `harness`; any other mode (Pi, or `prompt`
    when the CLI lost its schema flag) gets the schema in the prompt."""
    validator_for(schema).check_schema(schema)
    text = json.dumps(schema, indent=2)
    if harness == "claude-code":
        return prompt, ("--json-schema", json.dumps(schema))
    if harness == "codex":
        path = Path(workdir) / "output-schema.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        return prompt, ("--output-schema", str(path))
    return ("%s\n\nAnswer with only a JSON object that matches this JSON Schema:\n```json\n%s\n```"
            % (prompt, text)), ()


def validate(schema: dict, structured: dict | None, text: str) -> tuple[dict | None, tuple[str, ...]]:
    """(answer, ()) when the answer matches `schema`, else (None, errors)."""
    answer = structured
    if answer is None:
        fenced = _FENCE.match(text)
        try:
            answer = json.loads(fenced.group(1) if fenced else text)
        except ValueError:
            return None, ("the answer is not JSON: %r" % text[:200],)
    errors = sorted(validator_for(schema)(schema).iter_errors(answer), key=lambda e: list(e.absolute_path))
    if errors:
        return None, tuple("%s: %s" % ("/".join(map(str, e.absolute_path)) or "<root>", e.message) for e in errors)
    return answer, ()
