import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = next(
    p
    for p in Path(__file__).resolve().parents
    if (p / "workbench").is_file() and (p / "plugin-pack/install.py").is_file()
)


class WorkbenchHarnessRunnerTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.p = Path(td.name).resolve()
        self.wb = self.p / "workbench"
        shutil.copy2(ROOT / "workbench", self.wb)
        self.wb.chmod(0o755)
        (self.p / "venv/bin").mkdir(parents=True)
        (self.p / "venv/bin/python").symlink_to(Path(sys.executable).resolve())
        for name in (
            "home",
            "profile",
            "tool-bin",
            "memory-bank",
            "tmp",
            "plugin-pack",
        ):
            (self.p / name).mkdir()
        self.cwd = self.p / "cwd"
        (self.cwd / "harnessrunner").mkdir(parents=True)
        (self.cwd / "harnessrunner/standalone.py").write_text("print(1)")
        self.tree = self.p / "plugin-pack/harness-runner"
        (self.tree / "harnessrunner").mkdir(parents=True)
        (self.tree / "harnessrunner/__init__.py").write_text("")
        (self.tree / "harnessrunner/standalone.py").write_text(
            """import json,os,sys;print(json.dumps({'which':'installed','argv':sys.argv,'cwd':os.getcwd(),'isolated':sys.flags.isolated,'dont_write':sys.dont_write_bytecode,'env':dict(os.environ)}))"""
        )

    def run_wb(self, *args, installation_phase=False):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": "/hostile/path",
            "HERMES_HOME": "/hostile/home",
            "HOME": "/hostile/user",
            "MB_SKILLS_ROOT": "/hostile/mb",
        }
        if installation_phase:
            env["WORKBENCH_INSTALL_PHASE"] = "1"
        return subprocess.run(
            [str(self.wb), *args],
            cwd=self.cwd,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def data(self, cp):
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertNotIn("shadow", cp.stdout)
        try:
            return json.loads(cp.stdout.strip().splitlines()[-1])
        except Exception:
            self.fail(f"expected JSON, got stdout={cp.stdout!r} stderr={cp.stderr!r}")

    def test_selected_module_and_sanitized_environment(self):
        d = self.data(self.run_wb("harnessrunner", "--help"))
        self.assertEqual(d["which"], "installed")
        self.assertEqual(d["argv"][-1], "--help")
        self.assertEqual(Path(d["cwd"]), self.cwd)
        self.assertEqual(d["isolated"], 1)
        self.assertTrue(d["dont_write"])
        e = d["env"]
        self.assertEqual(e.get("HERMES_DISABLE_LAZY_INSTALLS"), "1")
        self.assertEqual(e.get("HOME"), str(self.p / "home"))
        self.assertEqual(e.get("HERMES_HOME"), str(self.p / "profile"))
        self.assertEqual(e.get("MB_SKILLS_ROOT"), str(self.p / "memory-bank"))
        self.assertEqual(
            e["PATH"].split(os.pathsep)[:2],
            [str(self.p / "venv/bin"), str(self.p / "tool-bin")],
        )
        for bad in ("/hostile/path", "/hostile/home", "/hostile/user", "/hostile/mb"):
            self.assertNotIn(bad, json.dumps(e))

    def test_only_install_phase_disables_lazy_installs_for_hermes(self):
        executable = self.p / "venv/bin/hermes"
        executable.write_text(
            '#!/bin/sh\nprintf "%s\\n" "${HERMES_DISABLE_LAZY_INSTALLS-unset}"\n'
        )
        executable.chmod(0o700)
        normal = self.run_wb("version")
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertEqual(normal.stdout.strip(), "unset")
        installing = self.run_wb("version", installation_phase=True)
        self.assertEqual(installing.returncode, 0, installing.stderr)
        self.assertEqual(installing.stdout.strip(), "1")

    def test_full_profile_memory_bank(self):
        (self.p / ".workbench-full-profile.json").write_text("{}")
        (self.p / "plugin-pack/runtime/memory-bank").mkdir(parents=True)
        d = self.data(self.run_wb("harnessrunner", "help"))
        self.assertEqual(
            d["env"].get("MB_SKILLS_ROOT"),
            str(self.p / "plugin-pack/runtime/memory-bank"),
        )
        self.assertEqual(d["argv"][-1], "help")

    def test_missing_package_explains_without_hermes_fallback(self):
        shutil.rmtree(self.tree)
        marker = self.p / "hermes-ran"
        script = f"""#!/bin/sh
        touch '{marker}'
        exit 0
        """
        for d in (self.p / "venv/bin", self.p / "tool-bin", self.p):
            (d / "hermes").write_text(script)
            (d / "hermes").chmod(0o755)
        cp = self.run_wb("harnessrunner", "--help")
        msg = (cp.stdout + cp.stderr).lower()
        self.assertNotEqual(cp.returncode, 0)
        self.assertIn("install-runtime harness-runner", msg)
        self.assertFalse(marker.exists())
        self.assertNotIn(chr(34) + "which" + chr(34), cp.stdout)

    def test_pending_full_profile_refuses_before_launch(self):
        (self.p / ".workbench-full-pending").touch()
        cp = self.run_wb("harnessrunner", "--help")
        self.assertNotEqual(cp.returncode, 0)
        self.assertNotIn(chr(34) + "which" + chr(34), cp.stdout)


class CatalogTest(unittest.TestCase):
    def test_catalog_entry_is_separate_and_not_in_full_selection(self):
        m = runpy.run_path(str(ROOT / "plugin-pack/install.py"))
        cat = m["CAT"]
        regs = json.dumps(cat["registrations"], sort_keys=True)
        entry = next(
            e
            for e in cat["separate"]["standalone-runtime"]
            if e.get("name") == "harness-runner"
        )
        self.assertEqual(entry["path"], "standalone/harness-runner")
        self.assertNotIn("harness-runner", regs)
        self.assertNotIn("standalone/harness-runner", regs)
        sel = m["BASE"]["full_selection"]()["plugins_requested_without_enable"]
        self.assertEqual(len(sel), 26)
        self.assertNotIn("harness-runner", sel)


class InstallHarnessRuntimeTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.p = Path(td.name).resolve()
        (self.p / "plugin-pack").mkdir()
        (self.p / "tmp").mkdir()
        self.dist = self.p / "dist"
        self.src = self.dist / "standalone/harness-runner"
        self.rel = Path("harnessrunner/standalone.py")
        self.good = b"print(1)"
        (self.src / self.rel).parent.mkdir(parents=True)
        (self.src / self.rel).write_bytes(self.good)
        self.install = runpy.run_path(str(ROOT / "plugin-pack/install.py"))
        self.fn = self.install["install_harness_runtime"]
        self.g = self.fn.__globals__
        self.old = (self.g.get("HERE"), self.g.get("FILES"))
        self.g["HERE"] = self.dist
        old = self.old[1] or {}
        key = next((k for k in old if str(k).endswith(str(self.rel))), None)
        key = key or "standalone/harness-runner/harnessrunner/standalone.py"
        self.g["FILES"] = {key: hashlib.sha256(self.good).hexdigest()}
        if Path(key) != self.src / self.rel:
            (self.dist / key).parent.mkdir(parents=True, exist_ok=True)
            (self.dist / key).write_bytes(self.good)
        self.addCleanup(
            lambda: (
                self.g.__setitem__("HERE", self.old[0]),
                self.g.__setitem__("FILES", self.old[1]),
            )
        )

    def test_atomic_idempotent_and_tamper_safe(self):
        store = self.p / "plugin-pack"
        cfg = store / "config.json"
        cfg.write_bytes(b"keep")
        keep = self.p / "tmp/keep"
        keep.write_text("x")
        dst = store / "harness-runner"
        self.fn(self.p, store)
        self.assertEqual((dst / self.rel).read_bytes(), self.good)
        self.assertEqual(cfg.read_bytes(), b"keep")
        self.assertEqual([x.name for x in (self.p / "tmp").iterdir()], ["keep"])
        self.fn(self.p, store)
        self.assertEqual((dst / self.rel).read_bytes(), self.good)
        (dst / self.rel).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            self.fn(self.p, store)
        self.assertEqual((dst / self.rel).read_bytes(), b"tampered")
        (dst / self.rel).write_bytes(self.good)
        (self.src / self.rel).write_bytes(b"modified")
        with self.assertRaises(ValueError):
            self.fn(self.p, store)
        self.assertEqual((dst / self.rel).read_bytes(), self.good)
        self.assertEqual(cfg.read_bytes(), b"keep")
        self.assertEqual([x.name for x in (self.p / "tmp").iterdir()], ["keep"])
