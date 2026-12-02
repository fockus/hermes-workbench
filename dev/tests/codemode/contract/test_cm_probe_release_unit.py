"""The REQ-034 probe (hardening G10): its script thread ends inside the bench, so nothing it does
lands after the bench restored HOME and HERMES_HOME (judge-D: it once wrote ~/.hermes/codemode)."""

import sys
import threading

import pytest


@pytest.fixture
def product_modules():
    """The bench imports codemode afresh (it is built for one checker per process): put back the
    modules the rest of this run imported, so they keep one package."""
    kept = {n: m for n, m in sys.modules.items() if n == "codemode" or n.startswith("codemode.")}
    yield
    for name in [n for n in sys.modules if n == "codemode" or n.startswith("codemode.")]:
        del sys.modules[name]
    sys.modules.update(kept)


def test_req_034_probe_leaves_no_script_thread_behind(tmp_path, monkeypatch, hermes, product_modules):
    import cm_probe_dispatch as probe

    before = set(threading.enumerate())
    probe.observe_req_034(tmp_path, monkeypatch)
    left = [t.name for t in threading.enumerate() if t not in before and t.is_alive() and "(run)" in t.name]

    assert left == []
