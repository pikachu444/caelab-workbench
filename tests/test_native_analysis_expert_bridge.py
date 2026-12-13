"""Selected native run/frame drafts in the independent expert window (no LLM)."""
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDockWidget

from apps.workbench_qt.expert_window import ExpertWindow
from apps.workbench_qt.native_analysis import NativeAnalysisWindow
from caelab.native.run_store import NativeRun
from caelab.workbench import Workbench


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _dispose_analysis(window, wb):
    from shiboken6 import isValid

    # The independent experts receive WA_DeleteOnClose. Deliver only our own
    # deferred events, never destroy windows awaiting disposal in other tests.
    experts = tuple(window._expert_windows.values())
    try:
        assert window.close()
        assert not window.timer.isActive()
        for expert in experts:
            if isValid(expert):
                assert not expert.timer.isActive()
                QCoreApplication.sendPostedEvents(expert, QEvent.DeferredDelete)
            assert not isValid(expert)
        assert not window._expert_windows
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.DeferredDelete)
        assert not isValid(window)
    finally:
        wb.jobs.close()


@pytest.fixture
def analysis(app, tmp_path, monkeypatch):
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))
    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    wb = Workbench()
    project = wb.new_native_project("전문가 연결 검사")
    node = wb.add_program_node(project, "analysis", "calculix")
    deck = tmp_path / "입력.inp"
    deck.write_text("*HEADING\nBridge\n", encoding="utf-8")
    wb.set_node_file(project, node.id, deck, units={"length": "mm", "force": "N"})
    wb.save_native_project(project, tmp_path / "프로젝트.json")
    state = SimpleNamespace(runs=[], selected=None, closed=[])
    monkeypatch.setattr(wb, "native_runs", lambda *args: state.runs)
    monkeypatch.setattr(wb, "selected_native_run", lambda *args: state.selected)
    def select(_project, _node, run_id):
        state.selected = next(run for run in state.runs if run.id == run_id)
    monkeypatch.setattr(wb, "select_native_run", select)
    def forbidden(*args, **kwargs):
        pytest.fail("Opening a draft must not submit a calculation, attach evidence or call a model")
    for method in ("submit_native", "capture_expert_run", "ask_expert_discussion"):
        monkeypatch.setattr(wb, method, forbidden)
    monkeypatch.setattr(wb, "close", lambda: state.closed.append(True) or True)
    window = NativeAnalysisWindow(project.path, node.id, wb)
    window.timer.stop()
    yield window, state
    _dispose_analysis(window, wb)


def display_run(window, state, tmp_path, name="run-a", units=None, run_state="completed", **kwargs):
    workdir = tmp_path / name
    workdir.mkdir(exist_ok=True)
    log = workdir / "solver.log"
    log.write_text("begin\nWARNING: contact cutback\nERROR: not convergent\nend\n", encoding="utf-8")
    run = NativeRun(
        id=name, node_id=window.node_id, workdir=workdir, log_path=str(log),
        state=run_state, parse_state=kwargs.pop("parse_state", "readable"),
        returncode=kwargs.pop("returncode", 0),
        created_at="2026-11-09T01:00:00+00:00", finished_at="2026-11-09T01:00:02.500000+00:00",
        input_path=str(tmp_path / f"{name}.inp"),
        units={"length": "mm", "force": "N"} if units is None else units,
        result={"summary": {"frame_index": 1}, "frames": [
            {"index": i, "step": 1, "increment": i + 1, "value": i + 1,
             "summary": {"max_displacement": value}, "fields": []}
            for i, value in enumerate((0.125, 9.75))]}, **kwargs)
    state.runs.append(run)
    state.selected = run
    window.refresh_runs()
    return run


@pytest.mark.parametrize("entry", ["menu", "toolbar", "button", "shortcut"])
def test_all_entries_open_independent_window_with_selected_run(analysis, tmp_path, app, entry):
    window, state = analysis
    run = display_run(window, state, tmp_path)
    assert window._expert_window is None
    assert window.expert_action.shortcut().toString() == "Ctrl+E"
    window.show()
    if entry == "menu":
        window.expert_action.trigger()
    elif entry == "toolbar":
        window.expert_toolbar_action.trigger()
    elif entry == "button":
        window.btn_expert_debate.click()
    else:
        window.activateWindow()
        app.processEvents()
        QTest.keyClick(window, Qt.Key_E, Qt.ControlModifier)
    expert = window._expert_window
    assert isinstance(expert, ExpertWindow)
    assert expert.isVisible() and expert.isWindow() and expert.parent() is None
    assert not window.findChildren(QDockWidget)
    assert expert.workbench is window.workbench
    assert (expert.project_path, expert.node_id, expert.run_id) == (window.project.path, window.node_id, run.id)
    question = expert.question.toPlainText()
    for expected in ("전문가 연결 검사", "calculix", "run-a.inp", "프로세스 정상 종료", "판독 완료",
                     "2.50초", "mm · N (MPa)", "9.75 mm", "증분 2", "WARNING: contact cutback", "ERROR: not convergent"):
        assert expected in question
    assert "0.125 mm" not in question
    assert expert.document == {} and expert._operation is None
    assert state.closed == []


@pytest.mark.parametrize("edit", ["untouched", "edited", "appended", "duplicated", "partial_lines"])
def test_switch_to_theory_removes_automatic_case_draft(analysis, tmp_path, edit):
    window, state = analysis
    display_run(window, state, tmp_path)
    window.request_expert_debate()
    expert = window._expert_window
    framing = expert.question.toPlainText()
    assert "ERROR: not convergent" in framing
    if edit == "edited":
        expert.question.setPlainText(framing.replace("not convergent", "failed to converge"))
    elif edit == "appended":
        expert.question.setPlainText(framing + "\nWhat is a weak form?")
    elif edit == "duplicated":
        expert.question.setPlainText(framing + "\n" + framing)
    elif edit == "partial_lines":
        expert.question.setPlainText("What is a weak form?\n" + framing.splitlines()[-1])
    expert.scope_combo.setCurrentIndex(expert.scope_combo.findData("theory"))
    expected = ""
    assert expert.question.toPlainText() == expected
    window.request_expert_debate()
    assert window._expert_window is expert
    assert expert.question.toPlainText() == expected


def test_reuse_preserves_draft_and_separates_run_and_frame_contexts(analysis, tmp_path):
    window, state = analysis
    first = display_run(window, state, tmp_path)
    window.request_expert_debate()
    old = window._expert_window
    old.question.setPlainText("사용자가 작성한 질문")
    window.request_expert_debate()
    assert window._expert_window is old
    assert old.question.toPlainText() == "사용자가 작성한 질문"
    window.frame_selector.setCurrentIndex(0)
    window.request_expert_debate()
    frame_window = window._expert_window
    assert frame_window is not old
    assert "0.125 mm" in frame_window.question.toPlainText()
    assert "9.75 mm" not in frame_window.question.toPlainText()
    second = display_run(window, state, tmp_path, name="run-b")
    window.request_expert_debate()
    assert window._expert_window is not old
    assert window._expert_window.run_id == second.id
    assert old.run_id == first.id
    assert old.question.toPlainText() == "사용자가 작성한 질문"
    window.run_selector.setCurrentIndex(window.run_selector.findData(first.id))
    window.frame_selector.setCurrentIndex(window.frame_selector.findData(1))
    window.request_expert_debate()
    assert window._expert_window is old
    old.question.clear()
    window.request_expert_debate()
    assert "9.75 mm" in old.question.toPlainText()


@pytest.mark.parametrize("units, expected", [({"length": "m", "force": "N"}, "9.75 m"), ({}, "9.75 (단위 미확인)")])
def test_run_units_are_not_replaced_by_input_units(analysis, tmp_path, units, expected):
    window, state = analysis
    display_run(window, state, tmp_path, units=units)
    window.request_expert_debate()
    question = window._expert_window.question.toPlainText()
    assert expected in question
    assert "9.75 mm" not in question


@pytest.mark.parametrize("status, code", [("failed", 7), ("cancelled", None), ("running", None)])
def test_failed_or_unfinished_run_has_no_invented_success(analysis, tmp_path, status, code):
    window, state = analysis
    run = display_run(window, state, tmp_path, run_state=status, returncode=code, parse_state="missing")
    run.result = {}
    run.finished_at = None
    run.error = "수렴하지 않았습니다"
    run.stale, run.stale_reason = True, "입력 변경"
    window.refresh_runs()
    window.request_expert_debate()
    question = window._expert_window.question.toPlainText()
    assert "프로세스 정상 종료" not in question
    assert "9.75" not in question and "경과 시간" not in question
    assert "오래된 입력의 결과" in question and "수렴하지 않았습니다" in question
    if code is not None:
        assert "프로세스 종료 코드: 7" in question
    else:
        assert "프로세스 종료 코드" not in question


def test_no_run_and_closed_window_reopens_with_active_timer(analysis, app):
    window, state = analysis
    window.request_expert_debate()
    expert = window._expert_window
    assert expert.run_id is None
    assert "아직 선택한 실행이 없습니다" in expert.question.toPlainText()
    assert "mm" not in expert.question.toPlainText()
    assert expert.close()
    assert state.closed == []
    QCoreApplication.sendPostedEvents(expert, QEvent.DeferredDelete)
    assert window._expert_window is None and window._expert_windows == {}
    window.request_expert_debate()
    assert window._expert_window is not expert
    assert window._expert_window.timer.isActive()


def test_log_diagnostics_are_limited_and_plain_log_falls_back(analysis, tmp_path):
    window, state = analysis
    display_run(window, state, tmp_path)
    window.log.setPlainText("\n".join(f"WARNING: item {i}" for i in range(9)))
    window.request_expert_debate()
    question = window._expert_window.question.toPlainText()
    assert question.count("WARNING: item") == 5
    assert "WARNING: item 3" not in question
    assert "WARNING: item 8" in question
    window._expert_window.question.clear()
    window.log.setPlainText("begin\nfinished normally")
    window.request_expert_debate()
    assert "[최근 로그]\n  * begin\n  * finished normally" in window._expert_window.question.toPlainText()


def test_parent_close_respects_expert_veto_then_closes_shared_workbench(analysis, monkeypatch):
    window, state = analysis
    window.request_expert_debate()
    expert = window._expert_window
    with monkeypatch.context() as veto:
        veto.setattr(expert, "close", lambda: False)
        assert not window.close()
        assert state.closed == []
    assert window.close()
    assert not expert.isVisible()
    assert state.closed == [True]


def test_standalone_expert_still_closes_its_owned_workbench(app, tmp_path, monkeypatch):
    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    expert = ExpertWindow()
    closed = []
    monkeypatch.setattr(expert.workbench, "close", lambda: closed.append(True))
    assert expert.close()
    assert closed == [True]
    expert.workbench.jobs.close()


def test_request_expert_debate_passes_zero_and_nonzero_frame_index_without_capture_or_model(
        analysis, tmp_path):
    window, state = analysis
    run_id = "a" * 32
    display_run(window, state, tmp_path, name=run_id)

    window.frame_selector.setCurrentIndex(window.frame_selector.findData(0))
    assert window.frame_selector.currentText().startswith("프레임 1 · 단계 ")
    window.request_expert_debate()
    expert_zero = window._expert_window
    assert expert_zero.requested_frame_index == 0
    assert expert_zero.frame_context_state == "requested"
    assert "초안 기준: 전달받은 계산 · 프레임 1" in expert_zero.basis.text()
    assert "이번 질문의 첨부: 선택하지 않음" in expert_zero.basis.text()
    assert run_id not in expert_zero.basis.text()
    assert "0.125 mm" in expert_zero.question.toPlainText()

    window.frame_selector.setCurrentIndex(window.frame_selector.findData(1))
    assert window.frame_selector.currentText().startswith("프레임 2 · 단계 ")
    assert window.frame_selector.currentText().endswith("[최종]")
    window.request_expert_debate()
    expert_one = window._expert_window
    assert expert_one is not expert_zero
    assert expert_one.requested_frame_index == 1
    assert expert_one.frame_context_state == "requested"
    assert "초안 기준: 전달받은 계산 · 프레임 2" in expert_one.basis.text()
    assert "이번 질문의 첨부: 선택하지 않음" in expert_one.basis.text()
    assert run_id not in expert_one.basis.text()
    assert "9.75 mm" in expert_one.question.toPlainText()


def test_request_expert_debate_no_frames_leaves_requested_frame_none(analysis, tmp_path):
    window, state = analysis
    run = display_run(window, state, tmp_path, name="no-frames")
    run.result = {"summary": {}, "frames": []}
    window.refresh_runs()
    window.request_expert_debate()
    expert = window._expert_window
    assert expert.requested_frame_index is None
    assert expert.frame_context_state == "none"
    assert expert.basis.text() == "이번 질문의 첨부: 선택하지 않음"


def test_bridge_handoff_zero_frame_capture_run_selects_frame_zero_and_matches(
        app, tmp_path, monkeypatch):
    import time
    from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QFileDialog
    from caelab.native.run_store import RunStore
    from test_native_evidence import make_run

    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))
    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    wb = Workbench()
    run = make_run(tmp_path)
    project = wb.new_native_project("프레임 전달 검증")
    node = wb.add_program_node(project, "analysis", "calculix")
    wb.set_node_file(project, node.id, run.input_path, units=run.units, unit_source=run.unit_source)
    wb.save_native_project(project, tmp_path / "project.json")
    run.node_id = node.id
    store = RunStore(project.run_store)
    store.write(run)
    store.select(node.id, run.id)

    monkeypatch.setattr(wb, "ask_expert_discussion",
                        lambda *a, **kw: pytest.fail("Bridge handoff must not call a model"))
    monkeypatch.setattr(wb, "submit_native",
                        lambda *a, **kw: pytest.fail("Bridge handoff must not submit solver"))
    original_capture = wb.capture_expert_run
    monkeypatch.setattr(wb, "capture_expert_run",
                        lambda *a, **kw: pytest.fail("Opening ExpertWindow must not capture run"))

    window = NativeAnalysisWindow(project.path, node.id, wb)
    window.timer.stop()
    try:
        window.frame_selector.setCurrentIndex(window.frame_selector.findData(0))
        window.request_expert_debate()
        expert = window._expert_window
        assert expert.requested_frame_index == 0
        assert expert.frame_context_state == "requested"
        draft_text = expert.question.toPlainText()
        assert "1 mm" in draft_text and "5 mm" not in draft_text

        # Now user explicitly clicks capture_run and accepts the pre-selected frame 0.
        monkeypatch.setattr(wb, "capture_expert_run", original_capture)
        discussion_file = tmp_path / "bridge_discussion.json"
        monkeypatch.setattr(QFileDialog, "getSaveFileName",
                            lambda *a, **kw: (str(discussion_file), ""))
        observed = {}

        def inspect_and_accept(dialog):
            runs_box = dialog.findChild(QComboBox, "capture_run_choice")
            frames_box = dialog.findChild(QComboBox, "capture_frame_choice")
            ok_btn = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok)
            observed["run_id"] = runs_box.currentData().id
            observed["frame_data"] = frames_box.currentData()
            observed["state"] = expert.frame_context_state
            observed["ok_enabled"] = ok_btn.isEnabled()
            return QDialog.Accepted

        monkeypatch.setattr(QDialog, "exec", inspect_and_accept)
        expert.capture_run()
        deadline = time.monotonic() + 5.0
        while expert._operation and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        expert.wait_for_asset_verification(timeout=3.0)

        assert observed == {
            "run_id": run.id,
            "frame_data": 0,
            "state": "matched",
            "ok_enabled": True,
        }
        attached_id = expert.document["selected_evidence_id"]
        attached = expert.document["evidences"][attached_id]
        assert attached["run_id"] == run.id
        assert attached["frame_index"] == 0
        assert "초안 기준: 전달받은 계산 · 프레임 1" in expert.basis.text()
        assert "선택한 첨부와 다름" not in expert.basis.text()
        assert "선택한 첨부와 다른" not in expert.basis.text()
        assert "선택한 첨부는" not in expert.basis.text()
        assert "프레임 1" in expert.basis.text()
        assert "단위: mm / N (출처 미확인)" in expert.basis.text()
        assert run.id not in expert.basis.text()
        assert expert.question.toPlainText() == draft_text
    finally:
        _dispose_analysis(window, wb)
