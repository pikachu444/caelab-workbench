"""WB-03 checks at the real gate and Workbench worker boundaries."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from caelab import jobs, project as project_files
from caelab.native import radioss
from test_radioss_runs import _project, _wait, radioss_probe  # noqa: F401
from test_radioss_runs import FIXTURES


def observe_batches(monkeypatch):
    launches = []
    popen = subprocess.Popen

    def observe(argv, *args, **kwargs):
        for arg in argv:
            if isinstance(arg, str) and arg.startswith('{"converter_batch"'):
                manifest = Path(json.loads(arg)["converter_batch"])
                launches.append(json.loads(manifest.read_text(encoding="utf-8"))["steps"])
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    return launches


@pytest.fixture
def unbudgeted_output_reads(monkeypatch):
    reads = []
    original = project_files.file_revision

    def observe(path):
        name = Path(path).name
        if name.endswith((".rst", "A001")):
            reads.append(name)
        return original(path)

    monkeypatch.setattr(project_files, "file_revision", observe)
    return reads


@pytest.mark.parametrize("frame_count", [2, 6, 11])
def test_one_owned_gate_converts_every_animation_and_history(tmp_path, monkeypatch, frame_count):
    from test_p0_launcher_and_ux import LEGACY

    launcher = Path(sys.executable)
    monkeypatch.setattr(radioss, "_find_anim_to_vtk", lambda _: launcher)
    monkeypatch.setattr(radioss, "_find_converter", lambda *_: launcher)
    launches = observe_batches(monkeypatch)
    (tmp_path / "crash_0001.out").write_text("INTERNAL ENERGY = 24\n", encoding="ascii")
    for index in range(1, frame_count + 1):
        (tmp_path / f"crashA{index:03d}").write_text(f"print({LEGACY!r})\n", encoding="ascii")
    csv_bytes = b'"time","INTERNAL ENERGY","\xb0 var 24"\n0,10,\n1,12,1\n'
    history_program = f"from pathlib import Path\nPath('history.csv').write_bytes({csv_bytes!r})\n"
    (tmp_path / "crashT01").write_text(history_program, encoding="ascii")

    result = radioss.collect_radioss_results(tmp_path)

    batch, = launches
    assert len(batch) == frame_count + 1
    assert batch[-1]["argv"][1:] == ["inT01", "history"]
    assert result["status"] == "readable"
    assert len(result["frames"]) == frame_count
    assert result["history"]["sources"][0]["series"] == [
        {"column_index": 1, "name": "INTERNAL ENERGY", "values": [10.0, 12.0]},
        {"column_index": 2, "name": "\ufffd var 24", "values": [None, 1.0]},
    ]
    assert not list(tmp_path.glob(".rad-convert-*"))


def test_conversion_timeout_keeps_successful_solver_receipt(tmp_path, monkeypatch, radioss_probe,
                                                            unbudgeted_output_reads):
    from caelab.native.operations import plan_conversion

    wb, project, node = _project(tmp_path, FIXTURES / "tetra" / "tetcase_0000.rad")
    monkeypatch.setattr(radioss, "_find_anim_to_vtk", lambda _: Path(sys.executable))
    monkeypatch.setattr(jobs, "POST_CONVERSION_TIMEOUT", 3.0)
    # Advance the worker's clock only after the collector has entered the
    # batch, so startup speed has no effect on which budget is exhausted.
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(jobs, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def expend_budget(folder, steps, *, check_cancelled, **kwargs):
        assert len(steps) == 1
        check_cancelled()
        clock.now = 4.0
        check_cancelled()
        pytest.fail("collector continued past its deadline")

    monkeypatch.setattr(jobs.JobManager, "run_radioss_conversion_batch", staticmethod(expend_budget))
    try:
        submitted = wb.submit_native(project, node.id, timeout=1.0)
        run = _wait(wb, project, submitted.id)

        assert run.state == "completed"
        assert run.returncode == 0 and run.parse_state == "failed"
        assert "결과 변환 제한 시간 3초" in run.error
        assert "계산 제한 시간" not in run.error
        assert [(stage["name"], stage["state"], stage["returncode"]) for stage in run.snapshot["stages"]] == [
            ("starter", "completed", 0), ("engine", "completed", 0),
        ]
        assert unbudgeted_output_reads == []
        raw = run.workdir / "tetcaseA001"
        assert raw.read_bytes().startswith(b"\x00\x01")
        plan = plan_conversion(wb._run_store(project), run.id, "OC-ANIM-1", sys.executable, ["A001"],
                               {"allow_custom_executable": True})
        digest = project_files.file_revision(raw)
        assert run.snapshot["artifacts"][raw.name] == digest
        assert plan["source_artifacts"][0]["sha256"] == digest
    finally:
        assert wb.close()


@pytest.mark.parametrize("stop", ["timeout", "cancel"])
def test_raw_animation_hashing_obeys_postprocessing_stop(tmp_path, monkeypatch, radioss_probe, stop):
    from caelab.native import operations

    wb, project, node = _project(tmp_path, FIXTURES / "tetra" / "tetcase_0000.rad")
    monkeypatch.setattr(radioss, "_find_anim_to_vtk", lambda _: Path(sys.executable))
    monkeypatch.setattr(jobs, "POST_CONVERSION_TIMEOUT", 3)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(jobs, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=time.sleep))
    sha256_file = operations.sha256_file
    batch_started = []

    def hash_animation(path, check):
        assert path.name == "tetcaseA001"
        if stop == "timeout":
            clock.now = 4.0
        else:
            assert wb.cancel_native_run(path.parent.name)
        check()
        return sha256_file(path, check)

    def run_batch(folder, steps, **kwargs):
        batch_started.append(folder)
        return [{"returncode": 1} for _ in steps]

    monkeypatch.setattr(operations, "sha256_file", hash_animation)
    monkeypatch.setattr(jobs.JobManager, "run_radioss_conversion_batch", staticmethod(run_batch))
    try:
        submitted = wb.submit_native(project, node.id)
        run = _wait(wb, project, submitted.id)
        assert batch_started == []
        assert (run.state, run.returncode, run.parse_state) == (
            "completed" if stop == "timeout" else "cancelled", 0, "failed",
        )
        if stop == "timeout":
            assert "결과 변환 제한 시간 3초" in run.error
        assert (run.workdir / "tetcaseA001").is_file()
        assert "tetcaseA001" not in run.snapshot["artifacts"]
    finally:
        assert wb.close()


@pytest.mark.parametrize("stop", ["timeout", "cancel"])
def test_rereview_calculix_does_not_hash_after_postprocessing_stops(tmp_path, monkeypatch, stop):
    from caelab import connections
    from caelab.native import adapter, operations
    from caelab.workbench import Workbench

    wb = Workbench()
    project = wb.new_native_project("CalculiX postprocessing budget")
    node = wb.add_program_node(project, "analysis", "calculix")
    results = wb.add_program_node(project, "results", "prepomax")
    wb.connect_nodes(project, node.id, results.id)
    source = tmp_path / "input.inp"
    source.write_text("*HEADING\nCalculiX probe\n", encoding="ascii")
    wb.set_node_file(project, node.id, source)
    wb.save_native_project(project, tmp_path / "project.json")
    spec = next(spec for spec in connections.PROGRAMS if spec.id == "calculix")
    prepomax = next(spec for spec in connections.PROGRAMS if spec.id == "prepomax")
    monkeypatch.setattr(wb, "programs", lambda: [
        connections.ProgramStatus(spec, sys.executable), connections.ProgramStatus(prepomax, sys.executable),
    ])
    program = "from pathlib import Path; Path('model.frd').write_bytes(b'opaque results')"
    monkeypatch.setattr(connections, "calculix_run_request", lambda status, cwd: connections.LaunchRequest(
        [sys.executable, "-c", program], cwd, dict(os.environ), spec.id))
    clock = SimpleNamespace(offset=0.0)
    monkeypatch.setattr(jobs, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + clock.offset,
                                                     sleep=time.sleep))
    monkeypatch.setattr(jobs, "POST_CONVERSION_TIMEOUT", 3.0)
    reads = []
    sha256_file = operations.sha256_file

    def observe(path, *args):
        if path.name == "model.frd":
            reads.append(path)
        return sha256_file(path, *args)

    def stop_collection(self, workdir, *, check_cancelled):
        if stop == "cancel":
            assert wb.cancel_native_run(workdir.name)
        else:
            clock.offset = 4.0
        check_cancelled()
        pytest.fail("result collection continued after its stop")

    monkeypatch.setattr(operations, "sha256_file", observe)
    monkeypatch.setattr(adapter.CalculiXAdapter, "collect_results", stop_collection)
    try:
        submitted = wb.submit_native(project, node.id)
        run = _wait(wb, project, submitted.id)
        assert (run.state, run.returncode, run.parse_state) == (
            "cancelled" if stop == "cancel" else "completed", 0, "failed",
        )
        raw_frd = run.workdir / "model.frd"
        assert raw_frd.read_bytes() == b"opaque results"
        assert reads == []
        launches = []
        monkeypatch.setattr(wb.jobs, "launch", lambda request: launches.append(request))
        wb.open_native_results(project, results.id)
        request, = launches
        assert request.argv[-2:] == ["-f", str(raw_frd)]
        assert any("FRD" in warning and "SHA-256" in warning for warning in run.result["warnings"])
        # A byte-for-byte copy (as project Save As makes) keeps size and mtime.
        import shutil
        copied = tmp_path / "saved-as.frd"
        shutil.copy2(raw_frd, copied)
        os.replace(copied, raw_frd)
        wb.open_native_results(project, results.id)
        assert len(launches) == 2
        launches.pop()
        raw_frd.write_bytes(b"changed since the solver exited")
        with pytest.raises(ValueError, match="변경"):
            wb.open_native_results(project, results.id)
        assert launches == [request]
    finally:
        assert wb.close()


@pytest.mark.parametrize("converter_found", [False, True])
def test_conversion_failure_keeps_successful_solver_receipt(tmp_path, monkeypatch, radioss_probe, converter_found):
    wb, project, node = _project(tmp_path, FIXTURES / "tetra" / "tetcase_0000.rad")
    # Python reports a failed exit when handed the opaque animation probe.
    monkeypatch.setattr(radioss, "_find_anim_to_vtk", lambda _: Path(sys.executable) if converter_found else None)
    try:
        submitted = wb.submit_native(project, node.id)
        run = _wait(wb, project, submitted.id)
        assert (run.state, run.returncode, run.parse_state) == ("completed", 0, "partial")
        assert run.error.startswith("결과 변환 실패:")
        assert ("CONVERTER_EXIT" if converter_found else "anim_to_vtk executable was not found") in run.error
        assert "tetcaseA001" in run.snapshot["artifacts"]
    finally:
        assert wb.close()


def test_cancel_during_conversion_stops_converter_descendant(tmp_path, monkeypatch, radioss_probe,
                                                            unbudgeted_output_reads):
    wb, project, node = _project(tmp_path, FIXTURES / "tetra" / "tetcase_0000.rad")
    monkeypatch.setattr(radioss, "_find_anim_to_vtk", lambda _: Path(sys.executable))
    original_step = radioss._conversion_step
    heartbeat_code = (
        "from pathlib import Path\nimport time\n"
        "while True:\n"
        " with Path('conversion-heartbeat').open('ab') as output:\n  output.write(b'.')\n"
        " time.sleep(0.02)\n"
    )
    converter_code = (
        f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {heartbeat_code!r}]).wait()"
    )

    def waiting_converter(argv, cwd, stdout, output):
        return original_step([sys.executable, "-c", converter_code], cwd, stdout, output)

    monkeypatch.setattr(radioss, "_conversion_step", waiting_converter)
    try:
        submitted = wb.submit_native(project, node.id)
        heartbeat = submitted.workdir / "conversion-heartbeat"
        deadline = time.monotonic() + 10
        while not heartbeat.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert heartbeat.is_file()
        assert wb.cancel_native_run(submitted.id)
        run = _wait(wb, project, submitted.id)
        assert (run.state, run.returncode, run.parse_state) == ("cancelled", 0, "failed")
        assert all(stage["state"] == "completed" for stage in run.snapshot["stages"])
        before = heartbeat.read_bytes()
        time.sleep(0.15)
        assert heartbeat.read_bytes() == before
        assert unbudgeted_output_reads == []
        assert not list(run.workdir.glob(".rad-convert-*"))
    finally:
        assert wb.close()


def test_review_oversize_converter_output_only_fails_its_step(tmp_path, monkeypatch):
    from caelab.native import converters
    from test_p0_launcher_and_ux import LEGACY

    monkeypatch.setattr(radioss, "_find_anim_to_vtk", lambda _: Path(sys.executable))
    monkeypatch.setattr(converters, "GUNZIP_LIMIT", 1024)
    launches = observe_batches(monkeypatch)
    (tmp_path / "source_0001.out").write_text("INTERNAL ENERGY = 24\n", encoding="ascii")
    for index in (1, 2, 3):
        code = "print('x' * 2048)" if index == 2 else f"print({LEGACY!r})"
        (tmp_path / f"sourceA{index:03}").write_text(code, encoding="ascii")

    result = radioss.collect_radioss_results(tmp_path)

    batch, = launches
    assert len(batch) == 3
    assert [frame["name"] for frame in result["frames"]] == ["sourceA001", "sourceA003"]
    assert result["status"] == "partial"
    error, = result["conversion_errors"]
    assert "sourceA002" in error and "size limit" in error
    assert (tmp_path / "sourceA002").is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows nested converter jobs")
def test_rereview_oversize_step_stops_its_tree_before_next_step(tmp_path, monkeypatch):
    from caelab.native import converters
    from test_p0_launcher_and_ux import LEGACY

    monkeypatch.setattr(radioss, "_find_anim_to_vtk", lambda _: Path(sys.executable))
    monkeypatch.setattr(converters, "GUNZIP_LIMIT", 1024)
    launches = observe_batches(monkeypatch)
    (tmp_path / "source_0001.out").write_text("INTERNAL ENERGY = 24\n", encoding="ascii")
    heartbeat = (
        "from pathlib import Path\nimport time\n"
        "while True:\n"
        " with Path('heartbeat').open('ab') as out: out.write(b'.')\n"
        " time.sleep(.02)\n"
    )
    oversized = (
        "from pathlib import Path\nimport subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {heartbeat!r}])\n"
        "while not Path('heartbeat').is_file(): time.sleep(.02)\n"
        "print('x' * 2048, flush=True)\n"
        "time.sleep(30)\n"
    )
    next_step = (
        "from pathlib import Path\nimport time\n"
        "heartbeat = Path('heartbeat')\n"
        "size_before = heartbeat.stat().st_size\n"
        "time.sleep(.4)\n"
        "assert heartbeat.stat().st_size == size_before, 'previous converter descendant still writes'\n"
        f"print({LEGACY!r})\n"
    )
    (tmp_path / "sourceA001").write_text(oversized, encoding="ascii")
    (tmp_path / "sourceA002").write_text(next_step, encoding="ascii")

    result = radioss.collect_radioss_results(tmp_path)

    batch, = launches
    assert len(batch) == 2
    assert [frame["name"] for frame in result["frames"]] == ["sourceA002"]
    error, = result["conversion_errors"]
    assert "sourceA001" in error and "size limit" in error


@pytest.mark.skipif(sys.platform != "win32", reason="Windows nested converter jobs")
def test_successful_windows_converter_waits_for_csv_written_by_descendant(tmp_path, monkeypatch):
    monkeypatch.setattr(radioss, "_find_converter", lambda *_: Path(sys.executable))
    csv_bytes = b'"time","INTERNAL ENERGY"\n0,10\n1,12\n'
    writer = f"import time; from pathlib import Path; time.sleep(.6); Path('history.csv').write_bytes({csv_bytes!r})"
    wrapper = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {writer!r}])"
    (tmp_path / "sourceT01").write_text(wrapper, encoding="ascii")
    (tmp_path / "source_0001.out").write_text("INTERNAL ENERGY = 12\n", encoding="ascii")

    result = radioss.collect_radioss_results(tmp_path)

    assert result["conversion_errors"] == []
    history, = result["history"]["sources"]
    assert (tmp_path / history["csv_file"]).read_bytes() == csv_bytes


def test_failed_converter_with_lingering_helper_does_not_hold_the_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(radioss, "_find_converter", lambda *_: Path(sys.executable))
    helper = "import time; time.sleep(60)"
    wrapper = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {helper!r}]); sys.exit(9)"
    (tmp_path / "sourceT01").write_text(wrapper, encoding="ascii")
    (tmp_path / "source_0001.out").write_text("INTERNAL ENERGY = 12\n", encoding="ascii")

    started = time.monotonic()
    result = radioss.collect_radioss_results(tmp_path)

    assert time.monotonic() - started < 20
    assert result["conversion_errors"]


@pytest.mark.parametrize("title,second_local", [
    ('Gauge "Left", local var 24', False),
    ('Panel 3", right', False),
    ('Gages "left","right"', False),
    ('Gages "left","right"', True),
])
def test_review_history_preserves_unescaped_quotes_and_global_samples(tmp_path, monkeypatch, title, second_local):
    monkeypatch.setattr(radioss, "_find_converter", lambda *_: Path(sys.executable))
    header = f'"time","INTERNAL ENERGY","KINETIC ENERGY","{title}"'
    data = f'{header},"Panel"\n0,10,4,2,5\n1,12,3,3,6\n' if second_local else f'{header}\n0,10,4,2\n1,12,3,3\n'
    csv_bytes = data.encode("ascii")
    history_program = f"from pathlib import Path\nPath('history.csv').write_bytes({csv_bytes!r})\n"
    (tmp_path / "sourceT01").write_text(history_program, encoding="ascii")
    (tmp_path / "source_0001.out").write_text("INTERNAL ENERGY = 12\n", encoding="ascii")

    result = radioss.collect_radioss_results(tmp_path)

    history, = result["history"]["sources"]
    assert history["time"] == [0, 1]
    assert history["series"][:2] == [
        {"column_index": 1, "name": "INTERNAL ENERGY", "values": [10, 12]},
        {"column_index": 2, "name": "KINETIC ENERGY", "values": [4, 3]},
    ]
    if second_local:
        assert history["series"][2:] == [
            {"column_index": 3, "name": "Column 3", "values": [2, 3]},
            {"column_index": 4, "name": "Column 4", "values": [5, 6]},
        ]
    else:
        assert history["series"][2:] == [{"column_index": 3, "name": title, "values": [2, 3]}]
    assert (tmp_path / history["csv_file"]).read_bytes() == csv_bytes
