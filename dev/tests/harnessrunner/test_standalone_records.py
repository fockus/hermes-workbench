import dataclasses
import os
from pathlib import Path

import pytest
from harnessrunner.api import Runner
from harnessrunner.store import SessionStore
from hr_steps import make_spec


@pytest.mark.parametrize("corruption", ["invalid_json", "injected_os_error"])
def test_standalone_record_admission_is_fail_closed(
    corruption, fake_bin, tmp_path, monkeypatch
):
    harness_dir = Path(os.environ["HERMES_HOME"]) / "harness"
    harness_dir.mkdir(parents=True, exist_ok=True)
    (harness_dir / "pi.yaml").write_text(
        "oauth_allowlist: [openai]\npaid_api_allowlist: []\nfallback_chain: []\n"
    )
    fake_bin.install(
        "pi",
        auth={
            "openai": {
                "status": "ready",
                "provider": "openai",
                "authType": "oauth",
            }
        },
    )

    step = make_spec(tmp_path, harness="pi", model="openai/gpt-6.2-sol")
    store = SessionStore()
    store.save(step.task_id, mode="standalone", state="reserved")
    target = store.path(step.task_id)

    if corruption == "invalid_json":
        target.write_text("{")
    else:
        original_read_text = Path.read_text

        def read_text(self, *args, **kwargs):
            if self == target:
                raise OSError("injected read failure")
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

    with pytest.raises(ValueError, match="^step record is unreadable$"):
        Runner().run_step(step)
    with pytest.raises(ValueError, match="^step record is unreadable$"):
        Runner().resume(step.task_id)
    assert fake_bin.runs("pi") == []

    fresh = dataclasses.replace(step, task_id="fresh-native")
    result = Runner().run_step(fresh)
    assert result.exit_status == 0
    assert len(fake_bin.runs("pi")) == 1
