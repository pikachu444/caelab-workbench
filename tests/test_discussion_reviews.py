"""Round trip a selected theory answer through a separate bounded request."""
import io
import json
import shutil

import pytest

from caelab.assist import answer_review, discussions, experts, review_transport
from caelab.workbench import Workbench
from test_assist_d20_tools import _ScriptedToolProvider, _ask_theory
from test_assist_literature_delivery import _answer, _manual
from test_review_transport import _chat, local  # noqa: F401


def _reply(payload, *, dispute=False):
    cid = next(iter(payload["shown_chunks"]))
    segment, = payload["segments"]
    part = dict(start=segment["start"], end=segment["end"], kind="claim", citation_ids=[cid],
                support="contradicted" if dispute else "supported", reason="본문과 대조했습니다.",
                quoted_spans=[dict(citation_id=cid, start=0, end=8)])
    issue = dict(segment_id=segment["segment_id"], part_index=0, category="interpretation",
                 severity="major", reason="설명과 인용문이 다릅니다.", evidence_refs=[cid],
                 required_action="접촉 조건을 확인하세요.")
    return dict(type="answer_review", segments=[dict(segment_id=segment["segment_id"], parts=[part])],
                modeling_checks=[dict(category=key, result="not_applicable", reason="이론 질문")
                                 for key in answer_review.CATEGORIES],
                required_evidence=[], limitations=[], items=[issue] if dispute else [])


@pytest.fixture
def discussion(tmp_path, monkeypatch, local):
    path, spec = _manual(tmp_path, monkeypatch, "penalty contact stiffness changes with mesh refinement")
    author = _ScriptedToolProvider([_answer(spec.citation)], model=local.model)
    monkeypatch.setattr(experts, "get_provider", lambda _: author)
    turn = _ask_theory(path)
    assert turn["status"] == "completed" and turn["citations"]["verified"] == [spec.citation]
    doc = discussions.load_discussion(path)
    doc["draft_question"] = "미작성 초안 · 비공개"
    doc = discussions.save_discussion(path, doc, expected_revision=doc["revision"])
    monkeypatch.setattr(experts, "get_provider", lambda _: local)
    monkeypatch.delenv("CAELAB_CORPUS_INDEX_DIR")
    return path, doc, turn


def wire(monkeypatch, build=_reply):
    sent = []

    def post(req, *, timeout):
        messages = json.loads(req.data)["messages"]
        assert [m["role"] for m in messages] == ["system", "user"]
        body = json.loads(messages[1]["content"])
        sent.append(body)
        return io.BytesIO(json.dumps(_chat(json.dumps(build(body)))).encode())

    monkeypatch.setattr(review_transport, "_open_http", post)
    return sent


def _request(discussion, **kwargs):
    path, original, turn = discussion
    return Workbench().review_expert_answer(path, turn["id"], expected_revision=original["revision"], **kwargs)


def test_selected_answer_survives_copy_and_multiple_explicit_requests(discussion, monkeypatch):
    path, original, turn = discussion
    sent = wire(monkeypatch)
    first = _request(discussion)
    review, = first["review_requests"]
    assert review["status"] == "completed" and review["verdict"] == "pass", review
    assert review["independence"] == "separate_request_same_model"
    assert review["request_count"] == 1 and len(sent) == 1
    assert sent[0]["answer"] == turn["reply"] and sent[0]["question"] == turn["question"]
    assert sent[0]["shown_chunks"] == {x["citation_id"]: x["text"] for x in turn["provided_materials"]}
    assert "비공개" not in str(sent)
    assert first["draft_question"] == original["draft_question"]
    assert dict(first["turns"][0], answer_review_ids=[]) == original["turns"][0]
    with pytest.raises(discussions.DiscussionConflict):
        _request(discussion)
    assert len(sent) == 1
    wire(monkeypatch, lambda payload: _reply(payload, dispute=True))
    second = _request((path, first, turn))
    assert second["review_requests"][0] == review
    assert second["review_requests"][1]["verdict"] == "revise", second["review_requests"][1]
    assert second["review_requests"][1]["disagreements"][0]["severity"] == "major"
    copy_path = path.parent / "연구 사본" / path.name
    shutil.copytree(path.parent / "assets", copy_path.parent / "assets")
    shutil.copyfile(path, copy_path)
    before = copy_path.read_bytes()
    monkeypatch.setattr(experts, "get_provider", lambda _: pytest.fail("unexpected network access"))
    assert discussions.load_discussion(copy_path) == second
    assert discussions.discussion_issues(copy_path) == []
    assert copy_path.read_bytes() == before


@pytest.mark.parametrize("tamper", ["context", "response", "verdict", "turn", "duplicate"])
def test_corrupt_review_is_never_trusted(discussion, monkeypatch, tamper):
    path, doc, _ = discussion
    wire(monkeypatch)
    result = _request(discussion)
    record = result["review_requests"][0]
    if tamper in {"context", "response"}:
        ref = record["context_ref" if tamper == "context" else "result_ref"]
        (path.parent / "assets" / ref["path"]).write_bytes(b"{}")
    elif tamper == "verdict":
        record["verdict"] = "insufficient"
    elif tamper == "turn":
        result["turns"][0]["answer_review_ids"] = []
    else:
        result["review_requests"].append(record)
    assert discussions.request_artifact_issues(result, path.parent / "assets")


def test_failed_and_cancelled_review_do_not_rewrite_question(discussion, monkeypatch):
    path, doc, turn = discussion
    sent = wire(monkeypatch, lambda _: {"verdict": "pass"})
    result = _request(discussion)
    record, = result["review_requests"]
    assert record["status"] == "failed" and record["verdict"] == "insufficient"
    assert record["error_code"] == "invalid_provider_action"
    stopped = _request((path, result, turn), check_cancelled=lambda: True)
    assert stopped["review_requests"][1]["status"] == "cancelled"
    assert stopped["review_requests"][1]["request_count"] == 0 and len(sent) == 1
    assert stopped["draft_question"] == doc["draft_question"]
    assert discussions.discussion_issues(path) == []


def test_interrupted_review_never_autosends_or_replaces_draft(discussion, monkeypatch):
    path, doc, turn = discussion

    def interrupt(*args, **kwargs):
        live = discussions.load_discussion(path)
        assert live["pending_request"]["live"]
        with pytest.raises(discussions.DiscussionBusy):
            _request(discussion)
        raise SystemExit

    monkeypatch.setattr(review_transport, "request_review", interrupt)
    with pytest.raises(SystemExit):
        _request(discussion)
    before = path.read_bytes()
    recovered = discussions.load_discussion(path)
    assert recovered["review_requests"][0]["status"] == "interrupted"
    assert recovered["draft_question"] == doc["draft_question"] and path.read_bytes() == before
    saved = discussions.save_discussion(path, recovered, expected_revision=recovered["revision"])
    assert saved["pending_request"] is None and discussions.discussion_issues(path) == []



def test_respond_reassess_resolve_reopen_and_keep(discussion, monkeypatch, local):
    from caelab.assist import review_events
    path, original, turn = discussion
    wire(monkeypatch, lambda body: _reply(body, dispute=True))
    first = _request(discussion)
    earlier, = first["review_requests"]
    item, = earlier["disagreements"]
    rid = earlier["review_id"]
    cid = turn["citations"]["verified"][0]
    author = _ScriptedToolProvider([_answer(cid)], model=local.model)
    monkeypatch.setattr(experts, "get_provider", lambda _: author)
    with pytest.raises(ValueError):
        _ask_theory(path, responds_to_review_ids=("another-discussion",))
    assert not author.seen_messages
    response = _ask_theory(path, responds_to_review_ids=(rid,))
    assert response["status"] == "completed"
    saved = discussions.load_discussion(path)
    assert saved["draft_question"] == original["draft_question"]
    assert saved["review_resolution_events"] == []
    assert saved["turns"][-1]["responds_to_review_ids"] == [rid]
    assert saved["review_requests"] == [earlier]
    monkeypatch.setattr(experts, "get_provider", lambda _: local)
    sent = wire(monkeypatch, lambda _: {"verdict": "pass"})
    links = review_events.links_for_turn(saved, response)
    assert len(links) == 1
    reassessed = _request((path, saved, response), reassessment_of=links)
    assert len(sent) == 1
    assert sent[0]["prior_issues"] == [{key: item[key] for key in ("category", "reason", "required_action")}]
    assert reassessed["review_requests"][-1]["reassessment_of"] == [
        {"review_id": rid, "item_id": item["item_id"], "original_context_hash": earlier["request_context_hash"]}]
    assert reassessed["review_requests"][0] == earlier
    assert reassessed["review_resolution_events"] == []
    wb = Workbench()
    decided = reassessed
    for decision, state in (("resolve", "resolved"), ("keep", "unresolved")):
        decided = wb.record_expert_review_decision(
            path, rid, item["item_id"], decision=decision, reason="직접 검토한 판단",
            responding_turn_id=response["id"], expected_revision=decided["revision"])
        assert review_events.item_statuses(decided)[rid, item["item_id"]] == state
        assert discussions.discussion_issues(path) == []
        assert discussions.load_discussion(path) == decided
    assert len(decided["review_resolution_events"]) == 2
    assert decided["review_requests"] == reassessed["review_requests"]
    assert len(sent) == 1
    event = decided["review_resolution_events"][0]
    event["reason"] = "몰래 고친 사유"
    assert discussions.request_artifact_issues(decided, path.parent / "assets")



@pytest.mark.parametrize("fail", ["interrupted", "tampered", "expired"])
def test_archiving_failure_finishes_turn_preserves_delivery_and_does_not_certify(fail, tmp_path, monkeypatch):
    from caelab.assist import literature_citations
    path, spec = _manual(tmp_path, monkeypatch)
    provider = _ScriptedToolProvider([_answer(spec.citation)])
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    stop = False

    def fail_freeze(*args, check_cancelled, **kwargs):
        nonlocal stop
        if fail == "tampered":
            raise ValueError("immutable source changed")
        if fail == "expired":
            raise TimeoutError
        stop = True
        check_cancelled()
        pytest.fail("continued source I/O")

    monkeypatch.setattr(literature_citations, "freeze", fail_freeze)
    turn = _ask_theory(path, check_cancelled=lambda: stop)
    assert turn["status"] == {"tampered": "failed", "interrupted": "cancelled", "expired": "timed_out"}[fail]
    if fail == "tampered":
        assert turn["error_code"] == "integrity_error"
    doc = discussions.load_discussion(path)
    assert doc["pending_request"] is None and not turn["reply"]
    trace = discussions.verified_turn_trace(doc, turn, path.parent / "assets")
    assert trace["chunks"][0]["text"] == spec.text
    assert trace["literature_citations"][spec.citation]["status"] == "source_unavailable"


def test_selected_issue_is_the_only_one_sent_for_reassessment(discussion, monkeypatch, local):
    from caelab.assist import review_events
    path, _, turn = discussion

    def two_issues(payload):
        record = _reply(payload, dispute=True)
        record["items"].append(dict(record["items"][0], reason="다른 조건", required_action="추가 자료 요청"))
        return record

    wire(monkeypatch, two_issues)
    reviewed = _request(discussion)
    earlier, = reviewed["review_requests"]
    rid = earlier["review_id"]
    cid = turn["citations"]["verified"][0]
    author = _ScriptedToolProvider([_answer(cid)], model=local.model)
    monkeypatch.setattr(experts, "get_provider", lambda _: author)
    response = _ask_theory(path, responds_to_review_ids=(rid,))
    saved = discussions.load_discussion(path)
    one, two = review_events.links_for_turn(saved, response)
    monkeypatch.setattr(experts, "get_provider", lambda _: local)
    sent = wire(monkeypatch)
    result = _request((path, saved, response), reassessment_of=[two])
    assert len(sent) == 1 and len(sent[0]["prior_issues"]) == 1
    assert sent[0]["prior_issues"][0]["reason"] == "다른 조건"
    last = result["review_requests"][-1]
    assert last["reassessment_of"] == [two.to_dict()]
    assert last["status"] == "completed"
    with pytest.raises(review_events.ReviewContextMismatch):
        review_events.record_review_resolution(
            path, rid, one.item_id, responding_turn_id=response["id"], decision="resolve",
            reason="다른 항목", actor={"kind": "reviewer", "reference_id": last["request_id"]},
            expected_revision=result["revision"])
    assert discussions.load_discussion(path)["review_resolution_events"] == []
