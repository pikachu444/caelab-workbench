"""Tests for D22-manual OpenCourantRP connection slot, staging handoff, receipt polling, and GUI hook."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from caelab import connections
from caelab.native import rp_consumer
from caelab.native.run_store import NativeRun, RunStore, utc_now
from caelab.workbench import Workbench


def _make_staging_run(store_root: Path, *, node_id: str = "node-oc") -> tuple[RunStore, NativeRun]:
    store = RunStore(store_root)
    run_id = "a" * 32
    workdir = store.root / run_id
    workdir.mkdir(parents=True)
    (workdir / "model_0000.rad").write_text("/BEGIN\nTEST\n/END\n", encoding="utf-8")
    (workdir / "model_0001.rad").write_text("/RUN/TEST/1\n1.0\n", encoding="utf-8")
    (workdir / "testA001.vtk").write_text("# vtk DataFile Version 3.0\nvtk output\n", encoding="utf-8")
    (workdir / "testA002.vtk").write_text("# vtk DataFile Version 3.0\nvtk output 2\n", encoding="utf-8")
    (workdir / "historyT01.csv").write_text("time,value\n0.0,0.0\n1.0,2.5\n", encoding="utf-8")
    run = NativeRun(
        id=run_id,
        node_id=node_id,
        workdir=workdir,
        solver_id="opencourant",
        state="completed",
        parse_state="readable",
        input_path=str(workdir / "model_0000.rad"),
        input_revision="b" * 64,
        units={"length": "mm", "time": "ms", "mass": "g"},
        unit_source="user",
        result={"frames": [{"frame_index": 0}, {"frame_index": 1}]},
        finished_at=utc_now(),
        returncode=0,
    )
    store.write(run)
    return store, run


def test_connections_registers_opencourant_rp_honestly(monkeypatch):
    monkeypatch.delenv("CAELAB_OPENCOURANT_RP", raising=False)
    monkeypatch.setattr(connections, "_registry", lambda _p=None: ({}, ""))
    monkeypatch.setattr(connections.shutil, "which", lambda _cmd: None)

    statuses = {item.spec.id: item for item in connections.program_statuses()}
    assert "opencourant_rp" in statuses
    spec = statuses["opencourant_rp"]
    assert spec.spec.role == "postprocessor"
    assert spec.available is False
    assert "OpenCourantRP" in spec.reason

    # Solver list contract stays unchanged
    solver_ids = {s.id for s in connections.PROGRAMS if s.role == "solver"}
    assert solver_ids == {"calculix", "codeaster", "opencourant", "fenicsx"}


def test_prepare_rp_handoff_from_run_and_manual_folder_and_poll_receipt(tmp_path, monkeypatch):
    monkeypatch.delenv("CAELAB_OPENCOURANT_RP", raising=False)
    monkeypatch.setattr(connections, "_registry", lambda _p=None: ({}, ""))
    monkeypatch.setattr(connections.shutil, "which", lambda _cmd: None)

    store, run = _make_staging_run(tmp_path / "run_store")
    orig_bytes = (run.workdir / "testA001.vtk").read_bytes()

    res = rp_consumer.prepare_rp_handoff(run, store.root, launch_id="rp-run-1", frame_index=0)
    assert res["rp_available"] is False
    assert res["rp_status"] == "미설치"
    assert res["copied_count"] == 4  # frame 0 vtk + history csv + 2 decks
    handoff_json = Path(res["handoff_file"])
    assert handoff_json.is_file()
    assert (run.workdir / "testA001.vtk").read_bytes() == orig_bytes

    manifest = json.loads(handoff_json.read_text(encoding="utf-8"))
    assert manifest["schema"] == "caelab.rp_handoff.v1"
    assert manifest["source_kind"] == "run"
    assert all(not Path(item["relative_path"]).is_absolute() for item in manifest["files"])
    assert all((handoff_json.parent / item["relative_path"]).is_file() for item in manifest["files"])

    # Duplicate launch_id must be rejected cleanly (no silent overwrite)
    with pytest.raises(ValueError, match="launch_id"):
        rp_consumer.prepare_rp_handoff(run, store.root, launch_id="rp-run-1", frame_index=0)

    # Launch reports missing exe honestly without raising
    launch_res = rp_consumer.launch_rp_handoff(res)
    assert launch_res["launched"] is False
    assert launch_res["status"] == "unavailable"
    assert launch_res["rp_status"] == "미설치"

    # Manual staging folder + .vtu/.pvd discovery + executable_reason check + receipt polling
    manual_dir = tmp_path / "manual_stage"
    manual_dir.mkdir()
    (manual_dir / "partA001.vtk").write_text("# vtk DataFile Version 3.0\nx\n", encoding="utf-8")
    (manual_dir / "frame0001.vtu").write_text('<VTKFile type="UnstructuredGrid"/>', encoding="utf-8")
    (manual_dir / "series.pvd").write_text('<VTKFile type="Collection"/>', encoding="utf-8")
    bad_exe = tmp_path / "wrapper.bat"
    bad_exe.write_text("@echo off\n", encoding="utf-8")
    assert rp_consumer.opencourant_rp_status(bad_exe)["available"] is False
    fake_exe = tmp_path / "OpenCourantRP.exe"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_exe.chmod(0o755)

    manual_res = rp_consumer.prepare_rp_handoff(manual_dir, tmp_path / "out", rp_exe=fake_exe, launch_id="rp-manual-1")
    assert manual_res["rp_available"] is True
    assert manual_res["manifest"]["source_kind"] == "manual"
    staged_names = {item["source_name"] for item in manual_res["manifest"]["files"]}
    assert {"partA001.vtk", "frame0001.vtu", "series.pvd"} <= staged_names
    assert all((Path(manual_res["handoff_file"]).parent / item["relative_path"]).is_file() for item in manual_res["manifest"]["files"])
    cmd_res = rp_consumer.launch_rp_handoff(manual_res, rp_exe=fake_exe, spawn=False)
    assert cmd_res["status"] == "ready"
    assert "--post-only" in cmd_res["command"]

    # Receipt missing -> pending
    assert rp_consumer.poll_rp_receipt(manual_res["receipt_file"])["status"] == "pending"

    # Receipt valid -> completed
    Path(manual_res["receipt_file"]).write_text(
        json.dumps({"schema_version": 1, "status": "completed", "outputs": [{"relative_path": "out/view.png"}]}),
        encoding="utf-8",
    )
    polled = rp_consumer.poll_rp_receipt(manual_res["receipt_file"], handoff_root=manual_res["handoff_dir"])
    assert polled["status"] == "completed"

    # Receipt path traversal / NaN -> invalid
    Path(manual_res["receipt_file"]).write_text(
        json.dumps({"schema_version": 1, "status": "completed", "outputs": ["../escape.png"]}),
        encoding="utf-8",
    )
    assert rp_consumer.poll_rp_receipt(manual_res["receipt_file"], handoff_root=manual_res["handoff_dir"])["status"] == "invalid"

    Path(manual_res["receipt_file"]).write_text('{"schema_version": 1, "status": "completed", "x": NaN}', encoding="utf-8")
    assert rp_consumer.poll_rp_receipt(manual_res["receipt_file"])["status"] == "invalid"

    # Empty staging folder rejected
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError):
        rp_consumer.prepare_rp_handoff(empty_dir, tmp_path / "out")


def test_native_analysis_window_export_opencourant_rp_preserves_layout(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox
    from apps.workbench_qt.native_analysis import NativeAnalysisWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))
    monkeypatch.delenv("CAELAB_OPENCOURANT_RP", raising=False)
    monkeypatch.setattr(connections, "_registry", lambda _p=None: ({}, ""))
    monkeypatch.setattr(connections.shutil, "which", lambda _cmd: None)

    wb = Workbench()
    project = wb.new_native_project("RP 연동 시험")
    node = wb.add_program_node(project, "analysis", "opencourant")
    wb.save_native_project(project, tmp_path / "project.json")
    store, run = _make_staging_run(project.run_store, node_id=node.id)
    wb.set_node_file(project, node.id, run.input_path, units=run.units, unit_source=run.unit_source)
    wb.save_native_project(project, tmp_path / "project.json")
    store.select(node.id, run.id)

    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(QMessageBox, "information", lambda _p, title, text, *a: notices.append((title, text)) or QMessageBox.Ok)

    window = NativeAnalysisWindow(project.path, node.id, wb)
    window.timer.stop()
    try:
        # P0.5 3-tab and 2-pane result splitter remain intact
        assert [window.output_tabs.tabText(i) for i in range(window.output_tabs.count())] == ["입력 덱", "로그", "결과"]
        assert window.native_view.parentWidget().count() == 2
        assert hasattr(window, "rp_action")

        handoff = window.export_opencourant_rp()
        assert handoff is not None
        assert Path(handoff["handoff_file"]).is_file()
        assert handoff["rp_status"] == "미설치"
        assert notices and "미설치" in notices[0][0]
    finally:
        window.close()


def test_rp_handoff_avoids_duplicate_and_prefixed_filename_collision(tmp_path):
    from types import SimpleNamespace

    runs_root = tmp_path / "runs"
    run_dir = runs_root / "run-coll"
    derived_op1 = runs_root / ".derived" / "run-coll" / "op1" / "artifacts"
    derived_op2 = runs_root / ".derived" / "run-coll" / "op2" / "artifacts"
    for d in (run_dir, derived_op1, derived_op2):
        d.mkdir(parents=True)
    (run_dir / "mesh.vtu").write_bytes(b"<VTKFile>ONE</VTKFile>")
    (derived_op1 / "mesh.vtu").write_bytes(b"<VTKFile>TWO</VTKFile>")
    (derived_op2 / "01_mesh.vtu").write_bytes(b"<VTKFile>THREE</VTKFile>")

    run_obj = SimpleNamespace(
        id="run-coll",
        solver_id="opencourant",
        workdir=run_dir,
        units={"mass": "Mg", "length": "mm", "time": "s"},
        unit_source="declared",
    )
    out = rp_consumer.prepare_rp_handoff(
        run_obj,
        tmp_path / "rp_out",
        launch_id="collision-check-1",
    )
    manifest = json.loads(Path(out["handoff_file"]).read_text(encoding="utf-8"))
    files = manifest["files"]
    rel_paths = [f["relative_path"] for f in files]
    assert len(files) == 3
    assert len(set(rel_paths)) == 3
    for item in files:
        staged = Path(out["handoff_dir"]) / item["relative_path"]
        assert staged.is_file()
        assert rp_consumer._sha256_file(staged) == item["sha256"]

    # Case-variant collision on Windows NTFS: Mesh.vtu + mesh.vtu must not overwrite
    runs_cf = tmp_path / "runs_cf"
    cf_run_dir = runs_cf / "run-cf"
    cf_derived = runs_cf / ".derived" / "run-cf" / "op1" / "artifacts"
    cf_run_dir.mkdir(parents=True)
    cf_derived.mkdir(parents=True)
    (cf_run_dir / "Mesh.vtu").write_bytes(b"<VTKFile>UPPER</VTKFile>")
    (cf_derived / "mesh.vtu").write_bytes(b"<VTKFile>LOWER</VTKFile>")
    out_cf = rp_consumer.prepare_rp_handoff(
        SimpleNamespace(id="run-cf", solver_id="opencourant", workdir=cf_run_dir, units={}, unit_source="declared"),
        tmp_path / "rp_out_cf",
        launch_id="collision-cf-1",
    )
    m_cf = json.loads(Path(out_cf["handoff_file"]).read_text(encoding="utf-8"))
    assert len(m_cf["files"]) == 2
    assert len({f["relative_path"].casefold() for f in m_cf["files"]}) == 2
    for item in m_cf["files"]:
        staged = Path(out_cf["handoff_dir"]) / item["relative_path"]
        assert rp_consumer._sha256_file(staged) == item["sha256"]
