"""Fixtures shared by the runner tests under tests/runtime/."""
import pytest
from rt_support import assert_passed, assert_pinned_pytest, hermes_pytest_run


@pytest.fixture(scope="session")
def warm_install(tmp_path_factory, hermes_runtime):
    """The resolved generation of a test-owned cache that one hermes-pytest.sh run installed and published."""
    root = tmp_path_factory.mktemp("warm")
    assert_passed(hermes_pytest_run(root, root / "cache"))
    return assert_pinned_pytest(root / "cache")
