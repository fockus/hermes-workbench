"""The Hermes config the quality engine was tuned for (design § Architecture, applied 2026-11-19), and
``check_config(config) -> list[str]``: each key that is missing or differs from the tuned value."""
from typing import Any

THRESHOLD_PERCENT = 0.75
THRESHOLD_TOKENS_CAP = 200_000
_MISSING = object()

# The Hermes config the engine was tuned for (design § Architecture, applied 2026-11-19).
APPLIED_CONFIG = (
    (("compression", "threshold"), THRESHOLD_PERCENT),
    (("compression", "threshold_tokens"), THRESHOLD_TOKENS_CAP),
    (("compression", "codex_gpt55_autoraise"), False),
    (("compression", "hygiene_hard_message_limit"), 5000),
    (("compression", "prepare_ahead"), True),
    (("auxiliary", "compression", "provider"), "openai-codex"),
    (("auxiliary", "compression", "model"), "gpt-6.2-astra"),
)


def check_config(config: Any, applied: tuple = APPLIED_CONFIG) -> list[str]:
    """Each key of the ``applied`` Hermes config that is missing or differs from the tuned value."""
    problems = []
    for path, want in applied:
        node = config
        for key in path:
            node = node.get(key, _MISSING) if isinstance(node, dict) else _MISSING
        dotted = ".".join(path)
        if node is _MISSING:
            problems.append("%s is not set (expected %r)" % (dotted, want))
        elif node != want or isinstance(node, bool) != isinstance(want, bool):
            problems.append("%s is %r, expected %r" % (dotted, node, want))
    return problems
