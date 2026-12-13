"""Recorded-run selection and explicit execution in Qt (mocked job service)."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
pytest.importorskip("PySide6")
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from apps.workbench_qt.native_analysis import NativeAnalysisWindow
from caelab.workbench import Workbench
from caelab.native.run_store import NativeRun, utc_now


@pytest.fixture(autouse=True)
def isolated_theme(tmp_path, monkeypatch):
    from apps.workbench_qt.theme import set_theme_mode
    monkeypatch.setenv('CAELAB_UI_SETTINGS_PATH', str(tmp_path / 'ui.ini'))
    set_theme_mode('dark')
    try:
        yield
    finally:
        set_theme_mode('dark')


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def analysis(app, tmp_path, monkeypatch):
    wb = Workbench()
    project = wb.new_native_project("선택 실행 검사")
    node = wb.add_program_node(project, "analysis", "calculix")
    deck = tmp_path / "입력 A.inp"
    deck.write_text("*HEADING\nA\n", encoding="utf-8")
    wb.set_node_file(project, node.id, deck, units={"length": "mm"})
    wb.save_native_project(project, tmp_path / "연구.json")
    state = SimpleNamespace(runs=[], selected=None, submitted=[], cancelled=[], close=True)
    monkeypatch.setattr(wb, "native_runs", lambda *args: list(state.runs), raising=False)
    monkeypatch.setattr(wb, "selected_native_run", lambda *args: state.selected, raising=False)
    def select(project, node_id, run_id):
        state.selected = next(run for run in state.runs if run.id == run_id)
    monkeypatch.setattr(wb, "select_native_run", select, raising=False)
    def submit(project, node_id, timeout):
        state.submitted.append((wb.input_file(project, node_id).path, timeout))
        run = make_run(tmp_path, "new", "running", "pending", {})
        state.runs.append(run)
        state.selected = run
        return run
    monkeypatch.setattr(wb, "submit_native", submit, raising=False)
    monkeypatch.setattr(wb, "cancel_native_run", lambda run_id: state.cancelled.append(run_id), raising=False)
    monkeypatch.setattr(wb, "close", lambda: state.close, raising=False)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.Ok)
    window = NativeAnalysisWindow(project.path, node.id, wb)
    yield window, state
    state.close = True
    window.close()


def make_run(root, identifier, state, parse_state, result):
    directory = root / identifier
    directory.mkdir(exist_ok=True)
    log = directory / "solver.log"
    log.write_text(f"log for {identifier}", encoding="utf-8")
    return NativeRun(id=identifier, state=state, parse_state=parse_state,
                           result=result, node_id="", created_at="2026-10-24 09:00",
                           input_path=str(root / f"{identifier}.inp"), input_revision="a" * 64,
                           units={"length": "mm"}, workdir=directory, log_path=str(log),
                           error="", stale=False, stale_reason="", snapshot={},
                           unit_source="test declaration",
                           finished_at=utc_now() if state in {"completed", "failed", "cancelled", "interrupted"} else None)


def result(value):
    return {"summary": {"frame_index": 0}, "warnings": [], "frames": [
        {"index": 0, "step": 1, "increment": 1, "value": 1.0, "analysis_type": 0,
         "fields": [{"name": "DISP", "components": [{"name": "D1"}, {"name": "D2"}, {"name": "D3"}],
                     "coverage": {"record_count": 4, "mesh_node_count": 4}}],
         "summary": {"max_displacement": value}, "vtu_file": "results/frame-000001.vtu"}]}


def test_viewing_old_run_preserves_selection_while_new_run_is_active(analysis, tmp_path):
    window, state = analysis
    assert state.submitted == []
    old = make_run(tmp_path, "old", "completed", "readable", result(123.5))
    state.runs = [old]
    state.selected = old
    window.refresh_runs()
    assert "123.5 mm" in window.result_text.toPlainText()
    window.start_run()
    assert len(state.submitted) == 1
    assert state.selected.id == "new"
    assert "123.5" not in window.result_text.toPlainText()
    assert "new.inp" in window.run_source.text()
    window.run_selector.setCurrentIndex(window.run_selector.findData("old"))
    window.refresh_runs()
    assert state.selected is old
    assert window.log.toPlainText() == "log for old"
    assert "123.5 mm" in window.result_text.toPlainText()
    # Cancel the owned running job even when a past run is selected for viewing.
    window.cancel_run()
    assert state.cancelled == ["new"]
    assert state.submitted[0][0].endswith("입력 A.inp")


@pytest.mark.parametrize("terminal,parsed", [("failed", "failed"), ("cancelled", "missing"),
                                             ("completed", "unsupported"), ("interrupted", "pending")])
def test_new_failed_or_unreadable_run_never_shows_old_success(analysis, tmp_path, terminal, parsed):
    window, state = analysis
    previous = make_run(tmp_path, "success", "completed", "readable", result(876.5))
    current = make_run(tmp_path, "current", terminal, parsed, {})
    state.runs, state.selected = [previous, current], previous
    window.refresh_runs()
    assert "876.5" in window.result_text.toPlainText()
    window.run_selector.setCurrentIndex(window.run_selector.findData("current"))
    assert "876.5" not in window.result_text.toPlainText()
    assert window.log.toPlainText() == "log for current"
    assert "판독한 결과 프레임이 없습니다" in window.result_text.toPlainText()
    assert "current.inp" in window.run_source.text()


def test_changed_project_requires_explicit_reload_before_running_other_input(analysis, tmp_path):
    window, state = analysis
    other = tmp_path / "입력 B.inp"
    other.write_text("*HEADING\nB\n", encoding="utf-8")
    disk_project = window.workbench.open_native_project(window.project.path)
    window.workbench.set_node_file(disk_project, window.node_id, other)
    window.workbench.save_native_project(disk_project)
    window.refresh_runs()
    assert not window.run_action.isEnabled()
    assert "프로젝트가 변경" in window.status.text()
    window.start_run()
    assert state.submitted == []
    assert "입력 A.inp" in window.input_heading.text()
    window.reload_project()
    assert "입력 B.inp" in window.input_heading.text()
    window.start_run()
    assert state.submitted[0][0] == str(other)


def test_same_time_frames_have_distinct_selection_and_values(analysis, tmp_path):
    window, state = analysis
    parsed = result(1.25)
    parsed["frames"].append({**parsed["frames"][0], "index": 1, "step": 2,
                             "summary": {"max_displacement": 2.5}})
    parsed["summary"]["frame_index"] = 1
    parsed["warnings"] = ["PVD 축은 프레임 번호입니다."]
    run = make_run(tmp_path, "frames", "completed", "readable", parsed)
    state.runs, state.selected = [run], run
    window.refresh_runs()
    assert "2.5 mm" in window.result_text.toPlainText()
    window.frame_selector.setCurrentIndex(0)
    window.refresh_runs()
    assert window.frame_selector.currentData() == 0
    assert "1.25 mm" in window.result_text.toPlainText()
    assert "프레임 번호" in window.result_text.toPlainText()


def test_close_waits_for_owned_process_termination(analysis):
    window, state = analysis
    state.close = False
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted()
    assert window.timer.isActive()
    assert "종료하고 있습니다" in window.run_status.text()
    state.close = True
    window.closeEvent(event)
    assert event.isAccepted()
    assert not window.timer.isActive()


def test_polling_keeps_log_scroll_and_allows_cancel_while_reading(analysis, app, tmp_path):
    window, state = analysis
    run = make_run(tmp_path, "reading", "completed", "reading", {})
    Path(run.log_path).write_text("\n".join(f"line {i}" for i in range(200)), encoding="utf-8")
    state.runs, state.selected = [run], run
    window._owned_run_ids.add(run.id)
    window.show()
    window.refresh_runs()
    app.processEvents()
    scroll = window.log.verticalScrollBar()
    scroll.setValue(5)
    with Path(run.log_path).open("a", encoding="utf-8") as stream:
        stream.write("\nappended line")
    window.refresh_runs()
    assert scroll.value() == 5
    assert not window.run_action.isEnabled()
    assert window.cancel_action.isEnabled()
    assert "결과 판독 중" in window.active_status.text()
    window.cancel_run()
    assert state.cancelled == [run.id]


def test_dat_only_sets_are_visible_without_inventing_frd_or_reaction(analysis, tmp_path):
    window, state = analysis
    parsed = {"frames": [], "summary": {}, "warnings": [], "dat": {
        "status": "readable", "frame": {"step": None, "increment": None, "value": 1.0},
        "max_displacement": .25, "sets": {"SUPPORT": {"total_force": [1., 2., 3.]}}, "warnings": []}}
    run = make_run(tmp_path, "dat-only", "completed", "readable", parsed)
    run.units["force"] = "N"
    state.runs, state.selected = [run], run
    window.refresh_runs()
    text = window.result_text.toPlainText()
    assert "DAT 판독 절점 중 최대 변위: 0.25 mm" in text
    assert "집합 SUPPORT" in text and "절점력 합계 원값: (1, 2, 3) N" in text
    assert "반력" not in text
    assert window.frame_selector.count() == 0
    assert window.dat_frame_label.text() == '최종 프레임 · 값 1.0'
    assert 'DAT 최종 프레임 · 값 1.0' in text
    assert 'None' not in text
    assert window.result_unit_badge.text() == '단위: mm · N (MPa)'


def test_parent_reports_the_selected_viewer_file_and_counts_each_flag_once(app, tmp_path, monkeypatch):
    from apps.workbench_qt.project_window import ProjectWindow
    from caelab.native import evidence
    from caelab.native.run_store import RunStore
    from test_native_evidence import make_run

    run = make_run(tmp_path)
    wb = Workbench()
    project = wb.new_native_project()
    solver = wb.add_program_node(project, "analysis", "calculix")
    pv = wb.add_program_node(project, "results", "paraview")
    pmx = wb.add_program_node(project, "results", "prepomax")
    expert = wb.add_program_node(project, "expert", "expert")
    wb.set_node_file(project, solver.id, run.input_path, units=run.units, unit_source=run.unit_source)
    for viewer in (pv, pmx):
        wb.connect_nodes(project, solver.id, viewer.id)
    wb.connect_nodes(project, pv.id, expert.id, source_role="input")
    wb.save_native_project(project, tmp_path / "project.json")
    run.node_id = solver.id
    store = RunStore(project.run_store)
    store.write(run)
    store.select(solver.id, run.id)
    pvd = evidence.native_results_file(run)
    frd = evidence.native_results_file(run, native_format="frd")
    monkeypatch.setattr(evidence, "_sha", lambda *_: pytest.fail("polling rehashed the exchange"))
    win = ProjectWindow(workbench=wb, project_path=project.path)
    try:
        box = win.boxes[pv.id]
        assert box.file_label == pvd.name and pvd.name in box.toolTip()
        assert win.boxes[pmx.id].file_label == win.boxes[expert.id].file_label == frd.name
        assert Path(win.project.input_file(pv.id).path) == frd
        assert "확인 필요 3개" in win.project_brief_body.text()
        box.setSelected(True)
        win._selection_changed()
        assert win.input_value.text() == pvd.name and pvd.name in win.input_value.toolTip()
        assert pvd.name in win._box_name(box)
        saved = pvd.read_bytes()
        pvd.write_bytes(saved + b" ")
        win._poll_runs()
        assert "변경됨" in win.input_summary.text()
        pvd.unlink()
        win._poll_runs()
        # The store rejects the whole selection if a recorded asset disappears.
        assert win.boxes[solver.id].state == "failed" and win._needs_upstream(box)
        assert not win.input_value.text() and not win.input_value.toolTip()
        assert frd.name not in box.file_label + box.toolTip()
        pvd.write_bytes(saved)
        win._poll_runs()
        assert win.input_value.text() == pvd.name and not win._needs_upstream(box)
        win.scene.clearSelection()
        assert "확인 필요 3개" in win.project_brief_body.text()
        assert not wb.jobs.launches
    finally:
        win._dirty = False
        win.close()


@pytest.mark.parametrize("state", ["completed", "cancelled"])
def test_parent_can_open_the_unhashed_preserved_frd_after_interrupted_conversion(app, tmp_path, monkeypatch, state):
    from apps.workbench_qt.project_window import ProjectWindow
    from caelab.native import evidence
    from caelab.native.input_snapshot import fingerprint
    from caelab.native.run_store import RunStore
    from test_native_evidence import make_run

    run = make_run(tmp_path)
    wb = Workbench()
    project = wb.new_native_project()
    solver = wb.add_program_node(project, "analysis", "calculix")
    pmx = wb.add_program_node(project, "results", "prepomax")
    wb.set_node_file(project, solver.id, run.input_path, units=run.units, unit_source=run.unit_source)
    wb.connect_nodes(project, solver.id, pmx.id)
    wb.save_native_project(project, tmp_path / "project.json")
    frd = run.workdir / "model.frd"
    run.node_id, run.state, run.parse_state = solver.id, state, "failed"
    run.snapshot.update(preserved_frd=fingerprint(frd), artifacts={}, outputs={})
    run.result = {"status": "failed", "warnings": [evidence.PreservedFRD.warning]}
    store = RunStore(project.run_store)
    store.write(run)
    store.select(solver.id, run.id)
    opened = []

    def launch(project, node_id):
        assert node_id == pmx.id
        selected = wb.resolve_evidence_run(project, node_id)
        opened.append(evidence.native_results_file(selected, native_format="frd"))
        return SimpleNamespace(state="running", error="", pid=1)

    monkeypatch.setattr(wb, "open_native_results", launch)
    monkeypatch.setattr(evidence, "_sha", lambda *_: pytest.fail("unrecorded FRD digest"))
    win = ProjectWindow(workbench=wb, project_path=project.path)
    try:
        box = win.boxes[pmx.id]
        box.setSelected(True)
        win._selection_changed()
        assert box.file_label == "model.frd" and box.status_warning
        assert "SHA-256" in box.toolTip() and "SHA-256" in win.program_summary.text()
        assert "output" not in win.project.nodes[solver.id].files
        assert not win._needs_upstream(box)
        win.open_selected()
        assert opened == [frd]
        frd.write_bytes(b"tampered")
        win._poll_runs()
        assert "변경됨" in win.input_summary.text()
        with pytest.raises(ValueError, match="변경"):
            evidence.native_results_file(run, native_format="frd")
    finally:
        win._dirty = False
        win.close()


def test_parent_updates_connected_result_when_other_window_selects_failed_run(app, tmp_path):
    from apps.workbench_qt.project_window import ProjectWindow
    from caelab.native.run_store import NativeRun, RunStore
    from caelab.project import file_revision

    wb = Workbench()
    project = wb.new_native_project()
    node = wb.add_program_node(project, "analysis", "calculix")
    output_node = wb.add_program_node(project, "results", "paraview")
    deck = tmp_path / "source.inp"
    deck.write_text("*HEADING\nsource\n")
    wb.set_node_file(project, node.id, deck)
    wb.save_native_project(project, tmp_path / "project.json")
    store = RunStore(project.run_store)
    success = NativeRun("a" * 32, node.id, store.root / ("a" * 32),
                        state="completed", parse_state="readable", input_path=str(deck),
                        input_revision=file_revision(deck), unit_source="user")
    success.workdir.mkdir(parents=True)
    raw = success.workdir / "model.frd"
    raw.write_text("saved result")
    success.snapshot["outputs"] = {"model.frd": file_revision(raw)}
    store.write(success)
    wb.select_native_run(project, node.id, success.id)
    wb.connect_nodes(project, node.id, output_node.id)
    wb.save_native_project(project)
    window = ProjectWindow(workbench=wb, project_path=project.path)
    try:
        result_box = window.boxes[output_node.id]
        assert result_box.state == "ready"
        assert result_box.file_label == "model.frd"
        failure = NativeRun("b" * 32, node.id, store.root / ("b" * 32), state="failed",
                            input_path=str(deck), error="solver failed", unit_source="user")
        store.write(failure)
        store.select(node.id, failure.id)  # independent analysis window updates disk only
        window._poll_runs()
        assert window.boxes[node.id].state == "failed"
        assert result_box.state == "stale"
        assert result_box.file_label == "선택 파일 없음"
        assert "model.frd" not in result_box.title + result_box.toolTip()
        assert "입력 파일 없음" in result_box.toolTip()
        assert "output" not in window.project.nodes[node.id].files
    finally:
        window._dirty = False
        window.close()


@pytest.mark.parametrize("kind,program_id", [("results", "paraview"), ("expert", "expert")])
def test_parent_distinguishes_changed_run_selection_from_stale_input(app, tmp_path, kind, program_id):
    from apps.workbench_qt.project_window import ProjectWindow
    from caelab.native.run_store import NativeRun, RunStore
    from caelab.project import file_revision

    wb = Workbench()
    project = wb.new_native_project()
    analysis_node = wb.add_program_node(project, "analysis", "calculix")
    consumer = wb.add_program_node(project, kind, program_id)
    deck = tmp_path / "source.inp"
    deck.write_text("*HEADING\nsource\n")
    wb.set_node_file(project, analysis_node.id, deck)
    wb.connect_nodes(project, analysis_node.id, consumer.id)
    wb.save_native_project(project, tmp_path / "project.json")
    store = RunStore(project.run_store)
    window = ProjectWindow(workbench=wb, project_path=project.path)
    try:
        run = NativeRun("a" * 32, analysis_node.id, store.root / ("a" * 32),
                        state="completed", parse_state="readable", input_path=str(deck),
                        input_revision=file_revision(deck), unit_source="user")
        run.workdir.mkdir(parents=True)
        raw = run.workdir / "model.frd"
        raw.write_text("first selected output")
        run.snapshot["outputs"] = {"model.frd": file_revision(raw)}
        store.write(run)
        store.select(analysis_node.id, run.id)
        window._poll_runs()
        box = window.boxes[consumer.id]
        box.setSelected(True)
        window._selection_changed()
        assert box.status_label == "선택 자료 변경"
        text = (window.input_summary.text() + window.input_value.text()) + window.program_summary.text()
        assert window.input_summary.text() == "입력 파일"
        assert "준비됨" not in text and "연결 입력" not in text
        assert "기존 표시·대화" not in text
        assert "오래됨" not in (window.input_summary.text() + window.input_value.text())
        # Selection never certifies an external display/discussion as completed.
        assert window.project.nodes[consumer.id].state == "stale"
        assert not wb.jobs.launches

        reference = wb.input_file(window.project, consumer.id)
        reference.stale = True
        window._reflect_node(consumer.id)
        window._selection_changed()
        assert box.status_label == "이전 입력의 결과"
        assert "이전 입력의 결과" in window.input_summary.text()
        reference.stale = False
        raw.write_text("externally changed output")
        window._reflect_node(consumer.id)
        window._selection_changed()
        assert box.state == "changed" and box.status_label == "입력 파일 변경됨"
        assert window.input_summary.text() == "입력 파일 변경됨"
        raw.unlink()
        window._reflect_node(consumer.id)
        window._selection_changed()
        assert box.state == "missing" and box.status_label == "입력 파일 누락"
        assert window.input_summary.text() == "입력 파일 누락"
    finally:
        window._dirty = False
        window.close()


@pytest.mark.parametrize("state,process_label", [
    ("completed", "계산 종료 · 결과 읽기 실패"), ("failed", "계산 실패"), ("cancelled", "취소됨"),
])
def test_parent_keeps_input_process_and_readability_separate(app, tmp_path, monkeypatch, state, process_label):
    from apps.workbench_qt.project_window import ProjectWindow
    from caelab.native.run_store import NativeRun, RunStore
    from caelab.project import file_revision

    wb = Workbench()
    project = wb.new_native_project()
    node = wb.add_program_node(project, "analysis", "calculix")
    deck = tmp_path / "current.inp"
    deck.write_text("*HEADING\nnative input\n")
    wb.set_node_file(project, node.id, deck, units={"length": "mm"})
    wb.save_native_project(project, tmp_path / "project.json")
    store = RunStore(project.run_store)
    run = NativeRun("c" * 32, node.id, store.root / ("c" * 32), state=state,
                    parse_state="failed", input_path=str(deck), input_revision=file_revision(deck),
                    error="request_id=private PID 12345 SHA256=internal", units={"length": "mm"},
                    unit_source="user")
    store.write(run)
    store.select(node.id, run.id)
    receipt = (run.workdir / "job.json").read_bytes()
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected process"))
    window = ProjectWindow(workbench=wb, project_path=project.path)
    try:
        box = window.boxes[node.id]
        box.setSelected(True)
        window._poll_runs()
        window._selection_changed()
        assert window.input_summary.text() == "입력 파일"
        assert window.input_units_button.isEnabled()
        assert process_label in window.output_summary.text()
        assert not window.run_summary.text()
        other = window.add_box('geometry')
        other.setSelected(True)
        window._poll_runs()
        assert not box.isSelected()
        if state == 'completed':
            assert box.state == 'completed'
            assert box.status_label == '계산 종료 · 결과 읽기 실패'
        else:
            assert box.state == state
        text = (window.program_summary.text() + window.run_summary.text() + box.toolTip()
                + box.detail + window.log.toPlainText() + window.status.toolTip())
        assert not any(token in text for token in ("request_id", "PID", "SHA256", run.id))
        assert (run.workdir / "job.json").read_bytes() == receipt
        assert not wb.jobs.launches
    finally:
        window._dirty = False
        window.close()


@pytest.mark.parametrize('parse_state,label', [
    ('reading', '결과 읽는 중'), ('partial', '일부 결과'),
    ('missing', '계산 종료 · 결과 없음'),
    ('unsupported', '계산 종료 · 읽을 수 없는 결과'),
])
def test_unselected_analysis_card_distinguishes_completed_result_states(app, tmp_path, monkeypatch, parse_state, label):
    from apps.workbench_qt.project_window import ProjectWindow
    wb = Workbench()
    project = wb.new_native_project()
    node = wb.add_program_node(project, 'analysis', 'calculix')
    wb.save_native_project(project, tmp_path / 'project.json')
    run = make_run(tmp_path, 'saved', 'completed', parse_state, {})
    run.node_id = node.id
    monkeypatch.setattr(wb, 'selected_native_run', lambda *args: run)
    window = ProjectWindow(wb)
    try:
        window.project = project
        window._show_project()
        other = window.add_box('geometry')
        assert other.isSelected()
        window._poll_runs()
        box = window.boxes[node.id]
        assert box.state == 'completed' and box.status_label == label
        assert not box.isSelected() and run.state == 'completed'
    finally:
        window._dirty = False
        window.close()


@pytest.mark.parametrize("current_state", ["completed", "failed", "cancelled"])
def test_input_status_follows_polled_and_selected_run_without_reading_deck(
        app, tmp_path, monkeypatch, current_state):
    from caelab.native.run_store import NativeRun, RunStore
    from caelab.project import file_revision

    wb = Workbench()
    project = wb.new_native_project("입력 B와 저장 실행 A/B")
    node = wb.add_program_node(project, "analysis", "calculix")
    deck = tmp_path / "B.inp"
    deck.write_text("*HEADING\ncurrent B\n", encoding="utf-8")
    wb.set_node_file(project, node.id, deck, units={"length": "mm"})
    wb.save_native_project(project, tmp_path / "project.json")
    store = RunStore(project.run_store)
    old = NativeRun("a" * 32, node.id, store.root / ("a" * 32),
                    state="completed", parse_state="readable",
                    input_path=str(tmp_path / "A.inp"), units={"length": "mm"},
                    unit_source="user")
    current = NativeRun("b" * 32, node.id, store.root / ("b" * 32),
                        state=current_state, parse_state="readable" if current_state == "completed" else "failed",
                        input_path=str(deck), input_revision=file_revision(deck),
                        units={"length": "mm"}, unit_source="user",
                        error="" if current_state == "completed" else "current run stopped")
    store.write(old)
    store.write(current)
    store.select(node.id, old.id)
    window = NativeAnalysisWindow(project.path, node.id, wb)
    try:
        assert "입력 상태: 오래됨" in window.status.text()
        preview = window.source.toPlainText()
        original_open = Path.open
        def forbid_deck_read(path, *args, **kwargs):
            if path == deck:
                pytest.fail("Run polling/selection must not reread the input preview")
            return original_open(path, *args, **kwargs)
        monkeypatch.setattr(Path, "open", forbid_deck_read)

        # A completed/failed receipt can replace the previously viewed A on disk.
        store.select(node.id, current.id)
        window.refresh_runs()
        expected = "입력 준비" if current_state == "completed" else "실패"
        assert window.project.nodes[node.id].state == ("ready" if current_state == "completed" else "failed")
        assert f"입력 상태: {expected}" in window.status.text()
        if current_state != "completed":
            assert "current run stopped" in window.status.text()

        window.run_selector.setCurrentIndex(window.run_selector.findData(old.id))
        assert "입력 상태: 오래됨" in window.status.text()
        assert "현재 선택 입력" in window.status.text()
        window.run_selector.setCurrentIndex(window.run_selector.findData(current.id))
        assert f"입력 상태: {expected}" in window.status.text()
        assert window.source.toPlainText() == preview
        assert not window._owned_run_ids
    finally:
        window.close()


def test_deck_outline_filters_and_jumps_without_polling_rebuild(analysis, monkeypatch):
    from PySide6.QtCore import Qt
    window, state = analysis
    deck = Path(window.workbench.input_file(window.project, window.node_id).path)
    deck.write_text('** comment\n*HEADING\ninspection\n*MATERIAL, NAME=STEEL\n*ELASTIC\n210000, .3\n*STEP\n*STATIC\n*BOUNDARY\n1, 1, 3\n*END STEP\n', encoding='utf-8')
    window.refresh_input()
    outline = window.deck_outline
    titles = [outline.topLevelItem(i).text(0) for i in range(outline.topLevelItemCount())]
    assert titles == ['*HEADING', '*MATERIAL (STEEL)', '*ELASTIC', '*STEP']
    step = outline.topLevelItem(3)
    assert step.childCount() == 3 and step.child(2).text(0) == '*END STEP'
    window._jump_to_deck_line(step.child(1))
    assert window.source.textCursor().blockNumber() == 8
    window.section_jump.setCurrentIndex(window.section_jump.findData('material'))
    assert outline.topLevelItem(0).isHidden() and not outline.topLevelItem(1).isHidden()
    window.section_jump.setCurrentIndex(window.section_jump.findData('bc_load'))
    assert not step.isHidden() and step.child(0).isHidden() and not step.child(1).isHidden()
    preview = window.source.toPlainText()
    monkeypatch.setattr(window, '_rebuild_deck_outline', lambda: pytest.fail('polling rebuilt outline'))
    window.refresh_runs()
    assert window.source.toPlainText() == preview and step.data(0, Qt.UserRole) == 7


def test_result_tables_hide_run_store_and_clear_all_values_on_empty_or_error(analysis, app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QTabWidget
    window, state = analysis
    assert isinstance(window.output_tabs, QTabWidget)
    assert [window.output_tabs.tabText(i) for i in range(window.output_tabs.count())] == ['입력 덱', '로그', '결과']
    assert window.output_tabs.currentIndex() == 0
    assert window.result_text.isHidden()

    data = result(2.5)
    data['frames'][0]['fields'][0]['summary'] = {'components': [{'name': 'D1', 'minimum': -1.25, 'maximum': 2.5}]}
    data['dat'] = {'status': 'readable', 'frame': {'step': 2, 'increment': 3, 'value': 4},
                   'sets': {'SUPPORT': {'nodal_forces': {1: [1, 2, 3]}, 'total_force': [1., 2., 3.]}}, 'warnings': []}
    run = make_run(tmp_path, 'a' * 32, 'completed', 'readable', data)
    run.workdir = window.project.run_store / ('a' * 32)
    run.input_path = str(run.workdir / 'model.inp')
    run.units['force'] = 'N'
    state.runs, state.selected = [run], run
    window.refresh_runs()
    assert window.output_tabs.currentIndex() == 2
    assert window.field_table.rowCount() == 1 and window.dat_table.rowCount() == 1
    assert window.field_table.item(0, 0).text() == '변위 (U)'
    assert window.field_table.item(0, 1).text() == 'Ux (D1)'
    assert window.kpi_disp_value.text() == '2.5 mm'
    assert window.field_table.item(0, 2).text() == '-1.25'
    assert window.field_table.item(0, 4).text() == 'mm'
    assert window.dat_table.item(0, 1).text() == '합력 (Fx, Fy, Fz)'
    assert '집합별 원 절점값' not in [
        window.dat_table.item(r, c).text()
        for r in range(window.dat_table.rowCount())
        for c in range(window.dat_table.columnCount())
    ]
    assert window.kpi_dat_value.text() == '1개 집합 확인'
    assert '단계 2 / 증분 3 / 값 4' in window.dat_frame_label.text()
    assert '\n' not in window.dat_frame_label.text()

    # Multi-set force equilibrium check appends net sum row and sets equilibrium KPI
    data['dat']['sets']['LOAD'] = {'total_force': [-1., -2., -3.]}
    window.show_result()
    assert window.dat_table.rowCount() == 3
    assert window.dat_table.item(2, 0).text() == '전체 합계 (∑F)'
    assert window.dat_table.item(2, 1).text() == '평형 검산'
    assert window.kpi_dat_value.text() == '평형 확인 (∑F ≈ 0)'

    text = window.result_text.toPlainText() + window.run_source.text() + window.run_source.toolTip() + window.log.toolTip()
    assert all(token not in text for token in (str(run.workdir), '.runs', run.id, '반력'))
    assert window.frame_selector.itemText(0).endswith('[최종]')
    window.output_tabs.setCurrentIndex(2)
    assert window.output_tabs.currentWidget().isAncestorOf(window.field_table)
    assert window.output_tabs.currentWidget().isAncestorOf(window.native_view)
    window.show()
    app.processEvents()
    assert window.result_text.isHidden()
    window.btn_toggle_raw_summary.click()
    app.processEvents()
    assert not window.result_text.isHidden()
    assert window.btn_toggle_raw_summary.text() == '텍스트 요약 숨기기'
    window.btn_toggle_raw_summary.click()
    app.processEvents()
    assert window.result_text.isHidden()
    assert window.btn_toggle_raw_summary.text() == '텍스트 요약 보기'
    for width, height in ((1050, 760), (800, 650)):
        window.resize(width, height)
        app.processEvents()
        assert window.dat_table.rowViewportPosition(0) + window.dat_table.rowHeight(0) <= window.dat_table.viewport().height()
    for failure in (False, True):
        if failure:
            state.selected = run
            window.refresh_runs()
            monkeypatch.setattr(window.workbench, 'native_runs', lambda *args: (_ for _ in ()).throw(OSError('private path')))
        else:
            state.selected = None
        window.refresh_runs()
        assert window.field_table.rowCount() == window.dat_table.rowCount() == 0
        assert window.dat_container.isHidden() and window.energy_container.isHidden()
        assert window.warnings_label.isHidden() and window.result_text.toPlainText() == ''
        assert window.kpi_disp_value.text() == '미확인' and window.kpi_nodes_value.text() == '미확인'
        assert window.kpi_dat_value.text() == '미확인' and window.result_unit_badge.text() == '자료 없음'


def test_native_theme_toggle_and_log_summary_preserve_original_log(analysis, tmp_path):
    from apps.workbench_qt.theme import current_theme_mode
    window, state = analysis
    run = make_run(tmp_path, 'log', 'failed', 'failed', {})
    raw = '*ERROR problem\n*WARNING cutback\nSTEP 1 INCREMENT 2\n'
    Path(run.log_path).write_text(raw, encoding='utf-8')
    state.runs, state.selected = [run], run
    window.refresh_runs()
    before = window.styleSheet()
    window.theme_action.trigger()
    assert current_theme_mode() == 'light' and window.styleSheet() != before
    assert window.theme_action.text() == '다크 모드'
    assert window.log.toPlainText() == raw and '오류 1 / 경고 1' in window.log_summary_badge.text()


def test_native_diagnostic_payload_stays_out_of_status_and_error_dialogs(analysis, tmp_path, monkeypatch):
    window, state = analysis
    payload = '[Errno 2] C:/private/project.runs/' + 'a' * 32 + '/model.inp PID 123 SHA256=' + 'b' * 64
    run = make_run(tmp_path, 'bad', 'failed', 'failed', {})
    run.error, run.stale, run.stale_reason = payload, True, payload
    state.runs, state.selected = [run], run
    window.refresh_runs()
    assert '확인하세요' in window.run_status.text()
    seen = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda parent, title, text: seen.append(text))
    monkeypatch.setattr(window.workbench, 'submit_native', lambda *args, **kwargs: (_ for _ in ()).throw(OSError(payload)))
    window.start_run()
    assert len(seen) == 1 and '입력 파일' in seen[0]
    for text in [window.run_status.text(), *seen]:
        assert not any(token in text for token in ('[Errno', '.runs', 'a' * 32, 'b' * 64, 'PID', 'SHA256'))

    win_err = "[WinError 5] 액세스가 거부되었습니다: 'C:\\\\private\\\\secret.inp'"
    env_err = "CalculiX 실행 파일을 찾지 못했습니다 (CAELAB_CCX=C:\\\\secret\\\\ccx.exe)."
    for bad_msg in (win_err, env_err):
        run.error = bad_msg
        window.refresh_runs()
        assert "[WinError" not in window.run_status.text()
        assert "CAELAB_CCX" not in window.run_status.text()
        assert "secret" not in window.run_status.text()
    run.error = env_err
    window.refresh_runs()
    assert "CalculiX 실행 파일 또는 연결 설정을 확인하세요." in window.run_status.text()


def test_engineering_field_labels_preserve_rows_values_and_unknown_names(analysis, tmp_path):
    import copy

    window, state = analysis
    parsed = result(2.5)
    parsed['frames'][0]['summary']['mesh_node_count'] = 4
    names_by_field = {
        'DISP': ['D1', 'D2', 'D3', 'D4'],
        'STRESS': ['SXX', 'SYY', 'SZZ', 'SXY', 'SYZ', 'SZX', 'OTHER'],
        'CUSTOM': ['D1', 'SXX'],
    }
    labels_by_field = [
        ('변위 (U)', 'mm', ['Ux (D1)', 'Uy (D2)', 'Uz (D3)', 'D4']),
        ('응력 (S)', 'MPa', ['Sxx', 'Syy', 'Szz', 'Sxy', 'Syz', 'Szx', 'OTHER']),
        ('CUSTOM', '—', ['D1', 'SXX']),
    ]
    parsed['frames'][0]['fields'] = [
        {'name': name, 'components': [{'name': component} for component in names],
         'coverage': {'record_count': 4, 'mesh_node_count': 4},
         'summary': {'components': [{'name': component, 'minimum': 0, 'maximum': 2.5} for component in names]}}
        for name, names in names_by_field.items()
    ]
    parsed['dat'] = {'status': 'readable', 'frame': {'step': 0, 'increment': None, 'value': 0}, 'sets': {}}
    original = copy.deepcopy(parsed)
    run = make_run(tmp_path, 'engineering-labels', 'completed', 'readable', parsed)
    run.units['force'] = 'N'
    state.runs, state.selected = [run], run
    window.refresh_runs()
    expected = [(field, unit, label) for field, unit, labels in labels_by_field for label in labels]
    assert window.field_table.rowCount() == len(expected)
    for row, (field, unit, label) in enumerate(expected):
        assert [window.field_table.item(row, column).text() for column in range(5)] == [field, label, '0', '2.5', unit]
        assert f'  {label}: 0 ~ 2.5' in window.result_text.toPlainText()
    assert window.kpi_stress_title.text() == '최대 응력 성분 절대값'
    assert window.kpi_stress_value.text() == '2.5 MPa'
    assert window.kpi_nodes_value.text() == '4 절점'
    assert 'DAT 최종 프레임 · 단계 0 / 값 0' in window.result_text.toPlainText()
    assert 'None' not in window.result_text.toPlainText()
    assert parsed == original

    # Missing component summaries keep one joined-components row per field.
    for field in parsed['frames'][0]['fields']:
        field.pop('summary')
    parsed['dat']['frame'] = {'step': None, 'increment': None, 'value': None}
    window.show_result()
    assert window.field_table.rowCount() == len(labels_by_field)
    for row, (field, unit, labels) in enumerate(labels_by_field):
        assert window.field_table.item(row, 0).text() == field
        assert window.field_table.item(row, 1).text() == ', '.join(labels)
        assert window.field_table.item(row, 4).text() == unit
        assert f"{field} ({', '.join(labels)})" in window.result_text.toPlainText()
    assert window.kpi_nodes_value.text() == '4 절점'
    assert 'None' not in window.result_text.toPlainText()
    assert 'DAT 최종 프레임' not in window.result_text.toPlainText()
    assert window.kpi_disp_value.text() == '2.5 mm'


def test_cell_field_coverage_counts_elements_not_nodes(analysis, tmp_path):
    window, state = analysis
    parsed = result(1.0)
    parsed['frames'][0]['fields'] = [
        {'name': 'DISP', 'association': 'point', 'components': [{'name': 'D1'}],
         'coverage': {'record_count': 8, 'mesh_node_count': 8},
         'summary': {'components': [{'name': 'D1', 'minimum': 0, 'maximum': 1.0}]}},
        {'name': 'PART_ID', 'association': 'cell', 'components': [{'name': 'PART_ID'}],
         'coverage': {'record_count': 3456, 'mesh_element_count': 3456},
         'summary': {'components': [{'name': 'PART_ID', 'minimum': 1, 'maximum': 5}]}},
    ]
    run = make_run(tmp_path, 'cell-coverage', 'completed', 'readable', parsed)
    state.runs, state.selected = [run], run
    window.refresh_runs()
    text = window.result_text.toPlainText()
    assert '판독 요소 3456 / 메시 요소 3456' in text
    assert '판독 절점 8 / 메시 절점 8' in text
    assert '판독 절점 3456' not in text


def test_smart_auto_tab_switching_and_radioss_energy_table(analysis, app, tmp_path):
    window, state = analysis
    ref = window.workbench.input_file(window.project, window.node_id)
    ref.units = {'mass': 'Mg', 'length': 'mm', 'time': 's'}
    ref.unit_source = 'explicit deck'
    window.refresh_input()
    assert '질량: Mg' in window.input_heading.text()
    assert '(입력 덱 명시)' in window.input_heading.text()
    assert '단위 출처: 입력 덱 명시' in window.details.toPlainText()
    assert window.unit_badge.text() == '단위: Mg · mm · s (MPa)'

    assert window.output_tabs.currentIndex() == 0
    window.output_tabs.setCurrentIndex(1)
    window.refresh_runs()
    assert window.output_tabs.currentIndex() == 1

    active = make_run(tmp_path, 'active-rad', 'running', 'pending', {})
    state.runs, state.selected = [active], active
    window.refresh_runs()
    assert window.output_tabs.currentIndex() == 1
    window.output_tabs.setCurrentIndex(0)
    window.refresh_runs()
    assert window.output_tabs.currentIndex() == 0

    active.state = 'completed'
    active.parse_state = 'readable'
    active.units = {'mass': 'Mg', 'length': 'mm', 'time': 's'}
    active.result = {
        'status': 'readable',
        'summary': {
            'solver_id': 'radioss',
            'frame_index': 5,
            'total_cycles': 1250,
            'printed_cycle': 1250,
            'printed_time': 0.0025001,
            'internal_energy': 142.5,
            'kinetic_energy': 85.2,
            'external_work': 0.0,
            'hourglass_ratio': 0.018,
            'energy_error': -1.4,
            'mass_error': 0.0,
        },
        'frames': [
            {
                'index': 5,
                'time': 0.0025001,
                'is_final': True,
                'summary': {'max_displacement': 12.4, 'mesh_node_count': 4059},
                'fields': [],
            }
        ],
        'warnings': ['일부 보조 배열 제외'],
    }
    window.show()
    window.resize(1360, 860)
    window.refresh_runs()
    app.processEvents()
    assert window.output_tabs.currentIndex() == 2
    assert window.result_unit_badge.text() == '단위: Mg · mm · s (MPa)'
    assert window.frame_selector.currentText() == '프레임 6 · 시간 0.0025001 s [최종]'
    assert window.frame_selector.toolTip() == window.frame_selector.currentText()
    needed_w = window.frame_selector.fontMetrics().horizontalAdvance(window.frame_selector.currentText()) + 36
    assert window.frame_selector.width() >= needed_w
    assert not window.energy_container.isHidden()
    assert window.energy_table.rowCount() >= 6
    assert window.kpi_nodes_value.text() == '4,059 절점'
    assert window.kpi_dat_value.text() == '오차 -1.4% · HG 1.8%'
    assert not window.warnings_label.isHidden()
    assert '일부 보조 배열 제외' in window.warnings_label.text()

    window.output_tabs.setCurrentIndex(0)
    window.refresh_runs()
    assert window.output_tabs.currentIndex() == 0

    failed = make_run(tmp_path, 'failed-empty', 'failed', 'failed', {})
    state.runs, state.selected = [active, failed], failed
    window.refresh_runs()
    assert window.output_tabs.currentIndex() == 1


def test_multipart_stress_dat_800x650_minimum_size_hint_and_1440x900_split_and_edge_guards(analysis, app, tmp_path):
    window, state = analysis
    assert not window.field_table.verticalHeader().isVisible()
    assert not window.dat_table.verticalHeader().isVisible()
    assert not window.energy_table.verticalHeader().isVisible()

    # None-safe total_cycles and non-finite force guard
    none_cyc = make_run(
        tmp_path,
        'none-cycles',
        'completed',
        'partial',
        {
            'summary': {'total_cycles': None, 'cycle': None},
            'frames': [],
            'dat': {
                'status': 'readable',
                'sets': {
                    'S1': {'total_force': [float('nan'), 0.0, 0.0]},
                    'S2': {'total_force': [0.0, 0.0, 0.0]},
                },
            },
        },
    )
    state.runs, state.selected = [none_cyc], none_cyc
    window.refresh_runs()
    assert window.kpi_nodes_value.text() == '미확인'
    assert window.kpi_dat_value.text() == '2개 집합 합력'

    # Realistic multi-part assembly STRESS + multi-set DAT equilibrium fit
    assembly_res = {
        'summary': {'frame_index': 1},
        'warnings': [],
        'frames': [
            {
                'index': 0,
                'step': 1,
                'increment': 4,
                'value': 1.0,
                'summary': {'max_displacement': 0.084, 'mesh_node_count': 4880},
                'fields': [],
            },
            {
                'index': 1,
                'step': 2,
                'increment': 8,
                'value': 1.0,
                'summary': {'max_displacement': 0.421, 'mesh_node_count': 4880},
                'fields': [
                    {
                        'name': 'DISP',
                        'components': [{'name': 'D1'}, {'name': 'D2'}, {'name': 'D3'}],
                        'summary': {'components': [{'name': 'D1', 'minimum': -0.1, 'maximum': 0.421}]},
                    },
                    {
                        'name': 'STRESS',
                        'components': [{'name': 'SXX'}, {'name': 'SYY'}, {'name': 'SZZ'}],
                        'summary': {'components': [{'name': 'SXX', 'minimum': -92.1, 'maximum': 185.2}]},
                    },
                ],
            },
        ],
        'dat': {
            'status': 'readable',
            'frame': {'step': 2, 'increment': 8, 'value': 1.0},
            'sets': {
                'BASE_MOUNT': {'nodal_forces': {1: [1, 2, 3]}, 'total_force': [-1200.0, 2800.0, -900.0]},
                'PIN_LOAD': {'nodal_forces': {2: [1, 2, 3]}, 'total_force': [1200.0, -2800.0, 900.0]},
            },
            'warnings': [],
        },
    }
    assembly_run = make_run(tmp_path, 'assembly-fit', 'completed', 'readable', assembly_res)
    assembly_run.units = {'length': 'mm', 'force': 'N'}
    state.runs, state.selected = [assembly_run], assembly_run
    window.show()
    window.refresh_runs()
    app.processEvents()

    assert window.kpi_stress_title.text() == '최대 응력 성분 절대값'
    assert window.kpi_stress_value.text() == '185.2 MPa'
    assert window.kpi_nodes_value.text() == '4,880 절점'
    assert window.kpi_dat_value.text() == '평형 확인 (∑F ≈ 0)'
    msh = window.minimumSizeHint()
    assert msh.width() <= 800 and msh.height() <= 650, (msh.width(), msh.height())

    window.resize(800, 650)
    app.processEvents()
    assert (window.width(), window.height()) == (800, 650)
    assert window.dat_table.rowViewportPosition(0) + window.dat_table.rowHeight(0) <= window.dat_table.viewport().height()

    for width, height in ((1360, 860), (1440, 900)):
        window.resize(width, height)
        app.processEvents()
        assert window.native_view.width() >= 760, window.native_view.width()
