"""Exercise the explicit review action, original text and unsent draft in Qt."""
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QPlainTextEdit, QPushButton

from apps.workbench_qt.expert_window import ExpertWindow
from test_assist_d20_tools import _dispose_expert_window
from timeout_helpers import scaled_timeout
from test_discussion_reviews import discussion, local, wire, _reply  # noqa: F401
from test_expert_window import app, finish, isolated_view_preferences  # noqa: F401


def _trace(win, *, submit=False):
    result = {}

    deadline = time.monotonic() + scaled_timeout(5)

    def click():
        dialog = next(d for d in win.findChildren(QDialog, "expert_trace_dialog") if d.isVisible())
        if dialog.property("trace_loading"):
            if time.monotonic() < deadline:
                QTimer.singleShot(10, click)
            else:
                dialog.reject()
            return
        result["body"] = dialog.findChild(QPlainTextEdit, "trace_detail_view").toPlainText()
        button = dialog.findChild(QPushButton, "request_answer_review")
        result["enabled"] = button.isVisible() and button.isEnabled()
        if submit and result["enabled"]:
            button.click()
        else:
            dialog.reject()

    QTimer.singleShot(0, click)
    win.show_trace_drawer()
    return result


def test_review_from_selected_question_reopens_with_original_and_draft(app, discussion, monkeypatch):
    path, original, source = discussion
    sent = wire(monkeypatch, lambda p: _reply(p, dispute=True))
    win = ExpertWindow(path)
    win.show()
    try:
        finish(win, app)
        win.question.setPlainText("다른 질문을 작성 중입니다.")
        assert _trace(win, submit=True)["enabled"]
        finish(win, app)
        assert len(sent) == 1
        assert win.document["turns"][0]["reply"] == source["reply"]
        assert win.question.toPlainText() == "다른 질문을 작성 중입니다."
        assert "수정 필요" in win.transcript.toPlainText()
    finally:
        _dispose_expert_window(app, win)
    saved = path.read_bytes()
    reopen = ExpertWindow(path)
    reopen.show()
    try:
        finish(reopen, app)
        trace = _trace(reopen)
        for text in (source["question"], source["reply"], "설명과 인용문이 다릅니다.",
                     "접촉 조건을 확인하세요.", "같은 모델에 별도 요청"):
            assert text in trace["body"]
        assert reopen.question.toPlainText() == "다른 질문을 작성 중입니다."
    finally:
        _dispose_expert_window(app, reopen)
    assert len(sent) == 1 and path.read_bytes() == saved


def test_answer_an_objection_recheck_selected_issue_and_reopen_decision(app, discussion, monkeypatch, local):
    from PySide6.QtWidgets import QInputDialog
    from caelab.assist import experts, review_events
    from test_assist_d20_tools import _ScriptedToolProvider
    from test_assist_literature_delivery import _answer

    path, original, source = discussion
    sent = wire(monkeypatch, lambda p: _reply(p, dispute=True))
    win = ExpertWindow(path)
    win.show()
    try:
        finish(win, app)
        assert _trace(win, submit=True)["enabled"]
        finish(win, app)
        assert len(sent) == 1
        first = win.document["review_requests"][0]
        item = first["disagreements"][0]
        cid = source["citations"]["verified"][0]
        author = _ScriptedToolProvider([_answer(cid)], model=local.model)
        monkeypatch.setattr(experts, "get_provider", lambda _: author)
        monkeypatch.setattr(QInputDialog, "getItem", lambda *a: (a[3][1 if a[1] == "처리 결과" else 0], True))
        monkeypatch.setattr(QInputDialog, "getMultiLineText",
                            lambda *a: ("판단 사유" if a[1] == "이견 처리" else "penalty contact", True))

        def click(action):
            outcomes = []

            deadline = time.monotonic() + scaled_timeout(5)

            def act():
                dialog = next(d for d in win.findChildren(QDialog, "expert_trace_dialog") if d.isVisible())
                if dialog.property("trace_loading"):
                    if time.monotonic() < deadline:
                        QTimer.singleShot(10, act)
                    else:
                        dialog.reject()
                    return
                button = dialog.findChild(QPushButton, action)
                outcomes.append(button.isVisible() and button.isEnabled())
                if outcomes[-1]:
                    button.click()
                if dialog.isVisible():
                    dialog.reject()

            QTimer.singleShot(0, act)
            win.show_trace_drawer()
            assert outcomes == [True]
            finish(win, app)

        click("respond_to_review")
        assert win.document["turns"][-1]["responds_to_review_ids"] == [first["review_id"]]
        assert win.question.toPlainText() == original["draft_question"]
        monkeypatch.setattr(experts, "get_provider", lambda _: local)
        checked = wire(monkeypatch, lambda _: {"verdict": "pass"})
        click("request_answer_review")
        assert len(checked) == 1 and checked[0]["prior_issues"][0]["reason"] == item["reason"]
        assert win.document["review_requests"][-1]["status"] == "failed"
        assert not win.document["review_resolution_events"]
        writers = []
        original_record = win.workbench.record_expert_review_decision

        def record(*args, **kwargs):
            writers.append(threading.get_ident())
            return original_record(*args, **kwargs)

        monkeypatch.setattr(win.workbench, "record_expert_review_decision", record)
        click("record_review_decision")
        assert len(writers) == 1 and writers[0] != threading.get_ident()
        assert review_events.item_statuses(win.document)[first["review_id"], item["item_id"]] == "resolved"
        assert len(checked) == 1
        win.reload_document()
        finish(win, app)
        assert win.document["review_requests"][0] == first
        assert win.document["review_resolution_events"][0]["reason"] == "판단 사유"
        assert not win._asset_issues
    finally:
        _dispose_expert_window(app, win)


def test_trace_rejects_stale_read_on_rapid_reselection(app, discussion, monkeypatch):
    from PySide6.QtWidgets import QComboBox
    from caelab.assist import discussions

    path, _, _ = discussion
    win = ExpertWindow(path)
    win.show()
    released = threading.Event()
    started = threading.Event()
    readers, observed = [], []
    try:
        finish(win, app)
        # Two choices are enough to exercise A -> B -> A while A is in flight.
        win.document["turns"].insert(0, dict(id="older", question="다른 질문"))
        original = discussions.verified_turn_trace

        def read(*args, **kwargs):
            readers.append(threading.get_ident())
            if len(readers) == 1:
                started.set()
                released.wait(scaled_timeout(5))
                raise ValueError("obsolete result")
            return original(*args, **kwargs)

        monkeypatch.setattr(discussions, "verified_turn_trace", read)
        deadline = time.monotonic() + scaled_timeout(5)

        def inspect():
            dialog = next(d for d in win.findChildren(QDialog, "expert_trace_dialog") if d.isVisible())
            if time.monotonic() >= deadline:
                dialog.reject()
                return
            if started.is_set() and not released.is_set():
                combo = dialog.findChild(QComboBox, "trace_turn_combo")
                combo.setCurrentIndex(0)
                combo.setCurrentIndex(1)
                observed.append(dialog.findChild(QPushButton, "request_answer_review").isVisible())
                released.set()
            if dialog.property("trace_loading"):
                QTimer.singleShot(10, inspect)
                return
            observed.append(dialog.findChild(QPlainTextEdit, "trace_detail_view").toPlainText())
            dialog.reject()

        QTimer.singleShot(0, inspect)
        win.show_trace_drawer()
        assert len(readers) == 2 and threading.get_ident() not in readers
        assert observed[0] is False and "원답변" in observed[1] and "obsolete" not in observed[1]
    finally:
        released.set()
        win.reload_document()
        _dispose_expert_window(app, win)


def test_trace_destruction_precedes_owner_release_in_real_event_loop(tmp_path):
    """A local owner can disappear immediately after the nested dialog returns."""
    import subprocess
    import sys
    from pathlib import Path

    script = """
import sys
from pathlib import Path
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication
from apps.workbench_qt.expert_window import ExpertWindow
from caelab.assist import experts
from shiboken6 import isValid

class Local(experts.ExpertProvider):
    id, name = 'mock', 'local'
    def availability(self):
        return True, ''

experts.get_provider = lambda *_: Local()
app = QApplication([])
app.setQuitOnLastWindowClosed(False)
closed = []
def reject():
    dialog = app.activeModalWidget()
    if dialog is None or dialog.property('trace_loading'):
        QTimer.singleShot(5, reject)
        return
    closed.append(dialog)
    dialog.reject()

def exercise():
    for own_delete in (False, True):
        win = ExpertWindow(Path(sys.argv[1]) / 'discussion.json')
        win.setAttribute(Qt.WA_DeleteOnClose, own_delete)
        win.show()
        for _ in range(2):
            QTimer.singleShot(0, reject)
            win.show_trace_drawer()
            if isValid(closed[-1]):
                app.exit(2)
                return
        if not win.close():
            app.exit(3)
            return
    QTimer.singleShot(20, app.quit)

QTimer.singleShot(0, exercise)
sys.exit(app.exec() or int(len(closed) != 4))
"""
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], timeout=scaled_timeout(30),
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", CAELAB_UI_SETTINGS_PATH=str(tmp_path / "ui.ini"),
                 CAELAB_EXPERT_SETTINGS_PATH=str(tmp_path / "expert.ini")),
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
