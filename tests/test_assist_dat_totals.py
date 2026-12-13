"""Expert DAT totals must come from the attached run, the final DAT frame and allowed sources."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from caelab.artifact_refs import canonical_sha256
from caelab.assist.contracts import build_role_read_policy
from caelab.assist.query_tools import QueryToolDispatcher, ToolCallV1
from caelab.native import result_adapters, results
from caelab.native.evidence import capture_run_evidence
from caelab.native.run_store import NativeRun, RunStore, utc_now
from test_native_results import _field, _geometry


def _total(name, values, time=2):
    return f" total force (fx,fy,fz) for set {name} and time {time:.7E}\n\n {values}\n\n"


_FIRST = " S T E P    1\n INCREMENT    1\n" + _total("EARLY", "0 0 500", 1)
_LAST = (
    " S T E P    2\n INCREMENT    1\n"
    " forces (fx,fy,fz) for set SUPPORT and time 2.0\n\n 11 0 0 400\n 42 0 0 600\n\n"
    + _total("SUPPORT", "0 0 1000")
    + _total("LEFT", "122.0444 5.146474 508.9764")
    + _total("RIGHT", "-122.0444 -5.146474 491.0236")
)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _case(tmp_path, dat=_FIRST + _LAST, *, frd=False, units=None, unit_source="user"):
    store = RunStore(tmp_path / "분석.runs")
    work = store.root / ("b" * 32)
    (work / "source").mkdir(parents=True)
    deck = work / "model.inp"
    deck.write_text("*NODE PRINT,NSET=SUPPORT,TOTALS=ONLY\nRF\n", encoding="ascii")
    (work / "source/000000.inp").write_bytes(deck.read_bytes())
    revision = _sha(deck)
    records = [{"source_copy": "source/000000.inp", "execution_path": "model.inp",
                "original_sha256": revision, "execution_sha256": revision, "source_path": str(deck)}]
    (work / "job.log").write_text("log only", encoding="ascii")
    (work / "model.dat").write_text(dat, encoding="ascii")
    if frd:
        rows = [(node, [1, 0, 0]) for node in (40, 10, 90, 25)]
        (work / "model.frd").write_text(_geometry() + _field(rows, step=1) + " 9999\n", encoding="ascii")
    result = results.collect_results(work)
    outputs = {key: _sha(work / key) for key in ("model.dat", "model.frd") if (work / key).exists()}
    artifacts = {name: _sha(work / name) for name in ("job.log", *result["exchange_files"])}
    run = NativeRun(work.name, "ccx", work, state="completed", parse_state=result["status"],
                    input_path=str(deck), input_revision=revision, returncode=0, finished_at=utc_now(),
                    units={"length": "mm", "force": "N"} if units is None else units, unit_source=unit_source,
                    result=result, snapshot={"files": records, "includes": [], "input_revision": revision, "outputs": outputs,
                                             "artifacts": {**artifacts, **outputs}})
    store.write(run)
    assets = store.root / "discussions" / "topic" / "assets"
    ev = capture_run_evidence(run, assets, frame_index=0 if frd else None)
    saved = next(file for file in ev["files"] if file["role"] == "dat")
    return SimpleNamespace(store=store, run=run, assets=assets, ev=ev, saved=saved, copy=assets / saved["stored_path"])


def _dispatch(case, sources=("result_summary",), *, scope="case_analysis"):
    policy = build_role_read_policy("theory" if scope == "theory" else "interpretation", sources)
    return QueryToolDispatcher(question_scope=scope, role_policy=policy, request_context_hash="a" * 64,
                               evidence=case.ev, asset_root=case.assets)


def _describe(dispatcher, section):
    return dispatcher.dispatch(ToolCallV1("describe", "evidence.describe", {"section": section}))


def test_trace_drawer_compares_the_same_reply_and_dat_without_resaving_on_close(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit
    from apps.workbench_qt.expert_window import ExpertWindow
    from caelab.assist import discussions, experts
    from test_native_discussions import Provider
    from trace_wait import dispose_closed_window

    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))
    app = QApplication.instance() or QApplication([])
    dat = (_FIRST + _LAST).replace("0 0 1000", "1.737286E-12 -2.456363E-11 1000")
    case = _case(tmp_path, dat, frd=True)
    path = case.assets.parent / "discussion.json"
    doc = discussions.create_discussion(path)
    doc = discussions.attach_evidence(path, case.ev, expected_revision=doc["revision"])
    false_row = "[DAT 최종 프레임 · 단계 2 · 증분 1 · 값 2.0]\n  LEFT  X=0  Y=0  Z=999"
    provider = Provider("모델이 잘못 읽은 답변 101 N\n" + false_row)
    monkeypatch.setattr(experts, "get_provider", lambda *_: provider)
    discussions.ask_discussion(path, "집합별 Z 합계\n" + false_row, evidence_id=case.ev["id"],
                               template_id="interpretation", expected_revision=doc["revision"])
    original = path.read_bytes()
    views = []

    def inspect(dialog):
        from trace_wait import wait_for_trace
        wait_for_trace(dialog)
        from apps.workbench_qt.expert_dat import DatComparison

        detail = dialog.findChild(QPlainTextEdit, "trace_detail_view")
        views.append(detail.toPlainText())
        compare = dialog.findChild(DatComparison)
        assert not compare.button.isEnabled() and compare.output.text().find("−C =") == -1
        if len(views) > 1:
            assert compare.isHidden()
            return QDialog.Accepted
        assert not compare.isHidden()
        a, b, c, axis = compare.boxes
        assert compare.selection() == ("", "", "", "")
        assert a.count() == 3 and a.findText("EARLY") == -1
        for box, label in zip(compare.boxes, ("LEFT", "RIGHT", "SUPPORT", "Z")):
            box.setCurrentText(label)

        def compute(expected):
            assert compare.button.isEnabled() and not compare.output.text()
            compare.button.click()
            assert dialog.property("trace_loading") and not compare.isEnabled()
            wait_for_trace(dialog)
            assert expected in compare.output.text()

        compute("LEFT + RIGHT = 1000 N   |   SUPPORT = 1000 N   |   (A+B)−C = 0 N")
        axis.setCurrentText("X")
        compute("(A+B)−C = -1.737286E-12 N")
        axis.setCurrentText("Y")
        compute("(A+B)−C = 2.456363E-11 N")
        a.setCurrentText("SUPPORT")
        assert "서로 다른" in compare.output.text() and not compare.button.isEnabled()
        b.setCurrentText("LEFT")
        c.setCurrentText("RIGHT")
        axis.setCurrentText("Z")
        compute("(A+B)−C = 1017.9528 N")
        before = case.copy.read_bytes()
        try:
            case.copy.write_bytes(before.replace(b"508.9764", b"608.9764"))
            compare.button.click()
            wait_for_trace(dialog)
            assert compare.isHidden() and not compare.output.text() and not compare.button.isEnabled()
            assert "당시 전달한 값만" in detail.toPlainText()
        finally:
            case.copy.write_bytes(before)
        return QDialog.Accepted

    def reopen():
        return ExpertWindow(path, view_settings=QSettings(str(tmp_path / "view.ini"), QSettings.IniFormat))

    monkeypatch.setattr(QDialog, "exec", inspect)
    win = reopen()
    assert win.close() and path.read_bytes() == original
    dispose_closed_window(win)
    win = reopen()
    try:
        win.wait_for_asset_verification()
        win.show_trace_drawer()
        body, = views
        assert "│ 모델이 잘못 읽은 답변 101 N" in body and "│ 집합별 Z 합계" in body
        assert body.count("\n[DAT 최종 프레임") == 1
        assert body.count("│   LEFT  X=0  Y=0  Z=999") == 2
        assert case.run.id in body and "프레임 1" in body
        assert all(label in body for label in ("DAT 최종 프레임", "단계 2", "LEFT", "Z=508.9764",
                                               "RIGHT", "Z=491.0236", "SUPPORT", "Z=1000.0", case.saved["sha256"]))
        raw = case.copy.read_bytes()
        rows = raw.decode("ascii").splitlines()
        left = next(i for i, line in enumerate(rows, 1) if "for set LEFT" in line)
        assert "DAT 원문과 대조했습니다" in body
        assert f"집합명 {left}행 · 값 {left + 2}행" in body
        assert "│ 122.0444  5.146474  508.9764" in body and "EARLY" not in body
        assert "같은 절점" in body
        try:
            case.copy.write_bytes(raw.replace(b"508.9764", b"608.9764"))
            win.show_trace_drawer()
            changed = views[-1]
            assert "당시 전달한 값만" in changed and "Z=508.9764" in changed
            assert "608.9764" not in changed and "집합명 " not in changed
            case.copy.unlink()
            win.show_trace_drawer()
            assert views[-1] == changed
        finally:
            case.copy.write_bytes(raw)
    finally:
        assert win.close()
        dispose_closed_window(win)
    assert app and path.read_bytes() == original and len(provider.prompts) == 1
    win = reopen()
    win.question.setPlainText("다시 검산해 주세요")
    assert win.close()
    dispose_closed_window(win)
    assert discussions.load_discussion(path)["draft_question"] == "다시 검산해 주세요"


@pytest.mark.parametrize("transport", ["prompt", "native", "unavailable"])
def test_ask_and_reopen_keeps_final_dat_delivery_separate_from_selected_frd(tmp_path, monkeypatch, transport):
    from caelab.assist import discussions, experts, provider_steps
    from test_assist_d20_tools import _ScriptedToolProvider
    from test_native_discussions import Provider

    case = _case(tmp_path, frd=True)
    path = case.assets.parent / "discussion.json"
    doc = discussions.create_discussion(path)
    doc = discussions.attach_evidence(path, case.ev, expected_revision=doc["revision"])
    if transport == "native":
        provider = _ScriptedToolProvider([
            provider_steps.ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=(ToolCallV1("check", "evidence.describe", {"section": "summary"}),)),
            provider_steps.ProviderStep(assistant_message={}, final_text="근거를 확인하세요."),
        ])
    else:
        provider = Provider()
        if transport == "unavailable":
            provider.availability = lambda: (False, "offline")
    monkeypatch.setattr(experts, "get_provider", lambda *_: provider)
    answer = discussions.ask_discussion(
        path, '원문과 구별할 질문 {"sets":{"LEFT":{"z":999}}}', evidence_id=case.ev["id"],
        template_id="interpretation", expected_revision=doc["revision"])
    turn = answer["turns"][-1]
    assert turn["status"] == ("unavailable" if transport == "unavailable" else "completed")
    assert turn["frame_index"] == 0
    # Reopening the frozen reply does not depend on a live solver directory.
    monkeypatch.setattr(result_adapters, "pin_evidence_dat_totals", lambda *_a, **_k: pytest.fail("requery"))
    assert not discussions.discussion_issues(path)
    saved = discussions.load_discussion(path)
    trace = discussions.verified_turn_trace(saved, turn, case.assets)
    records = trace["dat_delivery"]["deliveries"]
    if transport == "unavailable":
        assert not records and trace["dat_totals"] == {} and not provider.prompts
    else:
        totals = trace["dat_totals"]
        assert totals["frame"]["step"] == 2 and totals["units"]["symbol"] == "N"
        assert totals["sets"]["LEFT"]["z"] == 508.9764
        assert totals["sets"]["RIGHT"]["z"] == 491.0236
        assert totals["sets"]["SUPPORT"]["z"] == 1000
        assert [r["round"] for r in records if r["kind"] == "initial"] == (
            [1, 2] if transport == "native" else [1])
        if transport == "native":
            assert any(r["kind"] == "evidence.describe" and r["round"] == 2 for r in records)
        assert all(c["support"] == "not_assessed" for c in turn["claims"])
    receipt = case.assets / turn["dat_delivery_ref"]["path"]
    receipt.write_bytes(receipt.read_bytes() + b" ")
    assert discussions.discussion_issues(path)


@pytest.mark.parametrize("frd", [False, True])
def test_dat_totals_are_the_final_raw_set_values_independent_of_the_frd_selection(tmp_path, monkeypatch, frd):
    case = _case(tmp_path, frd=frd)
    original = deepcopy(case.ev)
    before = {p: _sha(p) for p in case.store.root.rglob("*") if p.is_file()}
    d = _dispatch(case)
    monkeypatch.setattr(results, "collect_results", lambda *a, **kw: pytest.fail("unexpected result export"))
    totals = d.dat_totals(check=lambda: None)
    assert totals["status"] == "verified" and not totals["fit"]
    assert totals["evidence_id"] == case.ev["id"] and totals["run_id"] == case.run.id
    assert totals["source"] == "model.dat" and totals["quantity"] == "total_force"
    assert totals["selection"] == "final_frame" and totals["frame"] == {"step": 2, "increment": 1, "value": 2.0}
    assert totals["sets"] == {
        "SUPPORT": {"x": 0.0, "y": 0.0, "z": 1000.0},
        "LEFT": {"x": 122.0444, "y": 5.146474, "z": 508.9764},
        "RIGHT": {"x": -122.0444, "y": -5.146474, "z": 491.0236},
    }
    assert not totals["truncated"] and totals["counts"] == {"total": 3, "valid": 3, "returned": 3}
    assert totals["units"] == {"symbol": "N", "dimension": "force"} and totals["unit_source"] == "user"
    assert totals["dat_sha256"] == _sha(case.copy) and totals["size_bytes"] == case.copy.stat().st_size
    assert totals["job_sha256"] == _sha(case.run.workdir / "job.json")
    for section in ("overview", "summary"):
        response = _describe(d, section)
        payload, _ = response.to_bounded_json()
        wire = json.loads(payload)
        assert wire["data"]["dat_totals"] == totals
        assert wire["data"]["summary_text"] == case.ev["summary_text"]
        assert wire["data"]["query_field_supported"] is frd
        if frd:
            assert wire["data"]["native_dataset"]["step"] == 1
        ref = wire["evidence_refs"][0]["dat_totals"]
        assert ref["sha256"] == canonical_sha256(totals, exclude_keys=())
        for key in ("job_sha256", "dat_sha256", "frame", "units", "counts", "truncated"):
            assert ref[key] == totals[key]
    wrong = d.dispatch(ToolCallV1("wrong", "evidence.query_field", {"dataset_id": "DAT", "field_id": "total_force"}))
    assert wrong.status == "error" and "evidence_describe" in wrong.error["message"]
    assert case.ev == original and {p: _sha(p) for p in case.store.root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("raw", [
    _LAST + _total("left", "0 0 1"), _LAST + _total("LATE", "0 0 nan"), _LAST + _total("LATE", "0 0 inf"),
    _LAST + _total("LATE", "0 1"), _LAST + _total("LATE", "0 0 0 0"), _LAST + _total("LATE", "0 0 0\n1 2 3"),
    _LAST + _total("LATE", "0 0 0\ntrailing junk"), _LAST + " S T E P    3\n INCREMENT    1\n",
    _LAST.rstrip(), _LAST + " " * 1200 + "1\n", _LAST.replace("fx,fy,fz", "fz,fy,fx"), _LAST.replace("LEFT", "LEFT;cmd"),
    _LAST.replace("RIGHT", ""), _LAST + " stresses (sxx,sxy,sxz) for set T and time 3.0\n\n 1 1 2 3\n",
    _LAST + " displacements (vx,vy,vz) for set T and time 3.0\n\n 1 1 2 3\n",
])
def test_malformed_wrong_or_later_dat_blocks_never_fall_back_to_previous_totals(tmp_path, raw):
    case = _case(tmp_path, _FIRST + raw)
    totals = _dispatch(case).dat_totals(check=lambda: None)
    assert totals["status"] == "unverified" and set(totals) == {"status", "reason"}


@pytest.mark.parametrize("problem", [
    "run", "node", "input", "source", "attachment", "hash", "duplicate", "summary", "summary_frame", "summary_copy",
    "job", "boolean", "unit", "unit_source", "copy_size", "role", "deck",
])
def test_unverified_totals_do_not_destroy_the_original_attachment_summary(tmp_path, problem):
    case = _case(tmp_path)
    run, ev = case.run, case.ev
    if problem == "run":
        ev["run_id"] = "0" * 32
    elif problem == "node":
        ev["node_id"] = "not-the-node"
    elif problem == "input":
        ev["input_manifest"]["artifacts"]["model.dat"] = "f" * 64
    elif problem == "source":
        (run.workdir / "model.dat").write_text(_FIRST, encoding="ascii")
    elif problem == "attachment":
        case.copy.write_bytes(b"changed")
    elif problem == "hash":
        case.saved["expected_sha256"] = "1" * 64
    elif problem == "duplicate":
        ev["files"].append(deepcopy(case.saved))
    elif problem == "summary":
        ev["summary_text"] = ev["summary_text"].replace("508.9764", "507.9764")
    elif problem == "summary_frame":
        ev["summary_text"] = ev["summary_text"].replace('"step": 2', '"step": 1')
    elif problem == "summary_copy":
        ev["summary_text"] += "\n" + next(s for s in ev["summary_text"].splitlines() if s.startswith("DAT 집합 LEFT"))
    elif problem == "job":
        run.result["dat"]["sets"]["SUPPORT"]["total_force"][2] = 999.0
    elif problem == "boolean":
        run.result["dat"]["sets"]["SUPPORT"]["total_force"][0] = False
    elif problem == "unit":
        ev["units"] = {"force": "kN"}
    elif problem == "unit_source":
        ev["unit_source"] = "auto"
    elif problem == "copy_size":
        case.saved["size"] += 1
    elif problem == "role":
        case.saved["stored_path"] = next(f["stored_path"] for f in ev["files"] if f["role"] == "log")
    else:
        (run.workdir / "model.inp").write_bytes(b"changed")
    case.store.write(run)
    response = _describe(_dispatch(case), "summary")
    assert response.status == "ok" and response.data["summary_text"] == ev["summary_text"]
    assert response.data["dat_totals"]["status"] == "unverified"
    assert "sets" not in response.data["dat_totals"] and "dat_totals" not in response.evidence_refs[0]


@pytest.mark.parametrize("units,source", [
    ({}, "user"), ({"force": "N"}, "unknown"), ({"force": "unknown"}, "user"),
    ({"force": {"symbol": "N", "dimension": "length"}}, "user"),
    ({"force": {"symbol": "N", "components": ["N", "N", "kN"]}}, "user"),
])
def test_missing_or_conflicting_unit_declarations_do_not_authorize_values(tmp_path, units, source):
    d = _dispatch(_case(tmp_path, units=units, unit_source=source))
    assert d.dat_totals(check=lambda: None) == {"status": "unverified", "reason": "UNIT_UNKNOWN"}


def test_complete_set_rows_are_bounded_and_reader_limit_does_not_hide_other_evidence(tmp_path, monkeypatch):
    case = _case(tmp_path, "".join(_total(f"FACE_{i}", f"1 2 {i}") for i in range(35)))
    d = _dispatch(case)
    response = _describe(d, "summary")
    totals = response.data["dat_totals"]
    assert totals["counts"] == {"total": 35, "valid": 35, "returned": 16}
    assert totals["truncated"] and response.limits["truncated"]
    assert len(json.dumps(totals, ensure_ascii=False, allow_nan=False)) <= 4096
    assert all(set(row) == {"x", "y", "z"} for row in totals["sets"].values())
    monkeypatch.setattr(result_adapters, "_DAT_SIZE_LIMIT", case.copy.stat().st_size)
    monkeypatch.setattr(results, "_collect_dat", lambda *a: pytest.fail("limit checked too late"))
    limited = _describe(d, "summary")
    assert limited.data["dat_totals"] == {"status": "unverified", "reason": "DAT_SIZE_LIMIT_32_MIB"}
    assert limited.data["summary_text"]


def test_denied_roles_get_no_unauthorized_files_or_provenance(tmp_path, monkeypatch):
    case = _case(tmp_path, frd=True)
    for sources, visible in [(("model_summary",), {"input", "execution_input"}), (("solver_log",), {"log"}),
                             (("result_summary",), {"frd", "exchange", "dat"})]:
        d = _dispatch(case, sources)
        if "result_summary" not in sources:
            monkeypatch.setattr(d, "_resolve_run_store", lambda: pytest.fail("role triggered solver file access"))
            assert d.dat_totals(check=lambda: pytest.fail("permission check came too late")) == {}
            assert _describe(d, "summary").error["code"] == "POLICY_DENIED"
        for section in ("overview", "files"):
            response = _describe(d, section)
            file_roles = {item["role"] for item in response.data["files"]}
            assert file_roles == visible
            if "result_summary" not in sources:
                assert "508.9764" not in response.to_bounded_json()[0]
            assert set(response.provenance["source_hashes"]) == {
                item["stored_path"] for item in case.ev["files"] if item["role"] in visible}
    theory = _dispatch(case, ("knowledge",), scope="theory")
    assert theory.dat_totals(check=lambda: pytest.fail("theory attempted DAT access")) == {}
    denied = _describe(theory, "overview")
    assert denied.status == "error" and not denied.provenance["source_hashes"]
    assert denied.provenance["run_id"] is None
    case.ev["files"].remove(case.saved)
    assert _dispatch(case).dat_totals(check=lambda: pytest.fail("no attached DAT")) == {}


def test_cancellation_and_verification_after_parsing(tmp_path, monkeypatch):
    case = _case(tmp_path)
    d = _dispatch(case)
    n = 0

    def stop():
        nonlocal n
        n += 1
        if n > 6:
            raise TimeoutError("stopped")

    with pytest.raises(TimeoutError, match="stopped"):
        d.dat_totals(check=stop)
    collect = results._collect_dat

    def change(*args):
        parsed = collect(*args)
        case.copy.write_bytes(b"modified")
        return parsed

    monkeypatch.setattr(results, "_collect_dat", change)
    assert d.dat_totals(check=lambda: None) == {"status": "unverified", "reason": "HASH_MISMATCH"}
