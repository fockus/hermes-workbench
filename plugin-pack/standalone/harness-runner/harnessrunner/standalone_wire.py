"""Socket wire helpers for standalone harness execution."""

from __future__ import annotations

import ctypes
import json
import os
import socket
import stat
import struct
import sys
import time
from pathlib import Path

RPC_TIMEOUT = 10.0

# ABI Apple <sys/un.h>: локальный уровень сокета и запрос peer PID.
SOL_LOCAL = 0
LOCAL_PEERPID = 2
PEERCRED = struct.Struct("iII")


class StandaloneError(ValueError):
    """The local route cannot start or return fresh Pi state."""


def _peer(sock: socket.socket) -> tuple[int, int]:
    if sys.platform == "darwin":
        pid = sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID)
        if pid <= 0:
            raise OSError("invalid peer pid")
        libc = ctypes.CDLL(None, use_errno=True)
        getpeereid = libc.getpeereid
        getpeereid.argtypes = [
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        ]
        getpeereid.restype = ctypes.c_int
        uid = ctypes.c_uint()
        gid = ctypes.c_uint()
        if getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)) == -1:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        return pid, uid.value
    pid, uid, _ = PEERCRED.unpack(
        sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED.size)
    )
    return pid, uid


def _recv(sock: socket.socket, limit: int) -> dict:
    deadline = time.monotonic() + RPC_TIMEOUT
    data = bytearray()
    while len(data) < limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock.settimeout(remaining)
        chunk = sock.recv(min(4096, limit - len(data)))
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in chunk:
            if data.endswith(b"\n") and data.count(b"\n") == 1:
                try:
                    value = json.loads(data)
                except RecursionError as exc:
                    raise StandaloneError("invalid standalone RPC frame") from exc
                if isinstance(value, dict):
                    return value
            break
    raise StandaloneError("invalid standalone RPC frame")


def _wire(value: dict) -> bytes:
    return json.dumps(value, allow_nan=False, separators=(",", ":")).encode() + b"\n"


def _owned_file(path: Path, file_type) -> None:
    info = path.lstat()
    if (
        not file_type(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise StandaloneError("invalid standalone owner record or socket")
