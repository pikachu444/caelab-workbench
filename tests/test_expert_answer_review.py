"""Exercise the explicit review action, original text and unsent draft in Qt."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QPlainTextEdit, QPushButton

from apps.workbench_qt.expert_window import ExpertWindow
from test_discussion_reviews import discussion, local, wire, _reply  # noqa: F401
from test_expert_window import app, finish, isolated_view_preferences  # noqa: F401


def _trace(win, *, submit=False):
    result = {}

    def click():
        dialog = next(d for d in win.findChildren(QDialog, "expert_trace_dialog") if d.isVisible())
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
        win.close()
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
        reopen.close()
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

            def act():
                dialog = next(d for d in win.findChildren(QDialog, "expert_trace_dialog") if d.isVisible())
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
        click("record_review_decision")
        assert review_events.item_statuses(win.document)[first["review_id"], item["item_id"]] == "resolved"
        assert len(checked) == 1
        win.reload_document()
        finish(win, app)
        assert win.document["review_requests"][0] == first
        assert win.document["review_resolution_events"][0]["reason"] == "판단 사유"
        assert not win._asset_issues
    finally:
        win.close()
