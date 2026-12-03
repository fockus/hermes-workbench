"""The uc socket transport (workflow-engine REQ-033, REQ-034): real AF_UNIX sockets under a short /tmp
HERMES_HOME (macOS caps a socket path at 104 bytes)."""

import contextvars
import json
import os
import shutil
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from workflows import uc_socket


@pytest.fixture
def home(monkeypatch):
    folder = Path(tempfile.mkdtemp(prefix="wfs-", dir="/tmp"))
    monkeypatch.setenv("HERMES_HOME", str(folder))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def served(home):
    servers = []

    def start(handle, **kw):
        server = uc_socket.serve(uc_socket.default_path(), handle, **kw)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def _raw(path: Path, data: bytes) -> str:
    """Send raw bytes (a send the server cut short is fine) and read the reply up to EOF."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(10)
        client.connect(str(path))
        try:
            client.sendall(data)
        except OSError:
            pass
        reply = b""
        try:
            while chunk := client.recv(65536):
                reply += chunk
        except OSError:
            pass
        return reply.decode(errors="replace")


def test_same_uid_client_starts_a_run_through_a_fake_engine(home, served):
    started = []

    class FakeEngine:
        def run(self, script, args=None, entry="user"):
            started.append((script, args, entry))
            return "wf-20261123-000000-abcdef"

    engine = FakeEngine()
    served(lambda req: {"ok": True, "run_id": engine.run(req["script"], req.get("args"), entry="socket")})

    reply = uc_socket.ask(uc_socket.default_path(), {"op": "run", "script": "return 1", "args": {"a": 1}})

    assert reply == {"ok": True, "run_id": "wf-20261123-000000-abcdef"}
    assert started == [("return 1", {"a": 1}, "socket")]


def test_socket_mode_is_0600_and_its_folder_0700(home, served):
    served(lambda req: {"ok": True})
    path = uc_socket.default_path()
    assert path == home / "workflows" / "uc.sock"
    assert stat.S_ISSOCK(path.lstat().st_mode)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_client_reported_with_another_uid_is_refused(home, served):
    calls = []
    served(lambda req: calls.append(req) or {"ok": True, "run_id": "wf-x"}, owner=lambda: os.getuid() + 4242)

    reply = uc_socket.ask(uc_socket.default_path(), {"op": "run", "script": "return 1"}, timeout=5)

    assert "run_id" not in reply
    assert reply["ok"] is False and reply["error"].startswith("refused")
    assert calls == []


def test_peer_uid_reads_the_real_uid_on_this_platform():
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        assert uc_socket.peer_uid(left) == os.getuid()


def test_malformed_and_oversized_lines_are_refused(home, served):
    calls = []
    served(lambda req: calls.append(req) or {"ok": True})
    path = uc_socket.default_path()

    malformed = json.loads(_raw(path, b"not json\n"))
    not_object = json.loads(_raw(path, b"[1, 2]\n"))
    oversized = _raw(path, b"x" * (uc_socket.MAX_LINE + 10))

    assert malformed["ok"] is False and not_object["ok"] is False
    assert json.loads(oversized) == {"ok": False, "error": "refused: the request line is longer than 1 MiB"}
    assert calls == []


def test_a_raising_handle_answers_an_error(home, served):
    def boom(req):
        raise RuntimeError("handle broke")

    served(boom)
    reply = uc_socket.ask(uc_socket.default_path(), {"op": "list"})
    assert reply["ok"] is False and "handle broke" in reply["error"]


def test_a_stale_socket_file_is_replaced_and_close_unlinks_it(home, served):
    path = uc_socket.default_path()
    path.parent.mkdir(mode=0o700, parents=True)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()  # the file stays, nothing listens: connect is refused

    server = served(lambda req: {"ok": True, "n": 1})
    assert uc_socket.ask(path, {"op": "list"}) == {"ok": True, "n": 1}
    with pytest.raises(RuntimeError, match="already served"):
        uc_socket.serve(path, lambda req: {"ok": True})

    server.close()
    assert not path.exists()


def test_a_too_long_path_fails_fast(home):
    long_home = "/tmp/" + "h" * 120
    with pytest.raises(ValueError, match="AF_UNIX"):
        uc_socket.default_path(home=long_home)
    with pytest.raises(ValueError, match="AF_UNIX"):
        uc_socket.serve(Path(long_home) / "uc.sock", lambda req: {"ok": True})
    assert not Path(long_home).exists()


PROFILE = contextvars.ContextVar("PROFILE", default="default")


def test_each_request_runs_in_the_context_the_server_was_started_in(home, served):
    token = PROFILE.set("profile-b")  # hermes_scope keeps the active profile's HERMES_HOME in a ContextVar
    try:
        served(lambda req: {"ok": True, "profile": PROFILE.get()})
    finally:
        PROFILE.reset(token)

    reply = uc_socket.ask(uc_socket.default_path(), {"op": "list"})

    assert reply == {"ok": True, "profile": "profile-b"}
