"""Secret hygiene for every free-text field the board stores (task, summary, role, platform, profile,
project, paths).

Hermes already redacts a child summary before the hook sees it (delegate_tool_results.redact_child_value),
but the board outlives the process and is read by humans and by other agents: token-shaped strings are
removed here as well. Three rules make a bypass hard:

* the token shapes carry **no lookbehind** — a Telegram bot id glued to the literal ``bot`` in
  ``…/bot<id>:<secret>/…`` and a token glued to a hex run both still match (a false positive is
  harmless, a missed secret is not);
* every shape is its own compiled pattern, applied in a strict order on each pass: the Telegram token
  first, then the named prefixes, then the bare hex run. ``re.sub`` scans left to right by position, so
  a single alternation let ``ghs_<bot id>:<secret>`` match the GitHub shape at position 0, consume the
  bot id, and never give the Telegram alternative a chance inside that span;
* the patterns loop to a fixpoint (at most ``MAX_PASSES``), so removing one match can never leave a
  remainder of another shape behind, however many shapes are concatenated.

A named shape may also consume an already-redacted interior (``ghs_[redacted]``): the Telegram id in
front of it was removed on an earlier pass, and the outer prefix must go too instead of surviving as a
readable fragment. Each named tail includes ``_`` and ``-`` for the same reason — ``ghu_ghp_…`` and
``ghr_sk-…`` are consumed as one shape rather than leaving the outer prefix behind.

``clean`` scrubs before it clips, so a cut can never leave a readable token prefix.

Known limits (out of scope by policy): obfuscated separators (percent-encoded, zero-width, or a
newline inside a secret) and sub-threshold shapes (5-digit bot ids, secrets under 20 characters,
hex runs under 32) are not matched — they are below the shape of a real credential.
"""

from __future__ import annotations

import re

REDACTED = "[redacted]"
_ALREADY = re.escape(REDACTED)  # a shape wrapping an interior an earlier pass already redacted

# One compiled pattern per token shape, in the order they are applied. Order is part of the safety
# property, not a detail: the Telegram shape is tried first because its bot id is a digit run that a
# named prefix glued in front of it would otherwise consume. The named shapes are tried before the bare
# hex run for the same reason.
_TELEGRAM = re.compile(r"[0-9]{6,}:[A-Za-z0-9_-]{20,}")        # Telegram bot token (bot id : secret)
_GHP = re.compile(r"ghp_(?:%s|[A-Za-z0-9]{20,})" % _ALREADY)    # classic GitHub PAT
_GHO = re.compile(r"gho_(?:%s|[A-Za-z0-9_-]+)" % _ALREADY)      # GitHub OAuth token
_GHS = re.compile(r"ghs_(?:%s|[A-Za-z0-9_-]+)" % _ALREADY)      # GitHub App installation token
_GHU = re.compile(r"ghu_(?:%s|[A-Za-z0-9_-]+)" % _ALREADY)      # GitHub user-to-server token
_GHR = re.compile(r"ghr_(?:%s|[A-Za-z0-9_-]+)" % _ALREADY)      # GitHub refresh token
_GITHUB_PAT = re.compile(r"github_pat_(?:%s|[A-Za-z0-9_-]+)" % _ALREADY)  # fine-grained GitHub PAT
_SK = re.compile(r"sk-(?:%s|[A-Za-z0-9_-]{20,})" % _ALREADY)    # API keys (OpenAI/Anthropic-style)
# Any long hex run (commit shas pasted whole, API secrets) — matched after the named shapes.
_HEX = re.compile(r"[0-9a-fA-F]{32,}")

_PATTERNS = (_TELEGRAM, _GHP, _GHO, _GHS, _GHU, _GHR, _GITHUB_PAT, _SK, _HEX)
MAX_PASSES = 3


def scrub(text: str) -> str:
    """``text`` with every token-shaped string replaced by ``[redacted]``."""
    for _ in range(MAX_PASSES):
        before = text
        for pattern in _PATTERNS:
            text = pattern.sub(REDACTED, text)
        if text == before:  # fixpoint: no pattern changed anything on this pass
            break
    return text


def clean(text, limit: int) -> str:
    """One line, scrubbed, at most ``limit`` characters: what the board may store of untrusted text."""
    if not isinstance(text, str) or not text:
        return ""
    return scrub(" ".join(text.split()))[:limit]
