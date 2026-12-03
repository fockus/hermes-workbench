"""Every logging boundary masks (G7, NFR-002): a hook's refused variable names, an observer's failure, the
start-time CLI check's error and the stderr tail of a run never carry a secret, also one cut at the tail's edge."""

import logging

from hr_steps import make_spec

import harnessrunner
from harnessrunner import process, profiles
from harnessrunner.adapters import Launch
from harnessrunner.api import Runner
from harnessrunner.process import Extras, Run, collect

CANARY = "sk-ant-api03-" + "C" * 40


def test_a_refused_hook_variable_is_logged_masked(fake_bin, tmp_path, caplog):
    fake_bin.install("claude")
    caplog.set_level(logging.DEBUG)

    Runner(hooks=[lambda step: Extras(env={CANARY: "x"})]).run_step(make_spec(tmp_path))

    assert "may not set" in caplog.text and CANARY not in caplog.text


def test_an_observer_failure_is_logged_masked(fake_bin, tmp_path, caplog):
    fake_bin.install("claude")
    caplog.set_level(logging.DEBUG)

    def broken(task, event):
        raise RuntimeError("token %s" % CANARY)

    result = Runner(observers=[broken]).run_step(make_spec(tmp_path))

    assert result.exit_status == 0 and "observer failed" in caplog.text and CANARY not in caplog.text


def test_a_failed_start_time_cli_check_is_logged_masked(tmp_path, monkeypatch, caplog):
    def broken(*args):
        raise ValueError("profile line: token: %s" % CANARY)

    monkeypatch.setattr(profiles, "load_profile", broken)
    caplog.set_level(logging.DEBUG)

    harnessrunner._check_cli("claude-code", tmp_path)

    assert "not checked" in caplog.text and CANARY not in caplog.text


def test_a_secret_cut_at_the_edge_of_the_stderr_tail_leaves_no_part_of_it(tmp_path):
    pad = process.STDERR_TAIL - 30 - len("\nRequest rejected (429)\n")  # the raw tail starts 30 characters into it
    script = "{ printf '%s'; head -c %d /dev/zero | tr '\\0' 'n'; echo; echo 'Request rejected (429)'; } >&2; exit 1" % (
        CANARY, pad)
    run = Run(Launch(["/bin/sh", "-c", script], None, None, lambda line: None), tmp_path, {"PATH": "/usr/bin:/bin"})
    try:
        out = collect(run, run.launch, False, 5, 30, lambda event: None)
    finally:
        run.close()

    assert "Request rejected (429)" in out.stderr and "C" * 20 not in out.stderr


def test_a_password_cut_from_its_field_name_at_the_tail_edge_is_dropped_with_its_line(tmp_path):
    value = "Zq7xYv3pLm9TfR2wKs8dHj4"  # synthetic, opaque: nothing but its field name marks it as a secret
    head, end = "DB_PASSWORD: %s " % value, "\nRequest rejected (429)\n"
    pad = process.STDERR_TAIL + 5 - len(head) - len(end)  # the raw tail starts at "WORD: <value>"
    script = "{ printf '%s'; head -c %d /dev/zero | tr '\\0' 'n'; echo; echo 'Request rejected (429)'; } >&2; exit 1" % (
        head, pad)
    run = Run(Launch(["/bin/sh", "-c", script], None, None, lambda line: None), tmp_path, {"PATH": "/usr/bin:/bin"})
    try:
        out = collect(run, run.launch, False, 5, 30, lambda event: None)
    finally:
        run.close()

    assert "Request rejected (429)" in out.stderr and value[:8] not in out.stderr
