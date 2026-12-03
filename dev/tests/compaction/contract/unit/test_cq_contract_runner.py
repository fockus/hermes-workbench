"""The runner reports a missing product as the declared red and lets every other failure surface."""
import cq_contract as cq
import pytest


def test_run_missing_product_module_reports_absent(tmp_path):
    with pytest.raises(AssertionError, match=r"^CONTRACT REQ-999 violated: cq_no_such_pkg\.engine is absent"):
        cq.run("REQ-999", lambda p, tmp: [], {"engine": "cq_no_such_pkg.engine"}, tmp_path)


def test_run_missing_product_file_reports_absent(tmp_path):
    with pytest.raises(AssertionError, match=r"keep-going/cq_no_such_file\.py is absent"):
        cq.run("REQ-999", lambda p, tmp: [], {"watchdog": "keep-going/cq_no_such_file.py"}, tmp_path)


def test_run_present_product_applies_the_check(tmp_path):
    cq.run("REQ-999", lambda p, tmp: [], {"json": "json"}, tmp_path)
    with pytest.raises(AssertionError, match=r"^CONTRACT REQ-999 violated: wrong outcome$"):
        cq.run("REQ-999", lambda p, tmp: ["wrong outcome"], {"json": "json"}, tmp_path)


def test_load_foreign_import_error_raises_not_absent(tmp_path, monkeypatch):
    package = tmp_path / "cq_broken_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import cq_missing_dependency_xyz\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError, match="cq_missing_dependency_xyz"):
        cq.load({"engine": "cq_broken_pkg.engine"})
