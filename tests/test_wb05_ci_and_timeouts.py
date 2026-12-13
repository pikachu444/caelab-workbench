"""Windows product matrix and configurable test time budgets."""

from pathlib import Path

import pytest
import yaml

from timeout_helpers import scaled_timeout


def test_windows_product_ci_runs_offscreen_and_checks_deep_paths():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/product-tests.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    expected_python = {"3.11", "3.12", "3.13"}
    assert set(jobs["product"]["strategy"]["matrix"]["python"]) == expected_python
    windows = jobs["product-windows"]
    assert windows["runs-on"] == "windows-latest"
    assert set(windows["strategy"]["matrix"]["python"]) == expected_python
    assert 0 < windows["timeout-minutes"] <= 45
    assert workflow["env"]["QT_QPA_PLATFORM"] == "offscreen"
    assert float(windows["env"]["CAELAB_TEST_TIMEOUT_SCALE"]) >= 1.0
    for backend in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        assert windows["env"][backend] == "1"

    commands = [step["run"] for step in windows["steps"] if "run" in step]
    regression, = (cmd for cmd in commands if "python -m pytest" in cmd)
    assert "-n 4 --dist loadfile" in regression
    assert "-o faulthandler_timeout=${{ matrix.dump_after }}" in regression
    cases = windows["strategy"]["matrix"]["include"]
    assert len(cases) == len(expected_python)
    delays = {entry["python"]: entry["dump_after"] for entry in cases}
    assert delays == {"3.11": 900, "3.12": 120, "3.13": 120}
    # Four consecutive waits belong to the same Prony workflow test.
    assert delays["3.11"] > (30 + 240 + 60 + 60) * float(windows["env"]["CAELAB_TEST_TIMEOUT_SCALE"])
    deep_job = jobs["windows-deep-paths"]
    assert deep_job["runs-on"] == "windows-latest"
    assert 0 < deep_job["timeout-minutes"] <= 25
    assert any(step.get("with", {}).get("python-version") == "3.13" for step in deep_job["steps"])
    deep, = (step["run"] for step in deep_job["steps"] if "--basetemp" in step.get("run", ""))
    assert ".PadRight(118," in deep and "$base.Length -ne 118" in deep
    assert "'--basetemp', $base" in deep
    assert "'faulthandler_timeout=120'" in deep
    for module in (
        "test_wb02_windows_long_paths", "test_material_service", "test_material_prony_trs", "test_material_study_gui",
        "test_mdo_phase3_service", "test_mdo_phase3_gui", "test_multipart_assembly_usecases",
    ):
        assert f"tests/{module}.py" in deep
    assert "-k test_uc3_elastomer_gasket_prony_wlf_material_study" in deep


@pytest.mark.parametrize(("setting", "expected"), [
    (None, 8.0), ("", 8.0), ("bogus", 8.0), ("nan", 8.0), ("inf", 8.0),
    ("-2", 8.0), ("0.5", 8.0), ("1.0", 8.0), ("1.25", 10.0), ("2.5", 20.0),
    ("1e308", 8.0),
])
def test_timeout_scale_stays_finite_and_at_least_the_default(monkeypatch, setting, expected):
    if setting is None:
        monkeypatch.delenv("CAELAB_TEST_TIMEOUT_SCALE", raising=False)
    else:
        monkeypatch.setenv("CAELAB_TEST_TIMEOUT_SCALE", setting)
    assert scaled_timeout(8.0) == expected
