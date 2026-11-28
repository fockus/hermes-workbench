"""Steps whose record says a harness may still run but no Runner here drives it (REQ-029, REQ-030).

A record without a process group never spawned a harness that could still run: it is no obstacle and a stop marks
it stopped. One with a group is probed (`ownership`) before a new run or a resume. A stop through the record writes
"stopping" first — a live owner in another process reads it as a stop and launches nothing more — and publishes
"stopped" only once the group is confirmed gone; an interrupted stop leaves "stopping", which still counts as live,
so the next run is refused while the group lives and a retried stop finishes it. Each write is a compare-and-set on
the generation it read, so a stale stop never overwrites an owner that took the step over.
"""

from __future__ import annotations

from .adapters.pi import GROUPS
from .ownership import GONE, NOT_OURS, STOPPED, kill_groups, probe, stop_recorded, written_this_boot
from .process import EXIT_STOPPED
from .store import SessionStore, harness_dir, task_key

STOPPING = "stopping"
LIVE = ("starting", "running", STOPPING)  # a record state whose harness may still run
CHANGED = "step %s changed while it was being stopped (another owner took it over); check harness_list"


def refuse_earlier_owner(task_id: str, record: dict) -> None:
    """ValueError when a harness an earlier owner started may still run: it must be stopped first."""
    if record.get("state") not in LIVE or not record.get("pgid"):
        return
    found = probe(record["pgid"], record.get("started"))
    if found not in (GONE, NOT_OURS):
        raise ValueError("step %s: a harness of an earlier owner is %s (process group %s); stop it first "
                         "(harness_stop)" % (task_id, found, record["pgid"]))
    _end_groups(task_id, False)  # Pi exited (or its pgid is a stranger's now): its `cmd &` jobs may still run


def _stop(task_id: str, record: dict) -> str:
    """`stop_recorded`, then the groups of the harness's detached shells (Pi's `pi-groups`) when the group was ours
    (STOPPED) or the file was written this boot: Pi exits on stdin EOF (GONE) and leaves its `cmd &` jobs running.
    A file from before a reboot is left alone: its pgids may name strangers."""
    outcome = stop_recorded(task_id, record)
    _end_groups(task_id, outcome == STOPPED)
    return outcome


def _end_groups(task_id: str, ours: bool) -> None:
    """Kill the groups in the step's `pi-groups` when the harness was ours or the file was written this boot; the
    next attempt's guard drops the file, so this is the last chance to end them."""
    groups = harness_dir("runs") / task_key(task_id) / GROUPS
    if ours or written_this_boot(groups):
        kill_groups(groups)


def end_earlier_owner(task_id: str, record: dict) -> None:
    """Before a resume: stop the group an earlier owner left; ValueError when it may still live."""
    if record.get("state") in LIVE and record.get("pgid"):
        _stop(task_id, record)


def stop_record(sessions: SessionStore, task_id: str, record: dict) -> None:
    """Stop a step through its record: a pause or a launch without a group is marked; a group is stopped first
    (ValueError, the record back as it was, when it may still live). ValueError when the record changed."""
    state, generation, pgid = record.get("state"), record.get("generation"), record.get("pgid")
    if state != "paused" and state not in LIVE:
        return
    seen = {"generation": generation, "state": state, "pgid": pgid}
    extra, unless = {}, ()
    if state in LIVE and pgid:
        if not sessions.save(task_id, expect=seen, state=STOPPING):
            raise ValueError(CHANGED % task_id)
        try:
            extra["stop_outcome"] = _stop(task_id, record)
        except ValueError:
            sessions.save(task_id, expect={**seen, "state": STOPPING}, state=state)
            raise
        seen, unless = {"generation": generation}, ("starting", "running")  # the owner may have marked its stop
    if not sessions.save(task_id, expect=seen, unless=unless, state="stopped",
                         exit_status=EXIT_STOPPED, resumes_at=None, pgid=None, **extra):
        raise ValueError(CHANGED % task_id)
