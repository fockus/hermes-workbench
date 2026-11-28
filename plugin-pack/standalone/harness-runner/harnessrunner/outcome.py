from __future__ import annotations

from dataclasses import dataclass

from .adapters import Event

EXIT_FAILED, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_STOPPED = 1, 77, 124, 143


@dataclass
class Outcome:
    result: Event | None = None
    session_id: str | None = None
    model: str | None = None
    tokens: int | None = None
    resets_at: float | None = None  # a usage limit's reset reported by the stream
    returncode: int = 0
    timed_out: bool = False
    stopped: bool = False
    undelivered: bool = False  # the harness did not take its first message
    stderr: str = ""  # the redacted stderr tail

    def verdict(self, binary: str) -> tuple[str, int]:
        """The reply and exit status: 0 only for a clean result from a process that exited 0. Without a result
        the reply says why, with the redacted stderr tail (where a CLI reports a limit it hit before any stream)."""
        if (
            self.result is not None
            and not self.result.is_error
            and self.returncode == 0
        ):
            return self.result.text, 0
        status = self.returncode if self.returncode > 0 else EXIT_FAILED
        if self.result is not None:
            return self.result.text, status
        why = (
            "did not take its first message (exit status %s)"
            if self.undelivered
            else "exited with status %s without a result"
        ) % self.returncode
        return "%s %s%s" % (
            binary,
            why,
            ": " + self.stderr if self.stderr else "",
        ), status
