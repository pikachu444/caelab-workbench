"""Independent W3 run-boundary checks.

Snapshot checks use authored native bytes. Lifecycle probes explicitly simulate
solver processes. The opt-in checks run the installed official solver through
Workbench; they do not claim engineering validation of the two small fixtures.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import struct
import sys
import time
from types import SimpleNamespace

import pytest

from timeout_helpers import scaled_timeout

from caelab.workbench import Workbench
from caelab.connections import PROGRAMS, LaunchRequest, ProgramStatus


FIXTURES = Path(__file__).parent / "fixtures" / "radioss_runs"


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _input_pair(directory, newline=b"\n"):
    directory.mkdir(parents=True, exist_ok=True)
    starter = directory / "independent_case_0000.rad"
    starter.write_bytes(newline.join([
        b"#RADIOSS STARTER", b"/BEGIN", b"independent_case", b"      2024",
        b"                  Mg                  mm                   s",
        b"                  Mg                  mm                   s",
        b"# user trailing spaces  ", b"#include nested/part.inc", b"/END", b"",
    ]))
    starter.with_name("independent_case_0001.rad").write_bytes(newline.join([
        b"#RADIOSS ENGINE", b"/RUN/independent_case/1", b"1e-6", b"/ANIM/DT", b"0 5e-7", b"",
    ]))
    (directory / "nested").mkdir()
    (directory / "nested" / "part.inc").write_bytes(newline.join([
        b"# nested include uses solver cwd", b"#include material.inc", b"#enddata",
        b"#include absent_after_enddata.inc", b"",
    ]))
    (directory / "material.inc").write_bytes(newline.join([
        b"/MAT/LAW1/413", b"Independent material", b"             7.8e-09",
        b"              210000                 0.3", b"",
    ]))
    # This is deliberately not the target of the nested #include.
    (directory / "nested" / "material.inc").write_bytes(b"WRONG parent-relative target\n")
    return starter


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["LF", "CRLF"])
def test_rad_snapshot_preserves_names_bytes_root_cwd_and_enddata(tmp_path, newline):
    from caelab.native.input_snapshot import snapshot_radioss_input

    source = _input_pair(tmp_path / "source with spaces", newline)
    run_dir = tmp_path / "owned run"
    snapshot = snapshot_radioss_input(source, run_dir)
    expected = {source.name, "independent_case_0001.rad", "nested/part.inc", "material.inc"}
    assert snapshot["execution_input"] == source.name
    assert snapshot["engine_input"] == "independent_case_0001.rad"
    assert snapshot["run_name"] == "independent_case"
    assert {item["execution_path"] for item in snapshot["files"]} == expected
    for item in snapshot["files"]:
        original = Path(item["source_path"])
        assert (run_dir / item["execution_path"]).read_bytes() == original.read_bytes()
        assert (run_dir / item["source_copy"]).read_bytes() == original.read_bytes()
        assert item["original_sha256"] == item["execution_sha256"] == _sha(original)
    original_snapshot = (run_dir / "material.inc").read_bytes()
    (source.parent / "material.inc").write_bytes(b"changed AFTER snapshot\n")
    assert (run_dir / "material.inc").read_bytes() == original_snapshot


@pytest.mark.parametrize("invalid", ["missing_engine", "missing_include", "cycle", "parent_escape"])
def test_rad_snapshot_rejects_unowned_or_incomplete_inputs(tmp_path, invalid):
    from caelab.native.input_snapshot import snapshot_radioss_input

    source = _input_pair(tmp_path / "source")
    if invalid == "missing_engine":
        source.with_name("independent_case_0001.rad").unlink()
    elif invalid == "missing_include":
        (source.parent / "material.inc").unlink()
    elif invalid == "cycle":
        (source.parent / "material.inc").write_bytes(b"#include nested/part.inc\n")
    else:
        (tmp_path / "outside.inc").write_bytes(b"external input\n")
        (source.parent / "material.inc").write_bytes(b"#include ../outside.inc\n")
    with pytest.raises(ValueError):
        snapshot_radioss_input(source, tmp_path / "run")


@pytest.mark.parametrize("relative", ["STARTER.LOG", "JOB.JSON", ".SOURCE/raw.inc", "Results/mesh.inc"])
def test_rad_snapshot_rejects_casefold_reserved_paths_for_portable_runs(tmp_path, relative):
    from caelab.native.input_snapshot import snapshot_radioss_input

    source = _input_pair(tmp_path / "source")
    target = source.parent / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"# valid include bytes, reserved execution destination\n")
    (source.parent / "material.inc").write_bytes(b"#include " + relative.encode() + b"\n")
    with pytest.raises(ValueError):
        snapshot_radioss_input(source, tmp_path / "run")


@pytest.mark.parametrize("explicit_starter", [False, True], ids=["installed-home", "explicit-starter"])
def test_radioss_discovery_resolves_two_executables_and_rejects_missing_engine(tmp_path, monkeypatch, explicit_starter):
    from caelab.connections import program_statuses, radioss_run_requests

    home = tmp_path / "installation with spaces"
    executable_dir = home / "exec"
    executable_dir.mkdir(parents=True)
    suffix = "win64.exe" if os.name == "nt" else "linux64_gf"
    starter, engine = [executable_dir / f"{stage}_{suffix}" for stage in ("starter", "engine")]
    # Discovery-only placeholders are never launched as solvers.
    for executable in (starter, engine):
        executable.write_bytes(b"discovery placeholder")
        executable.chmod(0o755)
    monkeypatch.delenv("RAD_CFG_PATH", raising=False)
    monkeypatch.setenv("CAELAB_OPENCOURANT", str(starter if explicit_starter else home))
    status = next(item for item in program_statuses() if item.spec.id == "opencourant")
    assert status.available and Path(status.path) == starter
    requests = radioss_run_requests(status, tmp_path / "run", Path("arbitrary_0000.rad"))
    assert [name for name, _ in requests] == ["starter", "engine"]
    assert [Path(request.argv[0]) for _, request in requests] == [starter, engine]
    assert "arbitrary_0000.rad" in requests[0][1].argv and "arbitrary_0001.rad" in requests[1][1].argv
    assert Path(requests[0][1].env["RAD_CFG_PATH"]) == home / "hm_cfg_files"
    engine.unlink()
    status = next(item for item in program_statuses() if item.spec.id == "opencourant")
    assert not status.available and "engine_" in status.reason


def _project(tmp_path, source):
    wb = Workbench()
    project = wb.new_native_project("Independent Radioss run")
    node = wb.add_program_node(project, "analysis", "opencourant")
    wb.set_node_file(project, node.id, source,
                     units={"mass": "Mg", "length": "mm", "time": "s"}, unit_source="explicit input")
    wb.save_native_project(project, tmp_path / "project.json")
    return wb, project, node


def _wait(wb, project, identifier, timeout=30):
    deadline = time.monotonic() + scaled_timeout(timeout)
    while time.monotonic() < deadline:
        run = next(item for item in wb.native_runs(project) if item.id == identifier)
        if run.finished_at:
            return run
        time.sleep(.02)
    raise AssertionError(f"Run {identifier} did not terminate within {timeout} seconds")


def _assert_output_reference(project, node, run):
    reference = project.nodes[node.id].files.get("output")
    assert reference is not None, "A completed RAD run must expose its preserved native result reference"
    relative = Path(reference.path).relative_to(run.workdir).as_posix()
    assert relative in run.snapshot["outputs"]
    assert reference.revision == run.snapshot["outputs"][relative] == _sha(reference.path)
    assert Path(reference.path).name != "job.log"


@pytest.fixture
def radioss_probe(monkeypatch):
    """Real Python subprocesses simulate solver behavior; no real solver claim."""
    import caelab.connections as connections

    spec = next(item for item in PROGRAMS if item.id == "opencourant")
    status = ProgramStatus(spec, sys.executable, source="simulated solver process")
    monkeypatch.setattr(Workbench, "programs", lambda self: [status])
    control = {"mode": "normal"}
    code = r'''
from pathlib import Path
import sys, time
stage, mode, prefix = sys.argv[1:]
with Path('probe-events.txt').open('a') as stream:
    stream.write(stage + '\n')
print(stage + ' process started', flush=True)
if mode == stage + '_wait':
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with Path(stage + '-heartbeat').open('ab') as heartbeat:
            heartbeat.write(b'.')
        time.sleep(.02)
if mode == stage + '_fail':
    print(stage + ' deliberately failed', flush=True)
    raise SystemExit(9)
listing = Path(prefix + ('_0000.out' if stage == 'starter' else '_0001.out'))
listing.write_text('FATAL ERROR\n' if mode == stage + '_bad_listing' else
                   'TERMINATION WITH WARNING\n0 ERROR(S)\n1 WARNING(S)\n' if stage == 'starter' and mode == 'starter_warning' else
                   'NORMAL TERMINATION\n0 ERROR(S)\n0 WARNING(S)\n')
if stage == 'starter' and mode != 'starter_missing_restart':
    Path(prefix + '_0000_0001.rst').write_bytes(b'opaque restart probe')
if stage == 'engine':
    Path(prefix + 'A001').write_bytes(b'\x00\x01Opaque native animation probe\xff')
    if mode == 'engine_mutates_input':
        Path('material.inc').write_bytes(b'# overwritten by a normally exiting external process\n')
print(stage + ' process ended', flush=True)
'''

    def requests(found, workdir, input_path):
        prefix = Path(input_path).name[:-9]
        return [(stage, LaunchRequest([sys.executable, "-c", code, stage, control["mode"], prefix],
                                      Path(workdir), dict(os.environ), "opencourant"))
                for stage in ("starter", "engine")]
    monkeypatch.setattr(connections, "radioss_run_requests", requests)
    return control


def _await_stage(wb, project, identifier, name):
    deadline = time.monotonic() + scaled_timeout(10)
    while time.monotonic() < deadline:
        run = next(item for item in wb.native_runs(project) if item.id == identifier)
        if any(stage["name"] == name and stage["state"] == "running" for stage in run.snapshot.get("stages", [])):
            return run
        assert not run.finished_at, run.error
        time.sleep(.01)
    raise AssertionError(f"{name} never started")


@pytest.mark.parametrize("mode,expected_stages", [
    ("starter_fail", ["starter"]),
    ("starter_bad_listing", ["starter"]),
    ("starter_missing_restart", ["starter"]),
    ("engine_fail", ["starter", "engine"]),
    ("engine_bad_listing", ["starter", "engine"]),
])
def test_radioss_stage_failure_stops_pipeline_and_keeps_receipts(tmp_path, radioss_probe, mode, expected_stages):
    source = _input_pair(tmp_path / "source")
    wb, project, node = _project(tmp_path, source)
    radioss_probe["mode"] = mode
    try:
        submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(10))
        run = _wait(wb, project, submitted.id)
        assert run.state == "failed" and run.error
        assert (run.workdir / "probe-events.txt").read_text().splitlines() == expected_stages
        stages = [stage for stage in run.snapshot["stages"] if stage["started_at"]]
        assert [stage["name"] for stage in stages] == expected_stages
        assert stages[-1]["state"] == "failed" and stages[-1]["error"]
        assert all(stage["started_at"] and stage["finished_at"] for stage in stages)
        assert all((run.workdir / stage["log_path"]).is_file() for stage in stages)
        for stage in run.snapshot["stages"]:
            if not stage["started_at"]:
                assert stage["state"] == "not_started" and stage["error"]
                assert stage["pid"] is None and stage["returncode"] is None
                assert stage["finished_at"]
        assert "output" not in project.nodes[node.id].files
    finally:
        wb.close()


@pytest.mark.parametrize("stage,text", [
    ("starter", "ERROR TERMINATION\nTERMINATION WITH WARNING\n0 ERROR(S)\n1 WARNING(S)\n"),
    ("starter", "TERMINATION WITH WARNING\n0 ERROR(S)\n1 WARNING(S)\n1 ERROR(S) reported earlier\n"),
    ("starter", "TERMINATION WITH WARNING\n1 WARNING(S)\n"),
    ("engine", "TERMINATION WITH WARNING\n0 ERROR(S)\n1 WARNING(S)\n"),
], ids=["error-marker", "positive-errors", "missing-error-count", "engine-warning"])
def test_warning_marker_never_overrides_stage_failure(tmp_path, stage, text):
    from caelab.native.adapter import OpenRadiossAdapter

    sequence = "0000" if stage == "starter" else "0001"
    (tmp_path / f"case_{sequence}.out").write_text(text)
    (tmp_path / "case_0000_0001.rst").write_bytes(b"restart")
    with pytest.raises(ValueError):
        OpenRadiossAdapter().validate_stage(stage, tmp_path, {"run_name": "case"})


def test_radioss_rejects_existing_stage_outputs_before_any_process(tmp_path, radioss_probe):
    from caelab.native.adapter import OpenRadiossAdapter

    status = ProgramStatus(next(spec for spec in PROGRAMS if spec.id == "opencourant"), sys.executable,
                           source="simulated solver process")
    snapshot = {"run_name": "case", "execution_input": "case_0000.rad"}
    for name in ("case_0000.out", "case_0001.out", "case_0000_0001.rst"):
        folder = tmp_path / name
        folder.mkdir()
        existing = folder / name
        existing.write_bytes(b"must not delete or overwrite")
        with pytest.raises(ValueError, match="기존.*출력"):
            OpenRadiossAdapter().build_run_stages(status, folder, snapshot)
        assert existing.read_bytes() == b"must not delete or overwrite"
        assert not (folder / "probe-events.txt").exists()


def test_starter_warning_continues_engine_and_survives_reopen(tmp_path, radioss_probe):
    wb, project, node = _project(tmp_path, _input_pair(tmp_path / "source"))
    radioss_probe["mode"] = "starter_warning"
    try:
        submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(10))
        run = _wait(wb, project, submitted.id)
        assert run.state == "completed", run.error
        assert run.parse_state == "partial"
        assert [(stage["name"], stage["returncode"]) for stage in run.snapshot["stages"]] == [("starter", 0), ("engine", 0)]
        diagnostic = run.snapshot["stages"][0]["diagnostics"]
        assert diagnostic["termination"] == "warning"
        assert diagnostic["error_count"] == 0 and diagnostic["warning_count"] == 1
        assert diagnostic["listing"] == "independent_case_0000.out"
        assert len(diagnostic["messages"]) == 1 and "모델 검토 필요" in diagnostic["messages"][0]
        assert diagnostic["messages"][0] in run.result["warnings"]
        assert any(message not in diagnostic["messages"] for message in run.result["warnings"])
        assert (run.workdir / "probe-events.txt").read_text().splitlines() == ["starter", "engine"]
        saved = wb.save_native_project(project, project.path)
        assert wb.close()
        reopened = Workbench()
        try:
            restored = reopened.selected_native_run(reopened.open_native_project(saved), node.id)
            assert restored.snapshot["stages"][0]["diagnostics"] == diagnostic
            assert restored.result["warnings"] == run.result["warnings"] and restored.parse_state == "partial"
        finally:
            assert reopened.close()
    finally:
        assert wb.close()


@pytest.mark.parametrize("stage_name", ["starter", "engine"])
def test_radioss_cancel_owns_each_stage_and_does_not_run_next(tmp_path, radioss_probe, stage_name):
    wb, project, node = _project(tmp_path, _input_pair(tmp_path / "source"))
    radioss_probe["mode"] = stage_name + "_wait"
    try:
        submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(20))
        _await_stage(wb, project, submitted.id, stage_name)
        assert wb.cancel_native_run(submitted.id)
        run = _wait(wb, project, submitted.id)
        assert run.state == "cancelled"
        stages = [stage for stage in run.snapshot["stages"] if stage["started_at"]]
        assert stages[-1]["name"] == stage_name and stages[-1]["state"] == "cancelled"
        assert stages[-1]["finished_at"]
        assert len(stages) == (1 if stage_name == "starter" else 2)
        for stage in run.snapshot["stages"]:
            if not stage["started_at"]:
                assert stage["state"] == "not_started" and stage["error"]
                assert stage["pid"] is None and stage["returncode"] is None
        assert "output" not in project.nodes[node.id].files
    finally:
        wb.close()


@pytest.mark.parametrize("stage_name", ["starter", "engine"])
def test_radioss_timeout_is_terminal_and_releases_run_for_retry(tmp_path, radioss_probe, monkeypatch, stage_name):
    import caelab.jobs as jobs

    # Target a running stage without charging OS/process startup to this deadline.
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(jobs, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=time.sleep))
    wb, project, node = _project(tmp_path, _input_pair(tmp_path / "source"))
    radioss_probe["mode"] = stage_name + "_wait"
    try:
        submitted = wb.submit_native(project, node.id, timeout=.5)
        running = _await_stage(wb, project, submitted.id, stage_name)
        heartbeat = running.workdir / (stage_name + "-heartbeat")
        ready_deadline = time.monotonic() + scaled_timeout(10)
        while not heartbeat.is_file() or not heartbeat.read_bytes():
            assert time.monotonic() < ready_deadline, "Solver probe did not start"
            time.sleep(.01)
        with wb.jobs._native_lock:
            owned_process = wb.jobs._controls[submitted.id]["process"]
            assert owned_process is not None and owned_process.poll() is None
        clock.now = 1.0
        failed = _wait(wb, project, submitted.id)
        assert failed.state == "failed" and "TimeoutError" in failed.error
        stages = failed.snapshot["stages"]
        timed_out = next(stage for stage in stages if stage["name"] == stage_name)
        assert timed_out["state"] == "failed" and "TimeoutError" in timed_out["error"]
        assert timed_out["started_at"] and timed_out["finished_at"] and timed_out["pid"]
        expected_stages = ["starter"] if stage_name == "starter" else ["starter", "engine"]
        assert (failed.workdir / "probe-events.txt").read_text().splitlines() == expected_stages
        if stage_name == "starter":
            assert stages[1]["state"] == "not_started" and stages[1]["pid"] is None
        else:
            assert stages[0]["state"] == "completed"
        assert owned_process.poll() is not None
        last_heartbeat = heartbeat.read_bytes()
        time.sleep(.15)
        assert heartbeat.read_bytes() == last_heartbeat
        assert "output" not in project.nodes[node.id].files
        old_files = {name: (failed.workdir / name).read_bytes() for name in ("job.json", "job.log")}
        radioss_probe["mode"] = "normal"
        retried = wb.submit_native(project, node.id, timeout=scaled_timeout(10))
        completed = _wait(wb, project, retried.id)
        assert completed.state == "completed" and completed.parse_state == "partial"
        assert wb.selected_native_run(project, node.id).id == completed.id
        _assert_output_reference(project, node, completed)
        assert completed.workdir != failed.workdir
        assert len(wb.native_runs(project, node.id)) == 2
        assert wb.selected_native_run(project, node.id).id == completed.id
        assert wb.jobs.native_snapshot(failed.id).state == "failed"
        assert wb.jobs.native_snapshot(failed.id).snapshot == failed.snapshot
        for name, original in old_files.items():
            assert (failed.workdir / name).read_bytes() == original
    finally:
        assert wb.close()


def test_radioss_rerun_keeps_old_snapshot_and_detects_include_and_engine_changes(tmp_path, radioss_probe):
    source = _input_pair(tmp_path / "source")
    wb, project, node = _project(tmp_path, source)
    try:
        first = _wait(wb, project, wb.submit_native(project, node.id, timeout=scaled_timeout(10)).id)
        assert first.state == "completed" and first.parse_state == "partial"
        saved_include = (first.workdir / "material.inc").read_bytes()
        saved_engine = (first.workdir / "independent_case_0001.rad").read_bytes()
        for path in (source.parent / "material.inc", source.with_name("independent_case_0001.rad")):
            path.write_bytes(path.read_bytes() + b"# changed after completed run\n")
            assert wb.selected_native_run(project, node.id).stale
        assert (first.workdir / "material.inc").read_bytes() == saved_include
        assert (first.workdir / "independent_case_0001.rad").read_bytes() == saved_engine
        second = _wait(wb, project, wb.submit_native(project, node.id, timeout=scaled_timeout(10)).id)
        assert second.state == "completed" and not second.stale
        assert second.id != first.id and second.workdir != first.workdir
        assert (second.workdir / "material.inc").read_bytes() != saved_include
        assert len(wb.native_runs(project, node.id)) == 2
    finally:
        wb.close()


def test_registered_starter_change_is_rejected_before_launch_until_reregistered(tmp_path, radioss_probe):
    source = _input_pair(tmp_path / "source")
    wb, project, node = _project(tmp_path, source)
    try:
        source.write_bytes(source.read_bytes() + b"# changed since Workbench registered this source\n")
        failed = _wait(wb, project, wb.submit_native(project, node.id, timeout=scaled_timeout(10)).id)
        assert failed.state == "failed" and failed.error
        assert not (failed.workdir / "probe-events.txt").exists()
        assert not any(stage["started_at"] for stage in failed.snapshot.get("stages", []))
        wb.set_node_file(project, node.id, source,
                         units={"mass": "Mg", "length": "mm", "time": "s"}, unit_source="explicit input")
        completed = _wait(wb, project, wb.submit_native(project, node.id, timeout=scaled_timeout(10)).id)
        assert completed.state == "completed" and completed.input_revision == _sha(source)
    finally:
        wb.close()


def test_normal_exit_cannot_validate_a_run_that_modified_its_execution_input(tmp_path, radioss_probe):
    source = _input_pair(tmp_path / "source")
    source_files = [source, source.with_name("independent_case_0001.rad"),
                    source.parent / "material.inc", source.parent / "nested" / "part.inc"]
    originals = {path: path.read_bytes() for path in source_files}
    wb, project, node = _project(tmp_path, source)
    radioss_probe["mode"] = "engine_mutates_input"
    try:
        run = _wait(wb, project, wb.submit_native(project, node.id, timeout=scaled_timeout(10)).id)
        assert [(stage["name"], stage["returncode"]) for stage in run.snapshot["stages"]] == [
            ("starter", 0), ("engine", 0)]
        assert run.state == "failed" and "material.inc" in run.error
        assert run.parse_state == "unparsed" and not run.result
        assert "output" not in project.nodes[node.id].files
        material = next(item for item in run.snapshot["files"] if item["execution_path"] == "material.inc")
        assert _sha(run.workdir / "material.inc") != material["execution_sha256"]
        assert _sha(run.workdir / material["source_copy"]) == material["original_sha256"]
        for path, original in originals.items():
            assert path.read_bytes() == original
        for item in run.snapshot["files"]:
            assert (run.workdir / item["source_copy"]).read_bytes() == originals[Path(item["source_path"])]
    finally:
        wb.close()


def _check_shell_free_motion(run):
    """Analytical impulse and work on the moving plate before TYPE7 contact."""
    history, = [h for h in run.result["history"]["sources"] if h["source_file"] == "conditionsT01"]
    channels = {s["name"]: s["values"] for s in history["series"]}
    # Upper plate only, 10 x 10 x 0.1 mm. Each of the four nodes carries a
    # -0.01 N CLOAD scaled by a linear ramp from 0 to 0.75 in 0.5 ms.
    mass = 10 * 10 * .1 * 7.8e-9
    start_momentum = -1000 * mass
    slope = 4 * -.01 * .75 / .0005
    times = history["time"]
    assert times[0] == 0 and all(t1 < t2 for t1, t2 in zip(times, times[1:]))
    samples = [t for t in times if t < .0005]
    assert len(samples) >= 4 and samples[-1] >= .0003
    for i, t in enumerate(samples):
        assert channels["MASS"][i] == pytest.approx(2 * mass, rel=1e-6, abs=0)
        assert channels["CONTACT ENERGY"][i] == 0 and channels["ADDED MASS"][i] == 0
        pz = start_momentum + .5 * slope * t**2
        kinetic = pz**2 / (2 * mass)
        work = kinetic - start_momentum**2 / (2 * mass)
        assert channels["Z-MOMENTUM"][i] == pytest.approx(pz, abs=1e-10)
        assert channels["KINETIC ENERGY"][i] == pytest.approx(kinetic, abs=1e-7)
        assert channels["EXTERNAL WORK"][i] == pytest.approx(work, abs=1e-7)
        print(f"OpenCourant t={t:g} s, Pz={channels['Z-MOMENTUM'][i]:.8g} Mg mm/s, "
              f"K={channels['KINETIC ENERGY'][i]:.8g}, W={channels['EXTERNAL WORK'][i]:.8g} N mm")


def _shell_load_impulse(t):
    """Time integral of CLOAD over the four moving plate nodes, in N s."""
    if t <= .0005:
        return -30 * t**2
    h = t - .0005
    return -7.5e-6 - .03 * h - (10 / 3) * h**2


def _shell_contact_balance(run, *, dense):
    """Check the free intervals on either side of impact, using actual T01 times."""
    history, = [h for h in run.result["history"]["sources"] if h["source_file"] == "conditionsT01"]
    times = history["time"]
    series = {s["name"]: s["values"] for s in history["series"]}
    assert times[0] == 0 and times[-1] >= .0018
    assert all(t1 < t2 for t1, t2 in zip(times, times[1:]))
    mass = 7.8e-8  # Mg, only the upper plate is moving
    momentum = series["Z-MOMENTUM"]
    kinetic = series["KINETIC ENERGY"]
    work = series["EXTERNAL WORK"]
    elastic = series["ELASTIC CONTACT ENERGY"]
    for key in ("ADDED MASS", "INTERNAL ENERGY", "ROTATION ENERGY", "HOURGLASS ENERGY"):
        assert series[key] == pytest.approx([0.] * len(times), abs=1e-10)

    before = [i for i, t in enumerate(times) if t <= .00081]
    after = [i for i, t in enumerate(times) if t >= .00090]
    assert len(before) >= 7 and len(after) >= 8
    for i, t in enumerate(times):
        assert series["MASS"][i] == pytest.approx(2 * mass, rel=1e-6, abs=0)
        assert kinetic[i] == pytest.approx(momentum[i]**2 / (2 * mass), abs=1e-7)
    # The contact impulse and K-W-K0 offset are observations, not a prescribed
    # restitution law. Each must stay constant once the plates have separated.
    def balance(i):
        return (momentum[i] + 1000 * mass - _shell_load_impulse(times[i]),
                kinetic[i] - work[i] - .5 * mass * 1000**2)

    impulse, offset = balance(after[0])
    for indices, sign, expected_j, expected_e in ((before, -1, 0., 0.), (after, 1, impulse, offset)):
        for i in indices:
            j, e = balance(i)
            assert sign * momentum[i] > 0 and elastic[i] == 0
            assert j == pytest.approx(expected_j, abs=1e-10)
            assert e == pytest.approx(expected_e, abs=1e-7)
    pulse = [t for t, energy in zip(times, elastic, strict=True) if energy > 0]
    if dense:
        assert pulse and .00081 < pulse[0] <= pulse[-1] < .00090
    print(f"OpenCourant T01 n={len(times)}, elastic contact samples={len(pulse)}, "
          f"sample max={max(elastic):.8g} N mm, inferred Jz={impulse:.8g} N s, "
          f"K-W-K0={offset:.8g} N mm")
    return impulse, offset


@pytest.mark.skipif(not os.environ.get("CAELAB_OPENCOURANT"),
                    reason="Set CAELAB_OPENCOURANT to compare real OpenCourant T01 histories.")
def test_actual_radioss_shell_contact_history_sampling(tmp_path):
    """Changing only the output interval must preserve the post-impact balance."""
    source = FIXTURES / "shell_include"
    engine = (source / "conditions_0001.rad").read_text(encoding="ascii")
    assert engine.count("/TFILE/4\n.0001\n") == 1
    balances = []
    for dense in (False, True):
        case = tmp_path / ("dense" if dense else "original")
        case.mkdir()
        for filename in ("conditions_0000.rad", "mesh.inc"):
            (case / filename).write_bytes((source / filename).read_bytes())
        interval = "1e-7" if dense else ".0001"
        (case / "conditions_0001.rad").write_text(
            engine.replace("/TFILE/4\n.0001\n", f"/TFILE/4\n{interval}\n"), encoding="ascii")
        wb, project, node = _project(case, case / "conditions_0000.rad")
        try:
            submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(60))
            run = _wait(wb, project, submitted.id, timeout=90)
            assert run.state == "completed" and run.returncode == 0, run.error
            selected = wb.selected_native_run(project, node.id)
            assert selected.id == run.id and not selected.stale
            _assert_output_reference(project, node, selected)
            balances.append(_shell_contact_balance(selected, dense=dense))
        finally:
            assert wb.close()
    assert balances[0][0] == pytest.approx(balances[1][0], abs=1e-10)
    assert balances[0][1] == pytest.approx(balances[1][1], abs=1e-7)


def _shell_interface_cycles(path):
    """Only the two-plate /TFILE/4 layout from the pinned OpenCourant build."""
    # The CSV rounds cycle times. Read the binary records independently of the
    # Workbench global history reader and check the field IDs before indexing.
    raw = path.read_bytes()
    records = []
    pos = 0
    while pos < len(raw):
        size, = struct.unpack_from(">I", raw, pos)
        end = pos + 4 + size
        assert struct.unpack_from(">I", raw, end) == (size,)
        records.append(raw[pos + 4:end])
        pos = end + 4
    assert pos == len(raw) and (len(records) - 14) % 3 == 0
    assert struct.unpack(">23i", records[3]) == tuple(range(1, 24))
    assert struct.unpack_from(">5i", records[11]) == (98, 101, 0, 1, 9)
    assert struct.unpack_from(">i", records[12]) == (97,)
    assert struct.unpack(">9i", records[13]) == (1, 2, 3, 4, 5, 6, 26, 27, 28)
    t = [struct.unpack(">f", r)[0] for r in records[14::3]]
    global_rows = [struct.unpack(">23f", r) for r in records[15::3]]
    interface_rows = [struct.unpack(">9f", r) for r in records[16::3]]
    assert all(math.isclose(row[5], 1.56e-7, rel_tol=1e-6) and row[16] == 0 for row in global_rows)
    assert all(abs(row[5]) < 1e-12 for row in interface_rows)  # negligible tangential Z impulse
    return t, [r[6] for r in global_rows], [r[4] for r in global_rows], [r[2] for r in interface_rows]


def _check_type7_impulse(run):
    t, h, pz, q = _shell_interface_cycles(run.workdir / "conditionsT01")
    assert t[0] == 0 and t[-1] >= .0018

    def ulp32(value):
        return 2.0 ** max(-149, math.frexp(value)[1] - 24) if value else 2.0 ** -149

    for i in range(len(t) - 1):
        # A missing cycle invalidates the reconstruction, even for dense samples.
        assert t[i+1] > t[i] and h[i] > 0
        assert abs(t[i+1] - t[i] - h[i]) <= 2 * max(ulp32(t[i]), ulp32(t[i+1])) + ulp32(h[i])
    a = max(i for i, value in enumerate(t) if value <= .00081)
    b = min(i for i, value in enumerate(t) if value >= .00090)
    assert a > 2 and b + 2 < len(t) and pz[a] < 0 < pz[b]
    assert all(v == 0 for v in q[:a+1]) and all(v == q[b] for v in q[b:])

    # OpenCourant cb760c2: i7for3.F accumulates main-side FNZ before
    # resol.F updates DT12. Use the *previous* weight to recover the
    # signed upper-plate force, then compare with centered global Pz.
    def contact(start, end):
        return pz[end] - pz[start] - (_shell_load_impulse(t[end]) - _shell_load_impulse(t[start]))

    def recover(i, shift):
        k = i + shift
        return -2 * (q[i] - q[i-1]) / (h[k-2] + h[k-1])

    def compare_cycles(shift):
        return [.5 * h[i-1] * (recover(i-1, shift) + recover(i, shift)) for i in range(a+1, b+1)]

    def worst_error(contributions):
        return max(abs(step - contact(i-1, i)) for i, step in enumerate(contributions, a+1))

    contributions = compare_cycles(0)
    assert max(contributions) > 0 and worst_error(contributions) < 1e-10
    for wrong_shift in (-1, 1):
        assert worst_error(compare_cycles(wrong_shift)) > 1e-10
    expected, aligned, raw = contact(a, b), math.fsum(contributions), q[a] - q[b]
    assert expected > 0 and abs(aligned - expected) < 1e-10
    # A naive use of cumulative FNZ would fail for both variable-step cases.
    assert abs(raw - expected) > 1e-10
    print(f"TYPE7 cycles={len(t)}, Pz-CLOAD={expected:.10g}, raw={raw:.10g}, aligned={aligned:.10g} N s")


@pytest.mark.skipif(not os.environ.get("CAELAB_OPENCOURANT"),
                    reason="Set CAELAB_OPENCOURANT for the pinned TYPE7 impulse control.")
@pytest.mark.parametrize("fine", [False, True], ids=["default-step", "reduced-step"])
def test_actual_radioss_type7_interface_impulse(tmp_path, fine):
    source = FIXTURES / "shell_include"
    starter = (source / "conditions_0000.rad").read_text(encoding="ascii")
    engine = (source / "conditions_0001.rad").read_text(encoding="ascii")
    assert starter.count("/END") == engine.count("/END") == 1
    inter = "/TH/INTER/98\nPlate contact\nDEF       CE_ELAST  CE_FRIC   CE_DAMP\n        97\n"
    deck = tmp_path / "conditions_0000.rad"
    deck.write_text(starter.replace("/END", inter + "/END"), encoding="ascii")
    (tmp_path / "mesh.inc").write_bytes((source / "mesh.inc").read_bytes())
    engine = engine.replace("/TFILE/4\n.0001\n", "/TFILE/4\n1e-8\n")
    if fine:
        engine = engine.replace("/END", "/DT/NODA\n                .025                   0\n/END")
    (tmp_path / "conditions_0001.rad").write_text(engine, encoding="ascii")
    wb, project, node = _project(tmp_path, deck)
    try:
        submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(90))
        run = _wait(wb, project, submitted.id, timeout=150)
        assert run.state == "completed" and run.returncode == 0, run.error
        _check_type7_impulse(run)
    finally:
        assert wb.close()


def _actual_bundles():
    configured = os.environ.get("CAELAB_OPENCOURANT_TEST_BUNDLES")
    if configured:
        values = json.loads(configured)
        if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
            raise ValueError("CAELAB_OPENCOURANT_TEST_BUNDLES must be a nonempty JSON list of Starter paths")
        return [Path(value) for value in values]
    return [FIXTURES / "tetra" / "tetcase_0000.rad", FIXTURES / "shell_include" / "conditions_0000.rad"]


@pytest.mark.skipif(not os.environ.get("CAELAB_OPENCOURANT"),
                    reason="Set CAELAB_OPENCOURANT explicitly to run the real Workbench Starter/Engine path.")
@pytest.mark.parametrize("source", _actual_bundles(), ids=lambda path: path.stem)
def test_actual_radioss_workbench_two_stage_inputs_outputs_and_history(tmp_path, source):
    """Real solver boundary check, not stress/contact accuracy or animation decoding."""
    source = source.resolve()
    wb, project, node = _project(tmp_path, source)
    try:
        submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(60))
        run = _wait(wb, project, submitted.id, timeout=65)
        assert run.state == "completed", run.error + "\n" + Path(run.log_path).read_text(errors="replace")
        assert [(stage["name"], stage["state"], stage["returncode"])
                for stage in run.snapshot["stages"]] == [("starter", "completed", 0), ("engine", "completed", 0)]
        prefix = source.name[:-9]
        assert (run.workdir / f"{prefix}_0000_0001.rst").is_file()
        assert "NORMAL TERMINATION" in (run.workdir / f"{prefix}_0000.out").read_text(errors="replace")
        assert "NORMAL TERMINATION" in (run.workdir / f"{prefix}_0001.out").read_text(errors="replace")
        assert run.parse_state in {"partial", "readable"}
        if source == (FIXTURES / "shell_include" / "conditions_0000.rad").resolve():
            _check_shell_free_motion(run)
        if run.parse_state == "partial":
            assert run.result["warnings"]
        else:
            assert run.result["frames"]
        raw_outputs = [path for path in run.workdir.iterdir()
                       if path.name.startswith(prefix) and path.suffix not in {".rad", ".inc"}]
        assert any(path.name.endswith("A001") for path in raw_outputs)
        for path in raw_outputs:
            assert run.snapshot["artifacts"][path.name] == _sha(path)
        for item in run.snapshot["files"]:
            assert _sha(item["source_path"]) == item["original_sha256"]
            assert _sha(run.workdir / item["execution_path"]) == item["execution_sha256"]
        selected = wb.selected_native_run(project, node.id)
        assert selected.id == run.id and not selected.stale
        _assert_output_reference(project, node, selected)
        saved = wb.save_native_project(project, tmp_path / "project.json")
        assert wb.close()
        wb = Workbench()
        reopened = wb.open_native_project(saved)
        restored = wb.selected_native_run(reopened, node.id)
        assert restored.id == run.id and restored.snapshot == run.snapshot
        assert restored.state == "completed" and restored.parse_state == run.parse_state
    finally:
        wb.close()
