"""How hermes-python.sh reads and runs `hermes --print-runtime-command`: decoding and structure."""
import json
import os
import subprocess

from rt_support import (HERMES_PYTHON_SH, UNREADABLE_PHRASE, fake_hermes_env, probe, run, runtime_command_with,
                        shell_script)


def test_hermes_python_escaped_unicode_interpreter_path_decoded_and_used(hermes_runtime, tmp_path):
    marker = tmp_path / "interpreter-used"
    interpreter = shell_script(tmp_path / "intérprète ü" / "python3",
                               f'touch "{marker}"\nexec "{hermes_runtime["python"]}" "$@"\n')
    output = runtime_command_with(python=interpreter)
    assert "\\u00e9" in output  # json.dumps escapes non-ASCII: the runner must decode it

    seen = probe(tmp_path, "print(json.dumps({'ok': True}))", env=fake_hermes_env(tmp_path, output))

    assert seen == {"ok": True}
    assert marker.exists()


def test_hermes_python_runtime_prelude_without_bootstrap_refused_before_user_code(hermes_runtime, tmp_path):
    script = tmp_path / "noop.py"
    script.write_text("print('user code ran')\n")
    output = runtime_command_with(lambda code: code.replace("import hermes_bootstrap; ", ""))

    proc = run(HERMES_PYTHON_SH, script, env=fake_hermes_env(tmp_path, output))

    assert proc.returncode != 0
    assert "user code ran" not in proc.stdout
    assert "Traceback" not in proc.stderr, proc.stderr
    assert "did not load hermes_bootstrap" in proc.stderr


def test_hermes_python_interpreter_path_ending_in_newline_printed_and_used_byte_exact(hermes_runtime, tmp_path):
    marker = tmp_path / "interpreter-used"
    interpreter = shell_script(tmp_path / "interp" / "python3\n",
                               f'touch "{marker}"\nexec "{hermes_runtime["python"]}" "$@"\n')
    env = fake_hermes_env(tmp_path, runtime_command_with(python=interpreter))

    printed = subprocess.run(["bash", str(HERMES_PYTHON_SH), "--print-interpreter"], env=env, capture_output=True,
                             timeout=60)
    marker.unlink(missing_ok=True)
    seen = probe(tmp_path, "print(json.dumps({'ok': True}))", env=env)

    assert printed.returncode == 0, printed.stderr
    assert printed.stdout == os.fsencode(interpreter) + b"\n"
    assert seen == {"ok": True}
    assert marker.exists()


def test_hermes_python_print_interpreter_refuses_a_malformed_runtime_command(hermes_runtime, tmp_path):
    output = json.dumps([hermes_runtime["python"], "-I"]) + "\n"  # an interpreter, but no -c code

    proc = run(HERMES_PYTHON_SH, "--print-interpreter", env=fake_hermes_env(tmp_path, output))

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stdout == ""
    assert proc.stderr.strip().splitlines() == [f"hermes-python.sh: {UNREADABLE_PHRASE} from 'hermes --print-runtime-command'"]
