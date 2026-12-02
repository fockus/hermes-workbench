import json
import os
import socket
import sys
import tempfile
import threading
import uuid
from types import SimpleNamespace

import pytest
from harnessrunner import standalone
from harnessrunner.standalone_wire import _peer

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="unsupported standalone platform"
)


def test_peer_credentials_are_supplied_by_kernel():
    local, remote = socket.socketpair()
    with local, remote:
        assert _peer(local) == (os.getpid(), os.geteuid())


def test_state_rejects_socket_with_correct_uid_and_wrong_pid(monkeypatch):
    task_id = "wrong-owner"
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as home,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        monkeypatch.setenv("HERMES_HOME", home)
        record, endpoint = standalone._paths(task_id, create=True)
        record.write_text(json.dumps({
            "mode": "standalone", "task_id": task_id, "owner_pid": os.getpid() + 1,
        }))
        record.chmod(0o600)
        listener.bind(str(endpoint))
        endpoint.chmod(0o600)
        listener.listen(1)

        with pytest.raises(ValueError, match="owner identity changed"):
            standalone.request_state(task_id, f"state-{uuid.uuid4().hex}")

        listener.settimeout(2)
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(2)
            assert connection.recv(1) == b""


def _roundtrip(address, request_id, decode):
    payload = {"task_id": "task", "request_id": request_id}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2.0)
        client.connect(address)
        client.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        data = b""
        while b"\n" not in data:
            chunk = client.recv(4096)
            if not chunk:
                break
            data += chunk
        return decode(data.split(b"\n", 1)[0])


def test_recursion_error_keeps_standalone_listener_alive(monkeypatch):
    real_loads = json.loads
    calls = 0

    def flaky_loads(data, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RecursionError("synthetic decoder recursion")
        return real_loads(data, *args, **kwargs)

    monkeypatch.setattr(standalone.json, "loads", flaky_loads)

    def native(task_id, request_id):
        assert task_id == "task"
        return {
            "type": "response",
            "command": "get_state",
            "id": request_id,
            "success": True,
            "data": {"sessionId": "fixture"},
        }

    runner = SimpleNamespace(pi_state=native)

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        address = os.path.join(tmp, "status.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(address)
        listener.listen(2)
        listener.settimeout(0.1)
        stop = threading.Event()
        thread = threading.Thread(
            target=standalone._serve,
            args=(listener, stop, "task", runner),
            daemon=True,
        )
        thread.start()
        try:
            first_id = "state-" + uuid.uuid4().hex
            first = _roundtrip(address, first_id, real_loads)
            assert first == {"error": "fresh Pi state is not available"}

            second_id = "state-" + uuid.uuid4().hex
            second = _roundtrip(address, second_id, real_loads)
            assert second == native("task", second_id)
            assert second["type"] == "response"
            assert second["id"] == second_id
        finally:
            stop.set()
            listener.close()
            thread.join(timeout=2.0)
