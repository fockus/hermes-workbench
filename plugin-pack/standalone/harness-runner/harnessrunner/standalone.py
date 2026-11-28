"""Opt-in Linux and macOS ownership for a new Pi step with a same-UID status socket."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

import hermes_constants
from hermes_constants import get_hermes_home

from .adapters.pi import STATE_ID
from .api import Runner, StepSpec
from .standalone_wire import (
    RPC_TIMEOUT,
    StandaloneError,
    _owned_file,
    _peer,
    _recv,
    _wire,
)
from .store import (
    SessionStore,
    register_standalone_owner,
    reserve_standalone,
    spec_from_record,
    spec_record,
    standalone_owner_matches,
)

TASK_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", re.ASCII)
MODE = "standalone"
SPEC_LIMIT = 1 << 20
REQUEST_LIMIT = 4096
RESPONSE_LIMIT = 1 << 20


def _dir(path: Path, *, create: bool = False, private: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or (private and stat.S_IMODE(info.st_mode) != 0o700)
    ):
        raise StandaloneError("standalone directory is not private")


def _paths(task_id: str, create: bool = False) -> tuple[Path, Path]:
    if not isinstance(task_id, str) or TASK_ID.fullmatch(task_id) is None:
        raise StandaloneError("invalid standalone task id")
    home = get_hermes_home().absolute()
    harness = home / "harness"
    root = harness / MODE
    key = hashlib.sha256(task_id.encode("ascii")).hexdigest()[:20]
    run = root / key
    endpoint = run / "s"
    # sun_path вмещает 104 байта с NUL на macOS и 108 на Linux.
    limit = 103 if sys.platform == "darwin" else 107
    too_long = len(os.fsencode(endpoint)) > limit
    if create and too_long:
        raise StandaloneError("standalone socket path is too long")
    try:
        _dir(home)
        _dir(harness, create=create)
        _dir(root, create=create, private=True)
        if create:
            if run.exists():
                raise StandaloneError("standalone run already reserved")
            reserve_standalone(task_id)
            try:
                run.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise StandaloneError("standalone run already reserved") from exc
        _dir(run, private=True)
    except FileNotFoundError as exc:
        raise StandaloneError("unknown standalone run") from exc
    if too_long:
        raise StandaloneError("standalone socket path is too long")
    return run / "run.json", endpoint


def _require_supported_platform() -> None:
    if sys.platform not in ("darwin", "linux"):
        raise StandaloneError("standalone Pi requires Darwin or Linux")


def _new_pi(step: StepSpec) -> None:
    if step.harness != "pi" or step.session_id is not None:
        raise StandaloneError("standalone requires a new Pi step")


def _spec(raw: bytes) -> StepSpec:
    if len(raw) > SPEC_LIMIT:
        raise StandaloneError("standalone spec is too large")
    return spec_from_record(json.loads(raw))


def start(step: StepSpec) -> dict:
    """Reserve this task ID and start the detached owner; Pi starts asynchronously."""
    _new_pi(step)
    _require_supported_platform()
    payload = json.dumps(spec_record(step), allow_nan=False).encode()
    if len(payload) > SPEC_LIMIT:
        raise StandaloneError("standalone spec is too large")
    home = get_hermes_home().absolute()
    _paths(step.task_id, create=True)
    args = ("_owner", step.task_id)
    if sys.flags.isolated:
        package_init = Path(__file__).absolute().with_name("__init__.py")
        # Привязываем owner к тому же пакету без добавления его каталога в sys.path.
        code = (
            "from importlib.util import module_from_spec, spec_from_file_location; "
            f"spec = spec_from_file_location('harnessrunner', {str(package_init)!r}); "
            "package = module_from_spec(spec); import runpy, sys; "
            "sys.modules['harnessrunner'] = package; spec.loader.exec_module(package); "
            "runpy.run_module('harnessrunner.standalone', run_name='__main__', alter_sys=True)"
        )
        argv = [sys.executable, "-IB", "-c", code, *args]
        if sys.modules.get("hermes_bootstrap") is not None:
            from hermes_cli._launchers import runtime_command

            argv = runtime_command(
                Path(hermes_constants.__file__).resolve().parent,
                args=args,
                code=code,
                python=sys.executable,
                home=home,
            )
    else:
        argv = [sys.executable, "-m", "harnessrunner.standalone", *args]
    owner = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
        env={**os.environ, "HERMES_HOME": str(home)},
    )
    assert owner.stdin is not None
    with owner.stdin as stream:
        register_standalone_owner(step.task_id, owner.pid)
        stream.write(payload)
    return {"mode": MODE, "task_id": step.task_id, "owner_pid": owner.pid}


def _valid_request_id(value: object) -> bool:
    return isinstance(value, str) and STATE_ID.fullmatch(value) is not None


def request_state(task_id: str, request_id: str) -> dict:
    """Query the live owner of this task without launching or replaying anything."""
    if not _valid_request_id(request_id):
        raise StandaloneError("invalid standalone request id")
    record, endpoint = _paths(task_id)
    _require_supported_platform()
    try:
        _owned_file(record, stat.S_ISREG)
        with record.open("rb") as stream:
            reference = json.loads(stream.read(REQUEST_LIMIT))
        _owned_file(endpoint, stat.S_ISSOCK)
    except FileNotFoundError as exc:
        raise StandaloneError("standalone owner is not available") from exc
    if (
        not isinstance(reference, dict)
        or set(reference) != {"mode", "task_id", "owner_pid"}
        or reference["mode"] != MODE
        or reference["task_id"] != task_id
        or type(reference["owner_pid"]) is not int
        or reference["owner_pid"] <= 0
    ):
        raise StandaloneError("invalid standalone owner record")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(RPC_TIMEOUT)
        client.connect(str(endpoint))
        if _peer(client) != (reference["owner_pid"], os.geteuid()):
            raise StandaloneError("standalone owner identity changed")
        client.sendall(_wire({"task_id": task_id, "request_id": request_id}))
        response = _recv(client, RESPONSE_LIMIT)
    if (
        response.get("type") != "response"
        or response.get("command") != "get_state"
        or response.get("id") != request_id
        or response.get("success") is not True
    ):
        raise StandaloneError("fresh Pi state is not available")
    return response


def _serve(
    listener: socket.socket, stop: threading.Event, task_id: str, runner: Runner
) -> None:
    while not stop.is_set():
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            return
        with conn:
            try:
                _, uid = _peer(conn)
                if uid != os.geteuid():
                    continue
                request = _recv(conn, REQUEST_LIMIT)
                if (
                    set(request) != {"task_id", "request_id"}
                    or request["task_id"] != task_id
                    or not _valid_request_id(request["request_id"])
                ):
                    raise StandaloneError("invalid standalone request")
                response = _wire(runner.pi_state(task_id, request["request_id"]))
                if len(response) > RESPONSE_LIMIT:
                    raise StandaloneError("standalone response too large")
                conn.settimeout(RPC_TIMEOUT)
                conn.sendall(response)
            except (OSError, ValueError):
                with contextlib.suppress(OSError):
                    conn.sendall(b'{"error":"fresh Pi state is not available"}\n')


def _owner(task_id: str) -> int:
    _require_supported_platform()
    step = _spec(sys.stdin.buffer.read(SPEC_LIMIT + 1))
    _new_pi(step)
    if step.task_id != task_id:
        raise StandaloneError("standalone task id does not match")
    record, endpoint = _paths(task_id)
    if not standalone_owner_matches(SessionStore().load(task_id), os.getpid()):
        raise StandaloneError("standalone owner does not match")
    fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(
            _wire({"mode": MODE, "task_id": task_id, "owner_pid": os.getpid()})
        )
        stream.flush()
        os.fsync(stream.fileno())
    runner = Runner()
    stop = threading.Event()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(endpoint))
        try:
            endpoint.chmod(0o600)
            listener.listen(4)
            listener.settimeout(0.2)
            server = threading.Thread(
                target=_serve, args=(listener, stop, task_id, runner), daemon=True
            )
            server.start()
            return runner.run_step(step, standalone=True).exit_status
        finally:
            stop.set()
            endpoint.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harnessrunner.standalone")
    commands = parser.add_subparsers(dest="command", required=True)
    spawn = commands.add_parser("start")
    spawn.add_argument("--spec", type=Path, required=True)
    status = commands.add_parser("state")
    status.add_argument("--task-id", required=True)
    status.add_argument("--request-id", required=True)
    owner = commands.add_parser("_owner")
    owner.add_argument("task_id")
    args = parser.parse_args(argv)
    try:
        if args.command == "start":
            with args.spec.open("rb") as stream:
                step = _spec(stream.read(SPEC_LIMIT + 1))
            result = start(step)
        elif args.command == "state":
            result = request_state(args.task_id, args.request_id)
        else:
            return _owner(args.task_id)
    except StandaloneError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, AttributeError):
        print("standalone operation failed", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
