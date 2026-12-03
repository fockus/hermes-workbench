"""The verification command (Task 11 review round 2): credentials in URLs are redacted, nothing it started survives it,
even a child in its own session, and it runs in a process with more than FD_SETSIZE open descriptors."""

import os
import resource
import time


def _gone(pid, within=3.0):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_credentials_in_a_url_of_the_output_are_redacted(tmp_path):
    from subagents.team_gates import verify

    secret = "q7Zr2xK9mN4pL8vW3tY6"
    passed, detail = verify("echo 'GET https://api.example.com/v1/items?access_token=%s failed'; exit 1" % secret,
                            str(tmp_path))
    assert not passed and "api.example.com" in detail and secret not in detail


def test_a_child_that_left_the_process_group_is_killed_with_the_verification(tmp_path):
    from subagents.team_gates import verify

    pidfile = tmp_path / "pid"
    daemon = ("perl -MPOSIX -e 'fork and exit; setsid(); open my $f, \">\", $ARGV[0]; print $f $$; close $f; "
              "sleep 30' %s >/dev/null 2>&1" % pidfile)
    passed, detail = verify("%s; sleep 30" % daemon, str(tmp_path), timeout=1.5)
    assert not passed and "timed out" in detail
    pid = int(pidfile.read_text())
    try:
        assert _gone(pid), "the detached child %d of the verification still runs" % pid
    finally:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


def test_verify_runs_when_the_process_has_more_open_descriptors_than_select_handles(tmp_path):
    from subagents.team_gates import verify

    want = 1100
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, want + 64), hard))
    base, fds = os.open(os.devnull, os.O_RDONLY), []
    try:
        while (fds[-1] if fds else base) < want:
            fds.append(os.dup(base))
        passed, detail = verify("true", str(tmp_path))
    finally:
        for fd in fds + [base]:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert passed, detail
