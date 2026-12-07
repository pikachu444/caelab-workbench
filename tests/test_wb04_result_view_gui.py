"""Offscreen GUI regression tests for WB-04 (#122): result view misreading risks.

Covers all 4 engineering UX fixes on the 5-part crash assembly (4,059 nodes, 3,456 elements):
1. Colorbar LUT direction: Blue (min) -> Cyan -> Green -> Yellow -> Red (max) + gray NaN.
2. Separate '최대 응력' vs '메시 규모' KPI cards: '응력 출력 없음' when stress is absent,
   and explicit distinction between '최대 응력 성분 절대값' vs '최대 Von Mises 응력'.
3. Unit display deduplication across header badge, result badge, 3D frame label, and text summary.
4. Settled 3D isometric camera auto-fit when switching from hidden tab to '결과'.
"""
from __future__ import annotations

import copy
import math
import os
from pathlib import Path
import subprocess
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QLabel

from apps.workbench_qt.native_analysis import NativeAnalysisWindow
from apps.workbench_qt.native_result_view import NativeResultView
from apps.workbench_qt.viewport import vtk
from caelab.native.radioss import _write_vtu, collect_radioss_results
from caelab.native.run_store import NativeRun, RunStore
from caelab.project import file_revision
from caelab.workbench import Workbench
from test_multipart_assembly_usecases import build_crash_assembly


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def isolated_ui_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))
    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))


def _wait_until(app: QApplication, predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert predicate()


def _dispose(window, app: QApplication, wb: Workbench | None = None) -> None:
    if isinstance(window, NativeResultView):
        window.stop()
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    if wb is not None:
        wb.jobs.close()


class _HeadlessVtkWidgetShim:
    def __init__(self, rw) -> None:
        self._rw = rw

    def GetRenderWindow(self):  # noqa: N802
        return self._rw


def _ensure_headless_vtk_viewport(vp):
    """Attach a real VTK RenderWindow + GenericRenderWindowInteractor when QT_QPA_PLATFORM=offscreen disables QVTK."""
    if vtk is None:
        return None, None
    if vp.available and vp._renderer is not None and vp._vtk_widget is not None:
        rw = vp._vtk_widget.GetRenderWindow()
        return rw, rw.GetInteractor()
    rw = vtk.vtkRenderWindow()
    rw.SetOffScreenRendering(1)
    iren = vtk.vtkGenericRenderWindowInteractor()
    iren.SetRenderWindow(rw)
    renderer = vtk.vtkRenderer()
    rw.AddRenderer(renderer)
    vp._renderer = renderer
    vp._vtk_widget = _HeadlessVtkWidgetShim(rw)
    vp._render = lambda: None
    vp.available = True
    vp._sync_render_window_size()
    return rw, iren


def _project_bounds_corners_normalized(vp) -> list[tuple[float, float]]:
    rw = vp._vtk_widget.GetRenderWindow()
    rw_w, rw_h = rw.GetSize()
    assert rw_w > 1 and rw_h > 1
    vp._renderer.ComputeAspect()
    b = vp.display_grid.GetBounds()
    corners = [
        (bx, by, bz)
        for bx in (b[0], b[1])
        for by in (b[2], b[3])
        for bz in (b[4], b[5])
    ]
    projected: list[tuple[float, float]] = []
    for cx, cy, cz in corners:
        vp._renderer.SetWorldPoint(cx, cy, cz, 1.0)
        vp._renderer.WorldToDisplay()
        dx, dy, _ = vp._renderer.GetDisplayPoint()
        projected.append((dx / float(rw_w), dy / float(rw_h)))
    return projected


def _parse_crash_assembly_mesh(deck_dir: Path) -> tuple[dict[int, tuple[float, float, float]], dict[int, tuple[int, ...]], list[int]]:
    """Parse all 5 parts (4,059 nodes, 3,456 QUAD4 + BRICK8 elements) from build_crash_assembly includes."""
    nodes: dict[int, tuple[float, float, float]] = {}
    cells: dict[int, tuple[int, ...]] = {}
    cell_types: list[int] = []
    inc_dir = deck_dir / "includes"
    for inc_name in ("bumper_shell.inc", "crashboxes.inc", "foam_core_solid.inc", "barrier_and_bc.inc"):
        mode = None
        for raw_line in (inc_dir / inc_name).read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                if line.lower().startswith("#enddata"):
                    mode = None
                continue
            if line.startswith("/NODE"):
                mode = "NODE"
                continue
            if line.startswith("/SHELL/"):
                mode = "SHELL"
                continue
            if line.startswith("/BRICK/"):
                mode = "BRICK"
                continue
            if line.startswith("/"):
                mode = None
                continue
            if mode == "NODE":
                nid = int(raw_line[0:10])
                x = float(raw_line[10:30])
                y = float(raw_line[30:50])
                z = float(raw_line[50:70])
                nodes[nid] = (x, y, z)
            elif mode == "SHELL":
                eid = int(raw_line[0:10])
                conn = tuple(int(raw_line[10 + 10 * k : 20 + 10 * k]) for k in range(4))
                cells[eid] = conn
                cell_types.append(9)  # VTK_QUAD
            elif mode == "BRICK":
                eid = int(raw_line[0:10])
                conn = tuple(int(raw_line[10 + 10 * k : 20 + 10 * k]) for k in range(8))
                cells[eid] = conn
                cell_types.append(12)  # VTK_HEXAHEDRON
    return nodes, cells, cell_types


def build_crash_assembly_native_run(root: Path) -> tuple[Workbench, Path, str, NativeRun]:
    """Create a saved Workbench project and 2-frame 5-part OpenCourant crash NativeRun (4,059 nodes, 3,456 elements)."""
    deck_dir = root / "crash_deck"
    meta = build_crash_assembly(deck_dir)
    nodes, cells, cell_types = _parse_crash_assembly_mesh(deck_dir)
    assert len(nodes) == meta["node_count"] == 4059
    assert len(cells) == meta["element_count"] == 3456

    wb = Workbench()
    project = wb.new_native_project("5파트 충돌 조립체 결과 판독")
    node = wb.add_program_node(project, "analysis", "opencourant")
    units = {"mass": "Mg", "length": "mm", "time": "s"}
    wb.set_node_file(project, node.id, meta["starter"], units=units, unit_source="explicit deck")
    project_path = root / "crash_project.json"
    wb.save_native_project(project, project_path)

    run_id = "c4" * 16
    workdir = project.run_store / run_id
    results_dir = workdir / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    log_path = workdir / "job.log"
    log_path.write_text("NORMAL TERMINATION\nTOTAL NUMBER OF CYCLES : 1250\n", encoding="utf-8")
    (workdir / "crash_assembly_0001.out").write_text(
        "\n".join([
            " CYCLE    TIME      TIME-STEP  ELEMENT          ERROR  I-ENERGY    K-ENERGY T  K-ENERGY R  EXT-WORK",
            "     0   0.000E+00  1.950E-06 SHELL        12   0.0%   0.000E+00   4.120E+05   0.000E+00   0.000E+00",
            "  1250   2.500E-03  1.880E-06 BRICK      2410  -1.4%   1.425E+05   2.637E+05   0.000E+00   0.000E+00",
            " NORMAL TERMINATION",
            " TOTAL NUMBER OF CYCLES :     1250",
            "",
        ]),
        encoding="utf-8",
    )

    # Frame 0 (initial) & Frame 1 (pole indentation into bumper + foam core + crashbox folding)
    disp_f0 = {nid: (0.0, 0.0, 0.0) for nid in nodes}
    disp_f1: dict[int, tuple[float, float, float]] = {}
    for nid, (x, y, z) in nodes.items():
        radial = math.exp(-((x / 95.0) ** 2 + (z / 55.0) ** 2))
        if y > 58.0:
            # Rigid pole impactor translating -Y
            uy = -18.4
            ux, uz = 0.0, 0.0
        elif y >= -5.0:
            # Bumper beam & solid foam core indenting locally under the pole
            front_factor = max(0.0, (y + 180.0) / 237.0)
            uy = -18.4 * radial * (0.35 + 0.65 * front_factor)
            ux = 1.6 * (x / 240.0) * radial
            uz = 0.7 * (z / 45.0) * radial
        else:
            # Crash boxes axial compression + progressive trigger buckle
            axial = max(0.0, (y + 180.0) / 180.0)
            buckle = 1.8 * math.sin(4.0 * math.pi * axial) * axial
            uy = -7.5 * axial
            ux = buckle * (1.0 if x >= 0 else -1.0)
            uz = 0.6 * buckle
        disp_f1[nid] = (ux, uy, uz)

    _write_vtu(results_dir / "frame-000000.vtu", nodes, cells, frame_index=0, time_value=0.0, displacements=disp_f0, cell_types=cell_types)
    _write_vtu(results_dir / "frame-000001.vtu", nodes, cells, frame_index=1, time_value=0.0025, displacements=disp_f1, cell_types=cell_types)

    collected = collect_radioss_results(workdir)
    assert collected["status"] == "readable"
    assert len(collected["frames"]) == 2
    artifacts = {
        frame["vtu_file"]: file_revision(workdir / frame["vtu_file"])
        for frame in collected["frames"]
    }
    run = NativeRun(
        id=run_id,
        node_id=node.id,
        workdir=workdir,
        solver_id="radioss",
        state="completed",
        parse_state="readable",
        returncode=0,
        created_at="2026-12-07T06:00:00+00:00",
        finished_at="2026-12-07T06:00:23+00:00",
        input_path=str(meta["starter"]),
        input_revision=file_revision(meta["starter"]),
        log_path=str(log_path),
        units=units,
        unit_source="explicit deck",
        result=collected,
        snapshot={"artifacts": artifacts, "stages": [{"name": "starter", "state": "completed"}, {"name": "engine", "state": "completed"}]},
    )
    store = RunStore(project.run_store)
    store.write(run)
    store.select(node.id, run.id)
    return wb, project_path, node.id, run


def test_wb04_lut_colorbar_blue_min_to_red_max_and_nan_gray(app: QApplication, tmp_path: Path) -> None:
    wb, project_path, node_id, _ = build_crash_assembly_native_run(tmp_path)
    window = NativeAnalysisWindow(project_path, node_id, wb)
    try:
        window.resize(1920, 1080)
        window.show()
        _wait_until(app, lambda: window.native_view.frame_data is not None)
        app.processEvents()

        lut = window.native_view.viewport._lut
        assert lut is not None
        low, high = lut.GetRange()
        assert low == pytest.approx(0.0, abs=1e-6)
        assert high == pytest.approx(18.4, rel=1e-2)

        rgb_min = [0.0, 0.0, 0.0]
        rgb_mid = [0.0, 0.0, 0.0]
        rgb_max = [0.0, 0.0, 0.0]
        lut.GetColor(low, rgb_min)
        lut.GetColor(0.5 * (low + high), rgb_mid)
        lut.GetColor(high, rgb_max)

        # Engineering convention: low -> Blue, mid -> Green, high -> Red
        assert rgb_min[2] > 0.85 and rgb_min[0] < 0.05 and rgb_min[1] < 0.05, rgb_min
        assert rgb_mid[1] > 0.85 and rgb_mid[0] < 0.15 and rgb_mid[2] < 0.15, rgb_mid
        assert rgb_max[0] > 0.85 and rgb_max[1] < 0.05 and rgb_max[2] < 0.05, rgb_max
        assert lut.GetNanColor() == pytest.approx((0.55, 0.55, 0.55, 1.0))

        if window.native_view.viewport.available and window.native_view.viewport._scalar_bar is not None:
            bar_lut = window.native_view.viewport._scalar_bar.GetLookupTable()
            bar_min, bar_max = [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]
            bar_lut.GetColor(low, bar_min)
            bar_lut.GetColor(high, bar_max)
            assert bar_min[2] > 0.85 and bar_max[0] > 0.85
    finally:
        _dispose(window, app, wb)


def test_wb04_stress_and_mesh_kpi_cards_never_conflate_node_count_or_stress_measure(
    app: QApplication, tmp_path: Path,
) -> None:
    wb, project_path, node_id, run = build_crash_assembly_native_run(tmp_path)
    window = NativeAnalysisWindow(project_path, node_id, wb)
    try:
        window.resize(1920, 1080)
        window.show()
        _wait_until(app, lambda: window.native_view.frame_data is not None)

        # 1) DISP-only 5-part OpenCourant/OpenRadioss crash run: stress card must honestly report '응력 요약 없음'
        assert window.kpi_stress_title.text() == "최대 응력"
        assert window.kpi_stress_value.text() == "응력 요약 없음"
        assert "현재 프레임 요약에 응력장이 포함되지 않았습니다" in window.kpi_stress_value.toolTip()
        assert "절점" not in window.kpi_stress_value.text()
        assert window.kpi_nodes_title.text() == "메시 규모"
        assert "4,059 절점" in window.kpi_nodes_value.text()

        # 1b) Verified full CalculiX parse (parse_state == 'readable', non-Radioss, no unsummarized VTU stress) -> '응력 출력 없음'
        run.solver_id = "calculix"
        run.result = copy.deepcopy(run.result)
        run.result["summary"]["solver_id"] = "calculix"
        window._runs[run.id] = run
        window._displayed_result = None
        window._show_run(run)
        app.processEvents()
        assert window.kpi_stress_title.text() == "최대 응력"
        assert window.kpi_stress_value.text() == "응력 출력 없음"
        assert "이 결과 프레임에는 응력장이 포함되어 있지 않습니다." in window.kpi_stress_value.toolTip()

        # 1c) Non-readable parse OR unsummarized stress array in VTU -> '응력 요약 없음' (never false '응력 출력 없음')
        run.parse_state = "partial"
        window._displayed_result = None
        window._show_run(run)
        app.processEvents()
        assert window.kpi_stress_value.text() == "응력 요약 없음"

        run.parse_state = "readable"
        unsummarized_vtu = run.workdir / "results" / "unsummarized_stress.vtu"
        unsummarized_vtu.write_text(
            '<VTKFile type="UnstructuredGrid"><UnstructuredGrid><Piece NumberOfPoints="1" NumberOfCells="0">'
            '<PointData><DataArray type="Float32" Name="STRESS" NumberOfComponents="6" format="ascii">'
            '10 20 30 1 2 3</DataArray></PointData></Piece></UnstructuredGrid></VTKFile>',
            encoding="utf-8",
        )
        run.result = copy.deepcopy(run.result)
        run.result["frames"][1]["vtu_file"] = "results/unsummarized_stress.vtu"
        window._displayed_result = None
        window._show_run(run)
        app.processEvents()
        assert window.kpi_stress_value.text() == "응력 요약 없음"
        run.solver_id = "radioss"

        # 2) Multi-part assembly with nodal tensor STRESS components + unknown subcomponent + reaction equilibrium (sum F = 0)
        tensor_frame = {
            "index": 1,
            "step": 2,
            "increment": 8,
            "value": 1.0,
            "summary": {"max_displacement": 0.421, "mesh_node_count": 4880, "mesh_element_count": 3456},
            "fields": [
                {
                    "name": "DISP",
                    "components": [{"name": "D1"}, {"name": "D2"}, {"name": "D3"}],
                    "summary": {"components": [{"name": "D1", "minimum": -0.1, "maximum": 0.421}]},
                },
                {
                    "name": "STRESS",
                    "components": [
                        {"name": "SXX"}, {"name": "SYY"}, {"name": "SZZ"},
                        {"name": "SXY"}, {"name": "SYZ"}, {"name": "SZX"},
                        {"name": "NON_STRESS_AUX"},
                    ],
                    "summary": {
                        "components": [
                            {"name": "SXX", "minimum": -215.4, "maximum": 185.2},
                            {"name": "NON_STRESS_AUX", "minimum": -99999.0, "maximum": 99999.0},
                        ]
                    },
                },
            ],
        }
        run.result = {
            "status": "readable",
            "summary": {"frame_index": 1},
            "frames": [tensor_frame],
            "dat": {
                "status": "readable",
                "frame": {"step": 2, "increment": 8, "value": 1.0},
                "sets": {
                    "REAR_MOUNT_LEFT": {"nodal_forces": {1: [1, 2, 3]}, "total_force": [-620.0, 1450.0, -310.0]},
                    "REAR_MOUNT_RIGHT": {"nodal_forces": {2: [1, 2, 3]}, "total_force": [-580.0, 1350.0, -590.0]},
                    "BUMPER_IMPACT_LOAD": {"nodal_forces": {3: [1, 2, 3]}, "total_force": [1200.0, -2800.0, 900.0]},
                },
            },
        }
        window._runs[run.id] = run
        window._displayed_result = None
        window._show_run(run)
        app.processEvents()

        assert window.kpi_stress_title.text() == "최대 응력 성분 절대값"
        assert window.kpi_stress_value.text() == "215.4 MPa"
        assert window.kpi_nodes_value.text() == "4,880 절점 · 3,456 요소"
        assert window.kpi_dat_value.text() == "평형 확인 (∑F ≈ 0)"

        # 3) Scalar Von Mises stress field present
        vm_frame = dict(
            tensor_frame,
            fields=[
                tensor_frame["fields"][0],
                {
                    "name": "3DELEM_Von_Mises",
                    "components": [{"name": "VM"}],
                    "summary": {"components": [{"name": "VM", "minimum": 1.2, "maximum": 248.6}]},
                },
            ],
        )
        run.result = dict(run.result, frames=[vm_frame])
        window._displayed_result = None
        window._show_run(run)
        app.processEvents()

        assert window.kpi_stress_title.text() == "최대 Von Mises 응력"
        assert window.kpi_stress_value.text() == "248.6 MPa"

        # 4) ExpertWindow handoff draft preserves single unit line + clear stress measure
        window.request_expert_debate()
        expert = window._expert_window
        assert expert is not None
        draft = expert.question.toPlainText()
        assert draft.count("단위: Mg · mm · s (MPa)") == 1
        assert "선언 단위:" not in draft
        assert "최대 Von Mises 응력: 248.6 MPa" in draft
    finally:
        _dispose(window, app, wb)


def test_wb04_unit_display_deduplicated_across_result_tab_and_restored_on_input_tab(
    app: QApplication, tmp_path: Path,
) -> None:
    wb, project_path, node_id, run = build_crash_assembly_native_run(tmp_path)
    window = NativeAnalysisWindow(project_path, node_id, wb)
    try:
        window.resize(1920, 1080)
        window.show()
        _wait_until(app, lambda: window.native_view.frame_data is not None)
        app.processEvents()

        assert window.output_tabs.currentIndex() == 2
        expected_pill = "단위: Mg · mm · s (MPa)"
        assert window.result_unit_badge.isVisible()
        assert window.result_unit_badge.text() == expected_pill
        assert "입력 덱 명시" in window.result_unit_badge.toolTip()
        assert not window.unit_badge.isVisible()
        assert "단위:" not in window.native_view.source.text()
        assert "선언 단위:" not in window.result_text.toPlainText()

        visible_matching_pills = [
            lbl for lbl in window.findChildren(QLabel)
            if lbl.isVisible() and lbl.text() == expected_pill
        ]
        assert len(visible_matching_pills) == 1

        # Switching to '입력 덱' tab restores the header unit pill
        window.output_tabs.setCurrentIndex(0)
        app.processEvents()
        assert window.unit_badge.isVisible()
        assert window.unit_badge.text() == expected_pill

        # Switching back to '결과' tab hides the duplicate header pill again
        window.output_tabs.setCurrentIndex(2)
        app.processEvents()
        assert not window.unit_badge.isVisible()

        # If a historical run has DIFFERENT units from current input, both badges stay visible
        window._runs[window._displayed_run_id].units = {"length": "m", "force": "N"}
        window.show_result()
        app.processEvents()
        assert window.unit_badge.isVisible()
        assert window.result_unit_badge.isVisible()
        assert window.unit_badge.text() == expected_pill
        assert window.result_unit_badge.text() == "단위: m · N (Pa)"

        # Differing time ('s' vs 'ms') or temperature ('K' vs 'C') must NEVER hide unit_badge
        # even when short badge text ('단위: mm · N (MPa)') looks identical!
        ref = wb.input_file(window.project, node_id)
        assert ref is not None
        ref.units = {"length": "mm", "force": "N", "time": "s"}
        window._runs[window._displayed_run_id].units = {"length": "mm", "force": "N", "time": "ms"}
        window.show_result()
        app.processEvents()
        assert window.unit_badge.text() == "단위: mm · N (MPa)"
        assert window.result_unit_badge.text() == "단위: mm · N (MPa)"
        assert window.unit_badge.isVisible()

        ref.units = {"length": "mm", "force": "N", "temperature": "K"}
        window._runs[window._displayed_run_id].units = {"length": "mm", "force": "N", "temperature": "C"}
        window.show_result()
        app.processEvents()
        assert window.unit_badge.text() == "단위: mm · N (MPa)"
        assert window.result_unit_badge.text() == "단위: mm · N (MPa)"
        assert window.unit_badge.isVisible()

        # When full canonical unit dict matches again, duplicate header badge hides on result tab
        window._runs[window._displayed_run_id].units = {"length": "mm", "force": "N", "temperature": "K"}
        window.show_result()
        app.processEvents()
        assert not window.unit_badge.isVisible()
    finally:
        _dispose(window, app, wb)


def test_wb04_hidden_tab_camera_autofit_and_3d_isometric_framing(
    app: QApplication, tmp_path: Path,
) -> None:
    if vtk is None:
        pytest.skip("VTK is required for 3D camera projection verification")

    wb, project_path, node_id, _ = build_crash_assembly_native_run(tmp_path)
    window = NativeAnalysisWindow(project_path, node_id, wb)
    try:
        _ensure_headless_vtk_viewport(window.native_view.viewport)
        # Force frame load to complete while '결과' tab is HIDDEN (user viewing '로그' tab)
        window.output_tabs.setCurrentIndex(1)
        window.resize(1920, 1080)
        window.show()
        _wait_until(app, lambda: window.native_view.frame_data is not None)
        app.processEvents()
        assert window.output_tabs.currentIndex() == 1
        assert window.native_view._needs_camera_fit is True

        # Switch to '결과' tab: camera must auto-fit after layout settles
        window.output_tabs.setCurrentIndex(2)
        _wait_until(app, lambda: not window.native_view._needs_camera_fit)
        app.processEvents()

        vp = window.native_view.viewport
        assert vp.width() >= 900 and vp.height() >= 500
        assert vp.available and vp._renderer is not None
        cam = vp._renderer.GetActiveCamera()
        pos = np.array(cam.GetPosition(), dtype=float)
        focal = np.array(cam.GetFocalPoint(), dtype=float)
        offset = pos - focal
        # Isometric direction: non-trivial X, Y, Z offsets (not flat top-down +Z)
        assert offset[0] > 50.0 and offset[1] > 30.0 and offset[2] > 40.0, offset

        # Project all 8 corners of the 5-part crash assembly bounding box to normalized display coords
        rw_w, rw_h = vp._vtk_widget.GetRenderWindow().GetSize()
        dpr = max(float(vp.devicePixelRatioF()), 1.0)
        assert (rw_w, rw_h) == (round(vp.width() * dpr), round(vp.height() * dpr))
        projected = _project_bounds_corners_normalized(vp)
        xs_norm = [pt[0] for pt in projected]
        ys_norm = [pt[1] for pt in projected]
        assert min(xs_norm) >= 0.02 and max(xs_norm) <= 0.98, xs_norm
        assert min(ys_norm) >= 0.02 and max(ys_norm) <= 0.98, ys_norm
        span_x = max(xs_norm) - min(xs_norm)
        span_y = max(ys_norm) - min(ys_norm)
        # Assembly fills the 3D viewport prominently without clipping
        assert span_x >= 0.45 or span_y >= 0.45, (span_x, span_y)
    finally:
        _dispose(window, app, wb)


def test_wb04_camera_hidpi_unit_cube_noclip_and_preset_retention_across_frames(
    app: QApplication, tmp_path: Path,
) -> None:
    if vtk is None:
        pytest.skip("VTK is required for 3D camera projection verification")

    # (a) Real QT_SCALE_FACTOR=1.5 subprocess verification: RenderWindow & interactor stay at physical size (1200x900)
    probe_code = """
import os, sys
from PySide6.QtWidgets import QApplication
from apps.workbench_qt.native_result_view import _NativeViewport
from apps.workbench_qt.viewport import vtk

app = QApplication([])
vp = _NativeViewport()
rw = vtk.vtkRenderWindow()
rw.SetOffScreenRendering(1)
iren = vtk.vtkGenericRenderWindowInteractor()
iren.SetRenderWindow(rw)
renderer = vtk.vtkRenderer()
rw.AddRenderer(renderer)
class _Shim:
    def GetRenderWindow(self):
        return rw
vp._renderer = renderer
vp._vtk_widget = _Shim()
vp._render = lambda: None
vp.available = True
vp.resize(800, 600)
vp.show()
app.processEvents()
vp._sync_render_window_size()
dpr = float(vp.devicePixelRatioF())
assert abs(dpr - 1.5) < 1e-3, f"Expected DPR 1.5, got {dpr}"
assert tuple(rw.GetSize()) == (1200, 900), f"RenderWindow size {rw.GetSize()}"
assert tuple(iren.GetSize()) == (1200, 900), f"Interactor size {iren.GetSize()}"
vp.close()
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = "1.5"
    repo_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join([repo_root, str(Path(__file__).resolve().parent)])
    proc = subprocess.run([sys.executable, "-c", probe_code], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"HiDPI probe failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"

    # (b) Unit-cube [0, 1]^3 zero-clipping verification across isometric, front, top, and reset_camera
    from apps.workbench_qt.native_result_view import _NativeViewport

    cube_vp = _NativeViewport()
    try:
        _ensure_headless_vtk_viewport(cube_vp)
        cube_vp.resize(800, 600)
        cube_vp.show()
        app.processEvents()

        pts = vtk.vtkPoints()
        for z in (0.0, 1.0):
            for y in (0.0, 1.0):
                for x in (0.0, 1.0):
                    pts.InsertNextPoint(x, y, z)
        cube = vtk.vtkUnstructuredGrid()
        cube.SetPoints(pts)
        hexa = vtk.vtkHexahedron()
        for idx, pt_id in enumerate((0, 1, 3, 2, 4, 5, 7, 6)):
            hexa.GetPointIds().SetId(idx, pt_id)
        cube.InsertNextCell(hexa.GetCellType(), hexa.GetPointIds())
        cube_vp.show_component(cube)

        cube_vp.reset_camera(use_default_iso=True)
        for preset in ("iso", "front", "top", None):
            if preset is None:
                cube_vp.reset_camera()
            else:
                cube_vp.set_camera_preset(preset)
            projected = _project_bounds_corners_normalized(cube_vp)
            for nx, ny in projected:
                assert 0.0 < 0.02 <= nx <= 0.98 < 1.0, (preset, projected)
                assert 0.0 < 0.02 <= ny <= 0.98 < 1.0, (preset, projected)
    finally:
        cube_vp.close()
        cube_vp.deleteLater()

    # (c) Switching frames within the same run preserves 'top' and 'front' orientations; switching run resets to iso
    wb, project_path, node_id, run = build_crash_assembly_native_run(tmp_path)
    window = NativeAnalysisWindow(project_path, node_id, wb)
    try:
        _ensure_headless_vtk_viewport(window.native_view.viewport)
        window.resize(1920, 1080)
        window.show()
        _wait_until(app, lambda: window.native_view.frame_data is not None)
        app.processEvents()
        assert window.native_view.frame_data.frame["index"] == 1

        vp = window.native_view.viewport
        cam = vp._renderer.GetActiveCamera()

        # Switch camera to 'top' (+Z axis) on frame 1
        vp.set_camera_preset("top")
        offset_top = np.array(cam.GetPosition()) - np.array(cam.GetFocalPoint())
        assert abs(offset_top[0]) < 1e-3 and abs(offset_top[1]) < 1e-3 and offset_top[2] > 100.0, offset_top

        # Switch frame_selector to frame 0 of the SAME run -> must preserve 'top' orientation!
        idx_f0 = window.frame_selector.findData(0)
        assert idx_f0 >= 0
        window.frame_selector.setCurrentIndex(idx_f0)
        _wait_until(
            app,
            lambda: window.native_view.frame_data is not None
            and window.native_view.frame_data.frame["index"] == 0,
        )
        app.processEvents()
        offset_after_f0 = np.array(cam.GetPosition()) - np.array(cam.GetFocalPoint())
        up_after_f0 = np.array(cam.GetViewUp())
        assert abs(offset_after_f0[0]) < 1e-3 and abs(offset_after_f0[1]) < 1e-3 and offset_after_f0[2] > 100.0, offset_after_f0
        assert up_after_f0 == pytest.approx((0.0, 1.0, 0.0), abs=1e-3)

        # Switch camera to 'front' (-Y/+0.15Z) on frame 0, then switch back to frame 1 -> must preserve 'front'!
        vp.set_camera_preset("front")
        idx_f1 = window.frame_selector.findData(1)
        assert idx_f1 >= 0
        window.frame_selector.setCurrentIndex(idx_f1)
        _wait_until(
            app,
            lambda: window.native_view.frame_data is not None
            and window.native_view.frame_data.frame["index"] == 1,
        )
        app.processEvents()
        offset_after_f1 = np.array(cam.GetPosition()) - np.array(cam.GetFocalPoint())
        assert abs(offset_after_f1[0]) < 1e-3 and offset_after_f1[1] < -100.0 and offset_after_f1[2] > 10.0, offset_after_f1

        # Switching to a DIFFERENT run.id resets camera orientation back to default isometric
        other_run = copy.deepcopy(run)
        other_run.id = "d5" * 16
        window.native_view.set_selection(other_run, 1)
        _wait_until(app, lambda: window.native_view.frame_data is not None)
        app.processEvents()
        offset_new_run = np.array(cam.GetPosition()) - np.array(cam.GetFocalPoint())
        assert offset_new_run[0] > 50.0 and offset_new_run[1] > 30.0 and offset_new_run[2] > 40.0, offset_new_run
    finally:
        _dispose(window, app, wb)


def test_wb04_stress_detection_handles_von_mises_large_vtu_and_dict_fields(tmp_path):
    """Verify 'von Mises' array names, >16 MiB VTU header scans, and Code_Aster dict fields."""
    import copy
    import types
    import vtk
    from vtk.util.numpy_support import numpy_to_vtk

    app = QApplication.instance() or QApplication([])
    wb, project_path, node_id, run = build_crash_assembly_native_run(tmp_path)
    window = NativeAnalysisWindow(project_path, node_id, wb)
    try:
        # 1) Loaded grid with a space-separated "von Mises" point array returns '응력 요약 없음'
        frame_vm = copy.deepcopy(run.result["frames"][0])
        frame_vm["fields"] = [f for f in frame_vm.get("fields", []) if f.get("name") == "DISP"]
        run_vm = copy.deepcopy(run)
        run_vm.solver_id = "calculix"
        run_vm.parse_state = "readable"
        run_vm.result = {
            "status": "readable",
            "summary": {"solver_id": "calculix"},
            "frames": [frame_vm],
            "exchange_files": [frame_vm["vtu_file"]],
        }
        grid = vtk.vtkUnstructuredGrid()
        pts = vtk.vtkPoints()
        pts.InsertNextPoint(0.0, 0.0, 0.0)
        pts.InsertNextPoint(1.0, 0.0, 0.0)
        grid.SetPoints(pts)
        vm_arr = numpy_to_vtk(np.array([100.0, 400.0], dtype=float), deep=True)
        vm_arr.SetName("von Mises")
        grid.GetPointData().AddArray(vm_arr)
        window.native_view._key = repr((
            run_vm.id, 0, frame_vm, run_vm.snapshot.get("artifacts", {}), run_vm.units,
            run_vm.unit_source, run_vm.parse_state, run_vm.stale, run_vm.stale_reason,
        ))
        window.native_view.native_grid = grid
        window.native_view.frame_data = types.SimpleNamespace(frame=frame_vm)
        window._runs[run_vm.id] = run_vm
        window._displayed_run_id = run_vm.id
        window.frame_selector.blockSignals(True)
        window.frame_selector.clear()
        window.frame_selector.addItem("프레임 1", 0)
        window.frame_selector.setCurrentIndex(0)
        window.frame_selector.blockSignals(False)
        window.show_result()
        assert window.kpi_stress_value.text() == "응력 요약 없음"

        # 2) >16 MiB VTU file with Name="STRESS" before AppendedData returns '응력 요약 없음' pre-load
        large_vtu = run.workdir / "results" / "large_unsummarized.vtu"
        header = (
            b'<?xml version="1.0"?>\n<VTKFile type="UnstructuredGrid">\n<PointData>\n'
            b'<DataArray type="Float64" Name="STRESS" NumberOfComponents="6"/>\n'
            b'</PointData>\n<AppendedData encoding="raw">\n_'
        )
        large_vtu.write_bytes(header + (b"A" * (17 * 1024 * 1024)) + b"\n</AppendedData>\n</VTKFile>\n")
        assert large_vtu.stat().st_size > 16 * 1024 * 1024
        frame_large = copy.deepcopy(frame_vm)
        frame_large["vtu_file"] = "results/large_unsummarized.vtu"
        run_large = copy.deepcopy(run_vm)
        run_large.id = "e1" * 16
        run_large.result = {
            "status": "readable",
            "summary": {"solver_id": "calculix"},
            "frames": [frame_large],
            "exchange_files": ["results/large_unsummarized.vtu"],
        }
        window.native_view._key = (run_large.id, 0)
        window.native_view.native_grid = None
        window.native_view.frame_data = None
        window._runs[run_large.id] = run_large
        window._displayed_run_id = run_large.id
        window.show_result()
        assert window.kpi_stress_value.text() == "응력 요약 없음"

        # 3) Code_Aster dict-shaped displacement-only fields complete cleanly and display '응력 출력 없음'
        clean_vtu = run.workdir / "results" / "clean_disp_only.vtu"
        clean_vtu.write_bytes(
            b'<?xml version="1.0"?>\n<VTKFile type="UnstructuredGrid"><PointData>'
            b'<DataArray type="Float64" Name="DISP" NumberOfComponents="3"/></PointData></VTKFile>\n'
        )
        run_aster = copy.deepcopy(run_vm)
        run_aster.id = "f2" * 16
        run_aster.solver_id = "code_aster"
        run_aster.parse_state = "readable"
        run_aster.result = {
            "status": "readable",
            "summary": {"solver_id": "code_aster", "max_displacement": 0.25},
            "frames": [{
                "index": 0,
                "time": 1.0,
                "name": "Frame 0",
                "vtu_file": "results/clean_disp_only.vtu",
                "fields": {
                    "DISP": {"name": "DISP", "components": ["DX", "DY", "DZ", "Magnitude"], "type": "vector"}
                },
                "summary": {"max_displacement": 0.25, "mesh_node_count": 100},
            }],
            "exchange_files": ["results/clean_disp_only.vtu"],
        }
        window.native_view._key = (run_aster.id, 0)
        window.native_view.native_grid = None
        window.native_view.frame_data = None
        window._runs[run_aster.id] = run_aster
        window._displayed_run_id = run_aster.id
        window.show_result()
        assert window.kpi_stress_value.text() == "응력 출력 없음"
        assert window.field_table.rowCount() >= 1
    finally:
        _dispose(window, app, wb)
