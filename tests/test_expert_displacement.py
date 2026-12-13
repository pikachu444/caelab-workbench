"""Check the saved native evidence through the expert's actual trace action."""


def test_quoted_numeric_alias_is_not_itself_proof(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPlainTextEdit
    from apps.workbench_qt.expert_window import ExpertWindow
    from caelab.assist import discussions, experts
    from test_numeric_delivery import _ScriptedToolProvider, _ask, _case, _field, _final, _step, _trace
    from trace_wait import dispose_closed_window, wait_for_trace

    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))
    app = QApplication.instance() or QApplication([])
    case = _case(tmp_path)
    monkeypatch.setattr(discussions, "pin_knowledge_index", lambda **kw: None)
    path, turn = _ask(case, monkeypatch, _ScriptedToolProvider([_step(_field()), _final()]))
    assert turn["status"] == "completed"
    ((alias, entry),) = _trace(path)["numeric_citations"].items()
    before = path.read_bytes()
    views = []
    badges = []

    def inspect(dialog):
        wait_for_trace(dialog)
        if not views:
            from apps.workbench_qt.expert_displacement import DisplacementLookup

            lookup = dialog.findChild(DisplacementLookup)
            assert not lookup.isHidden() and not lookup.button.isEnabled() and not lookup.output.text()
            lookup.node.setText("40")
            assert not lookup.button.isEnabled()
            lookup.axis.setCurrentIndex(1)
            lookup.button.click()
            wait_for_trace(dialog)
            assert "절점 40 · D2 = 8.0 mm" in lookup.output.text() and "2단계" in lookup.output.text()
            lookup.node.setText("25")
            assert not lookup.output.text()
            lookup.button.click()
            wait_for_trace(dialog)
            assert "확인할 수 없습니다" in lookup.output.text()
            lookup.node.setText("90")
            lookup.axis.setCurrentIndex(0)
            lookup.button.click()
            wait_for_trace(dialog)
            assert "절점 90 · D1 = -2.0 mm" in lookup.output.text()
            case.workdir.rename(case.workdir.with_name("offline"))
            lookup.button.click()
            wait_for_trace(dialog)
            assert "확인할 수 없습니다" in lookup.output.text() and "-2.0" not in lookup.output.text()
        views.append(dialog.findChild(QPlainTextEdit, "trace_detail_view").toPlainText())
        badges.append(dialog.findChild(QLabel, "trace_verification_badge").text())
        return QDialog.Accepted

    def offline(*args, **kwargs):
        raise AssertionError("Opening a saved trace must not call a provider")

    monkeypatch.setattr(experts, "get_provider", offline)
    monkeypatch.setattr(QDialog, "exec", inspect)
    window = ExpertWindow(path, view_settings=QSettings(str(tmp_path / "view.ini"), QSettings.IniFormat))
    try:
        window.wait_for_asset_verification()
        window.show_trace_drawer()
        body, = views
        assert case.run.id in body and turn["question"] in body and turn["reply"] in body
        assert entry["display"] in body and "node=40" in body and "6.0 mm" in body
        assert f"[수치: {alias}] · 답변에 표기되지 않음" in body
        assert "[수치: N-ffffffffffffffff] · 최종 요청에서 확인되지 않은 표기" in body
        assert entry["record"]["citation_id"] in body and "/values/0" in body
        assert "[DAT 최종 프레임" not in body and "수치 결과 JSON /values/0" in body
        raw = case.assets / entry["record"]["source"]["tool_result_ref"]["path"]
        original = raw.read_bytes()
        try:
            raw.unlink()
            window.show_trace_drawer()
            assert badges[-1] == "수치 근거 파일 누락" and "파일이 없어" in views[-1]
            raw.write_bytes(original + b" ")
            window.show_trace_drawer()
            assert badges[-1] == "수치 근거 불일치" and "기록과 달라" in views[-1]
            assert all(entry["display"] not in view for view in views[-2:])
        finally:
            raw.write_bytes(original)
    finally:
        assert window.close()
        dispose_closed_window(window)
    assert app and before == path.read_bytes()


def test_nodal_guidance_depends_on_question_and_does_not_create_tool_evidence(tmp_path, monkeypatch):
    from caelab.assist import discussions, experts
    from test_numeric_delivery import _ScriptedToolProvider, _case, _final, _trace

    monkeypatch.setattr(discussions, "pin_knowledge_index", lambda **kw: None)
    case = _case(tmp_path)
    path = case.assets.parent / "discussion.json"
    doc = discussions.create_discussion(path)
    doc = discussions.attach_evidence(path, case.ev, expected_revision=doc["revision"])
    provider = _ScriptedToolProvider([_final() for _ in range(8)])
    monkeypatch.setattr(experts, "get_provider", lambda *_: provider)
    for question, guided in (("40번 절점의 Z 방향 변위는?", True),
                             ("아까 해석에서 DAT 집합의 힘을 알려주세요.", False),
                             ("모든 절점 중 최대 변위는?", False),
                             ("What is the maximum X displacement of node 40 and node 90?", False),
                             ("What is the minimum displacement of node 40 and node 90?", False),
                             ("40번 절점과 90번 절점 중 가장 큰 X 방향 변위는?", False),
                             ("40~90번 절점의 D3 변위는?", False),
                             ("What is the displacement of node 90?", True)):
        doc = discussions.ask_discussion(path, question, evidence_id=case.ev["id"],
                                         template_id="interpretation", expected_revision=doc["revision"])
        last = doc["turns"][-1]
        assert last["question"] == question and last["status"] == "completed"
        prompt = provider.seen_messages[-1][-1]["content"]
        assert ('dataset_id="native-vtu", field_id="DISP"' in prompt) is guided
        assert not _trace(path)["numeric_citations"] and last["budget_used"]["tool_calls"] == 0
