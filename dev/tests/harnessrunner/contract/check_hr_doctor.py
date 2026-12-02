"""Contract checker hr_doctor — REQ-027: `hermes harness doctor` checks profiles, logins, the
Memory Bank install and the Pi build, and prints one `fix:` command per failure."""

import hr_checks_policy as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report, violation


def test_hr_doctor_prints_a_fix_command_per_broken_harness(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", auth="apiKey")
    sb.configure("codex", help={"codex": "Usage: codex\n", "codex_exec": "Usage: codex exec\n",
                                "codex_exec_resume": "Usage: codex exec resume\n"})
    sb.unlink_skill("pi")
    try:
        ctx = probe.register("REQ-027")
        if "harness" not in ctx.cli:
            report([violation("REQ-027", "register(ctx) adds no `hermes harness` CLI command")])
        output = probe.run_cli(ctx, "harness", ["doctor"])
    finally:
        reap(sb)
    report(checks.check_doctor(output, {"claude": ("login",), "codex": ("update", "upgrade", "install"),
                                        "pi": ("install",)}))
