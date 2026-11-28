"""Inspect a child leader's exit without releasing its process group ID."""

import os
import select
import sys
from contextlib import closing


def _exited(pid: int) -> bool:
    if sys.platform != "darwin":
        try:
            return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
        except ChildProcessError:
            return True

    event = select.kevent(
        pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT
    )
    with closing(select.kqueue()) as queue:
        try:
            queue.control([event], 0, 0)
        except ProcessLookupError:
            # Для уже завершившегося, ещё не собранного ребёнка ядро возвращает ESRCH.
            return True
        return any(event.fflags & select.KQ_NOTE_EXIT for event in queue.control(None, 1, 0))
