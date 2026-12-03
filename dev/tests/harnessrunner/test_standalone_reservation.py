import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest
from harnessrunner import standalone
from harnessrunner.api import Runner
from harnessrunner.store import Claim, SessionStore
from hr_steps import make_spec

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="unsupported standalone platform"
)


def test_standalone_rejects_socket_beyond_platform_byte_limit_before_reservation(
    tmp_path, monkeypatch
):
    step = make_spec(tmp_path, harness="pi")
    limit = 103 if sys.platform == "darwin" else 107
    suffix = len("/harness/standalone/" + "0" * 20 + "/s")
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        prefix = Path(root) / "é"
        padding = "x" * (limit - suffix - len(os.fsencode(prefix)))
        home = prefix.with_name(prefix.name + padding)
        home.mkdir(mode=0o700)
        monkeypatch.setenv("HERMES_HOME", str(home))

        _, endpoint = standalone._paths(step.task_id, create=True)
        assert len(os.fsencode(endpoint)) == limit
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(endpoint))

        long_home = home.with_name(home.name + "x")
        long_home.mkdir(mode=0o700)
        monkeypatch.setenv("HERMES_HOME", str(long_home))
        with pytest.raises(ValueError, match="socket path is too long"):
            standalone.start(step)
        assert not (long_home / "harness").exists()


def test_standalone_reservation_blocks_normal_run_and_survives_launch_abort(
    tmp_path, monkeypatch
):
    step = make_spec(tmp_path, harness="pi")
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setenv("HERMES_HOME", home)

        def abort_popen(*args, **kwargs):
            record = SessionStore().load(step.task_id)
            assert record["mode"] == "standalone"
            assert record["state"] == "reserved"
            with pytest.raises(ValueError, match="standalone"):
                Runner().run_step(step)
            with pytest.raises(ValueError, match="standalone"):
                Runner().resume(step.task_id)
            raise OSError("synthetic launch abort")

        monkeypatch.setattr(standalone.subprocess, "Popen", abort_popen)
        with pytest.raises(OSError, match="synthetic launch abort"):
            standalone.start(step)

        record = SessionStore().load(step.task_id)
        assert record["mode"] == "standalone"
        assert record["state"] == "reserved"


def test_standalone_start_respects_live_native_claim_and_existing_record(
    tmp_path, monkeypatch
):
    step = make_spec(tmp_path, harness="pi")
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setenv("HERMES_HOME", home)

        def unexpected_popen(*args, **kwargs):
            raise AssertionError("standalone owner must not be launched")

        monkeypatch.setattr(standalone.subprocess, "Popen", unexpected_popen)

        claim = Claim(step.task_id)
        try:
            with pytest.raises(ValueError, match="running in another Runner"):
                standalone.start(step)
            root = Path(home) / "harness" / "standalone"
            assert not root.exists() or not any(root.iterdir())
            assert not SessionStore().path(step.task_id).exists()
        finally:
            claim.release()

        assert SessionStore().save(step.task_id, mode="native", state="completed")
        with pytest.raises(ValueError, match="already recorded"):
            standalone.start(step)
