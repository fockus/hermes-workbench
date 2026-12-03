"""code-mode tests. Hermes-bound ones run through `scripts/hermes-pytest.sh` (its prelude and
`tests/conftest.py` put the Hermes checkout on sys.path); Monty-bound ones need the interpreter's
`codemode/.deps/cp<XY>` folder, which `scripts/codemode-deps.sh` installs. A missing prerequisite
fails the test and names the command; it never skips.

HOME and HERMES_HOME point into tmp_path, set in-process only (in the runner's environment they
would make the Hermes bootstrap install its dependencies there). The folder name differs from the
contract bench's own `home`/`hermes` folders, which live under the same tmp_path.
"""

import importlib
import sys
from types import SimpleNamespace

import pytest

HERMES_MODULES = ("model_tools", "tools.registry", "agent.tool_dispatch_helpers", "agent.tool_executor",
                  "hermes_cli.plugins_context")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """No test reaches the network: every DNS lookup and every non-Unix socket connect, on any
    thread, is refused and recorded, and a test that attempted one fails at teardown (a refusal
    a caller swallows must not pass silently)."""
    import socket

    denied: list[str] = []

    def refuse(what: str) -> OSError:
        denied.append(what)
        return OSError("network access is blocked in code-mode tests: %s" % what)

    def getaddrinfo(host, port, *args, **kwargs):
        raise refuse("getaddrinfo(%r, %r)" % (host, port))

    def guarded(original):
        def connect(self, address, *args):
            if self.family != getattr(socket, "AF_UNIX", None):
                raise refuse("connect(%r)" % (address,))
            return original(self, address, *args)
        return connect

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guarded(socket.socket.connect_ex))
    yield denied
    if denied:
        pytest.fail("the test attempted network access: %s" % "; ".join(denied), pytrace=False)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "cm-isolated-home"
    hermes_home = home / ".hermes"
    hermes_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


def _forget_foreign_clients() -> None:
    """Drop every loaded pydantic_monty module and activation that is not the real installation's."""
    from pathlib import Path

    real = str((Path(__file__).resolve().parents[2] / "codemode" / ".deps" / ("cp%d%d" % sys.version_info[:2]))
               .resolve())
    for name, module in list(sys.modules.items()):
        if name.split(".")[0] == "pydantic_monty" and not (getattr(module, "__file__", None) or "").startswith(real):
            del sys.modules[name]
    deps = sys.modules.get("codemode.deps")  # absent while a stock-loader test holds the repo off sys.path
    if deps is None:
        return
    deps._ACTIVE[:] = [e for e in deps._ACTIVE if str(e[0].resolve()) == real]


@pytest.fixture(autouse=True)
def monty_client_state():
    """deps.activate() imports the client and keeps it: a fake folder a test activated (and any
    module monkeypatch restored after it) never reaches the next test; the real client stays."""
    _forget_foreign_clients()
    yield
    _forget_foreign_clients()


@pytest.fixture
def hermes():
    """The Hermes modules code-mode builds on; a missing one fails the test."""
    loaded = {}
    for name in HERMES_MODULES:
        try:
            loaded[name] = importlib.import_module(name)
        except ImportError as exc:
            pytest.fail("PREREQUISITE MISSING: Hermes module %s is not importable (%r); run the test through "
                        "scripts/hermes-pytest.sh" % (name, exc), pytrace=False)
    return loaded


@pytest.fixture
def monty():
    """``pm``: pydantic_monty from this interpreter's deps folder (appended to sys.path by
    codemode.deps); ``binary``: the worker binary of that folder."""
    from codemode import deps

    found = deps.activate()
    if not found.ok:
        which = "hermes" if "hermes_bootstrap" in sys.modules else "python"
        pytest.fail("PREREQUISITE MISSING: %s; run `bash scripts/codemode-deps.sh %s`" % (found.problem, which),
                    pytrace=False)
    return SimpleNamespace(pm=importlib.import_module("pydantic_monty"), binary=found.binary)


@pytest.fixture
def fake_tools(hermes):
    from cm_fakes import FakeTools

    tools = FakeTools()
    yield tools
    tools.close()
