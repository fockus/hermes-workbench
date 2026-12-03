"""Contract checker hr_uc_bridge (phase 2) — REQ-021: every harness gets a `uc` command and an MCP
bridge whose ask/note/send/fail operations land in the shared queue (kanban comments)."""

import hr_checks_phase2 as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report


def test_hr_uc_bridge_uc_operations_reach_the_shared_queue(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"actions": [["uc", "ask", "contract question?"], ["uc", "note", "contract note"]]},
                                 {"actions": [["uc", "fail", "contract reason"]]}])
    kanban, conn, task, _ = probe.kanban_task(sb, "uc step")
    _, _, failing, _ = probe.kanban_task(sb, "uc failing step")
    try:
        runner = probe.make_runner("REQ-021")
        runner.run_step(probe.make_spec(sb, "REQ-021", task_id=task))
        failed = runner.run_step(probe.make_spec(sb, "REQ-021", task_id=failing))
    finally:
        reap(sb)
    call = sb.calls("claude")[0]
    comments = [c.body for c in kanban.list_comments(conn, task)]
    report(checks.check_uc_bridge(call["env"].get("PATH", ""), call.get("--mcp-config"), comments,
                                  ("contract question?", "contract note"), failed.exit_status))
