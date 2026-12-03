"""``hermes recall keep | install-keeper | memory``: the pass itself, its cron job, and a count of what is kept."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from . import cards, run
from .distill import TASK as EXTRACT
from .judge import TASK as JUDGE

HELP = "Memory keeper: turn new chats and notes into memory cards"
JOB_NAME = "memory-keeper"
SCRIPT = "memory-keeper.sh"
_SCRIPT_TEXT = "#!/bin/sh\n# written by `hermes recall install-keeper`\nexec hermes recall keep\n"
SCHEDULE = "0 9,21 * * *"


def register_tasks(ctx: Any) -> None:
    """Both models are the user's to change: ``auxiliary.memory_extract`` and ``auxiliary.memory_judge`` in config.yaml."""
    ctx.register_auxiliary_task(EXTRACT, display_name="Memory: describe and propose",
                                description="Describes new chats and notes and proposes memory cards",
                                defaults={"provider": "opencode-go", "model": "deepseek-v4.1-flash", "timeout": 300})
    ctx.register_auxiliary_task(JUDGE, display_name="Memory: judge and file",
                                description="Decides which memory cards are kept, where they go and what they replace",
                                defaults={"provider": "openai-codex", "model": "gpt-6.2-sol", "reasoning_effort": "high", "timeout": 1200})


def judge_model() -> str | None:
    from agent.auxiliary_task_config import _get_auxiliary_task_config

    return str((_get_auxiliary_task_config(JUDGE) or {}).get("model") or "").rpartition("/")[2] or None


def setup(parser: Any) -> None:
    sub = parser.add_subparsers(dest="recall_command")
    sub.add_parser("keep", help="read what is new, judge it, write the cards and print the digest (run by the cron job)")
    sub.add_parser("install-keeper", help="create or update the cron job of the keeper")
    sub.add_parser("memory", help="how many cards are kept and where")


def handle(args: Any, ctx: Any, home: Path, client: Any, profile: str) -> int:
    command = getattr(args, "recall_command", None)
    if command == "install-keeper":
        print(install(ctx, home))
    elif command == "memory":
        print(overview(home))
    elif command == "keep":
        return _keep(ctx, home, client, profile)
    else:
        print("usage: hermes recall keep | install-keeper | memory")
    return 0


def _keep(ctx: Any, home: Path, client: Any, profile: str) -> int:
    if profile != "default":
        print("the memory keeper runs in the main profile only")
        return 1
    with run.lock(home) as free:
        if not free:
            return 0  # a pass is running already; it reports for itself
        report = run.keep(home, client, ctx.llm, profile, judge_model())
    if text := run.digest(report):
        print(text)
    return 0


def overview(home: Path) -> str:
    lines = []
    for base in cards.all_roots(home):
        library = cards.Library(base)
        kinds = Counter(c.type for c in library.active())
        lines.append("%s: %d cards (%s), %d sections, %d replaced" % (
            base, sum(kinds.values()), ", ".join("%s %d" % kv for kv in kinds.most_common()) or "none", len(library.sections),
            sum(c.status == cards.SUPERSEDED for c in library.cards.values())))
    lines.append("waiting to be judged: %d" % len(run.State(home).queue))
    return "\n".join(lines)


def install(ctx: Any, home: Path) -> str:
    from cron.jobs import list_jobs, parse_schedule, update_job
    from cron.scheduler import create_job_with_scheduler_registration

    script = home / "scripts" / SCRIPT
    job = next((j for j in list_jobs(include_disabled=True) if j.get("name") == JOB_NAME), None)
    if job is not None and job.get("script") != SCRIPT:
        return "conflict: cron job %s is named %r but runs something else; nothing changed" % (job["id"], JOB_NAME)
    if script.exists() and script.read_text(encoding="utf-8", errors="replace") != _SCRIPT_TEXT:
        return "conflict: %s exists with other content; nothing changed" % script
    cards.write(script, _SCRIPT_TEXT)
    script.chmod(0o755)
    schedule = str(ctx.get_config("keeper_schedule") or SCHEDULE)
    fields = {"script": SCRIPT, "no_agent": True, "deliver": str(ctx.get_config("keeper_deliver") or "local")}
    if job is None:
        job = create_job_with_scheduler_registration(prompt=None, schedule=schedule, name=JOB_NAME, **fields)
        return "cron job %s created (%s, deliver %s)" % (job["id"], schedule, fields["deliver"])
    update_job(job["id"], {**fields, "schedule": parse_schedule(schedule), "enabled": True, "state": "scheduled",
                           "paused_at": None, "paused_reason": None})
    return "cron job %s updated (%s, deliver %s)" % (job["id"], schedule, fields["deliver"])
