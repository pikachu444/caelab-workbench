"""Round trip a selected theory answer through a separate bounded request."""
import hashlib
import io
import json
import shutil
import threading
import time
from types import SimpleNamespace

import pytest

from caelab.artifact_refs import canonical_json_bytes
from caelab.assist import answer_review, corpus, discussion_reviews, discussions, experts, provider_steps, review_transport
from caelab.workbench import Workbench
from test_assist_d20_tools import _ScriptedToolProvider, _ask_theory, _make_sample_corpus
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


@pytest.mark.parametrize("stage", ["trace", "finish"])
@pytest.mark.parametrize("status", ["cancelled", "timed_out"])
@pytest.mark.parametrize("dispute", [False, True])
def test_late_stop_discards_review_before_freezing_the_result(discussion, monkeypatch, stage, status, dispute):
    path, original, turn = discussion
    sent = wire(monkeypatch, lambda p: _reply(p, dispute=dispute))
    stopped = threading.Event()
    elapsed = 0
    monkeypatch.setattr(discussion_reviews, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed))
    target, key = ((discussions, "verified_turn_trace") if stage == "trace" else (discussion_reviews, "utc_now"))
    real = getattr(target, key)

    def stop_after(*args, **kwargs):
        nonlocal elapsed
        result = real(*args, **kwargs)
        if sent:
            if status == "cancelled":
                stopped.set()
            else:
                elapsed = 90
        return result

    monkeypatch.setattr(target, key, stop_after)
    result = _request(discussion, check_cancelled=stopped.is_set)
    record, = result["review_requests"]
    assert record["status"] == record["error_code"] == status
    assert record["request_count"] == len(sent) == 1 and record["usage"]["total_tokens"] == 9
    assert record["verdict"] == "insufficient"
    assert not any(record[k] for k in ("claim_checks", "modeling_checks", "disagreements",
                                       "limitations", "required_evidence"))
    assert record["coverage"] == answer_review.insufficient(turn["reply"], turn["claims"])["coverage"]
    assert result["pending_request"] is None and result["draft_question"] == original["draft_question"]
    assert dict(result["turns"][0], answer_review_ids=[]) == turn
    artifact = discussions._read_request_json(path.parent / "assets", record["result_ref"],
                                              record["review_id"], "review_result")
    assert artifact["raw"] is None and artifact["review"]["status"] == status
    assert discussions.load_discussion(path) == result
    assert discussions.discussion_issues(path) == []


def test_stop_before_first_review_pins_only_the_original_identity(discussion, monkeypatch):
    path, original, turn = discussion
    root = path.parent / "assets"
    sent = wire(monkeypatch)
    with monkeypatch.context() as guard:
        guard.setattr(corpus, "_document_text", lambda *a, **kw: pytest.fail("Read after cancellation"))
        doc = _request(discussion, check_cancelled=lambda: True)
    review, = doc["review_requests"]
    assert not sent and review["status"] == "cancelled" and review["request_count"] == 0
    assert doc["pending_request"] is None and doc["draft_question"] == original["draft_question"]
    assert dict(doc["turns"][0], answer_review_ids=[]) == turn
    frozen = discussions._read_request_json(root, review["context_ref"], review["review_id"], "review_context")
    assert frozen["source"]["preparation_stopped"] is True and frozen["prompt_sha256"] is None
    assert not {"literature", "citations"}.intersection(frozen["source"])
    assert discussions.discussion_issues(path) == []
    for key in ("question", "reply", "provider_id", "provider_model", "template_id"):
        altered = {**doc["turns"][0], key: "changed"}
        with pytest.raises(ValueError):
            discussion_reviews.verify_reviews({**doc, "turns": [altered]}, root)


def test_cancel_before_history_does_not_read_literature_or_authorize_a_forged_review(discussion, monkeypatch):
    path, _, turn = discussion
    sent = wire(monkeypatch)
    first = _request(discussion)
    with monkeypatch.context() as guard:
        guard.setattr(corpus, "_document_text", lambda *a, **kw: pytest.fail("Source read after cancellation"))
        stopped = _request((path, first, turn), check_cancelled=lambda: True)
    old, review = stopped["review_requests"]
    assert old == first["review_requests"][0] and len(sent) == 1
    assert review["status"] == review["error_code"] == "cancelled" and review["request_count"] == 0
    assert stopped["pending_request"] is None and stopped["draft_question"] == first["draft_question"]
    assert review["request_context_hash"] == old["request_context_hash"]
    assert review["coverage"]["answer_sha256"] == old["coverage"]["answer_sha256"]
    assert discussions.discussion_issues(path) == []
    # A later review may append its ID but cannot change the frozen source identity.
    later = _request((path, stopped, turn))
    assert later["review_requests"][:2] == stopped["review_requests"] and len(sent) == 2
    assert discussions.discussion_issues(path) == []
    root = path.parent / "assets"
    ref = review["result_ref"]
    receipt = root / ref["path"]
    frozen = json.loads(receipt.read_bytes())
    assert frozen["raw"] is None
    # Even matching JSON hashes cannot promote a zero-request preparation stop.
    for change, raw in [
        ({"status": "completed", "verdict": "pass", "request_count": 1}, "{}"),
        ({"status": "completed"}, None), ({"request_count": False}, None), ({"request_count": 1}, None),
        ({"verdict": "pass"}, None), ({"claim_checks": old["claim_checks"]}, None),
        ({"modeling_checks": old["modeling_checks"]}, None), ({"coverage": old["coverage"]}, None),
        ({"disagreements": [{"item_id": "fake"}]}, None), ({"error_code": None}, None),
        ({"usage": {"total_tokens": 1}}, None), ({}, "{}"),
    ]:
        modified = {**frozen, "review": {**frozen["review"], **change}, "raw": raw}
        data = canonical_json_bytes(modified)
        receipt.write_bytes(data)
        modified_ref = dict(ref, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        forged = dict(stopped, review_requests=[old, {**modified["review"], "result_ref": modified_ref}])
        with pytest.raises(ValueError):
            discussion_reviews.verify_reviews(forged, root)


@pytest.mark.parametrize("stage", ["prepare", "final"])
@pytest.mark.parametrize("reason", ["cancelled", "timed_out"])
def test_review_stops_between_real_pdf_pages(tmp_path, monkeypatch, local, stage, reason):
    from test_literature_citations import _publish

    index, _ = _publish(tmp_path, pdf=True)
    path = tmp_path / "pdf.json"
    discussions.create_discussion(path)
    alias = index.chunks[0].corpus_chunk.citation
    author = _ScriptedToolProvider([_answer(alias)])
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(tmp_path / "corpus_idx"))
    monkeypatch.setattr(experts, "get_provider", lambda _: author)
    turn = _ask_theory(path, "Weak form Boundary")
    assert turn["citations"]["verified"] == [alias]
    monkeypatch.delenv("CAELAB_CORPUS_INDEX_DIR")
    monkeypatch.setattr(experts, "get_provider", lambda _: local)
    original = discussions.load_discussion(path)
    sent = wire(monkeypatch)
    pages = []
    clean = corpus.rag._clean_pdf_text

    def extract(text):
        if (stage == "final") == bool(sent):
            pages.append(text)
        return clean(text)

    with monkeypatch.context() as scoped:
        scoped.setattr(corpus.rag, "_clean_pdf_text", extract)
        elapsed = 21 if stage == "prepare" else 90
        scoped.setattr(discussion_reviews, "time", SimpleNamespace(
            monotonic=lambda: time.monotonic() + (elapsed if pages and reason == "timed_out" else 0)))
        doc = _request((path, original, turn), check_cancelled=lambda: bool(pages) and reason == "cancelled")
    assert len(pages) == 1
    record, = doc["review_requests"]
    assert record["request_count"] == len(sent) == int(stage == "final")
    assert record["status"] == record["error_code"] == reason
    assert record["verdict"] == "insufficient" and not record["claim_checks"]
    assert json.loads(path.read_bytes())["pending_request"] is None
    assert discussions.load_discussion(path) == doc and discussions.discussion_issues(path) == []


def test_one_source_read_per_turn_in_history_but_fresh_verification_after_response(discussion, monkeypatch):
    path, _, turn = discussion
    wire(monkeypatch)
    first = _request(discussion)
    second = _request((path, first, turn))
    sent = wire(monkeypatch)
    clean = corpus._document_text
    calls = []

    def extract(*args, **kw):
        calls.append(len(sent))
        return clean(*args, **kw)

    monkeypatch.setattr(corpus, "_document_text", extract)
    last = _request((path, second, turn))
    assert calls == [0, 1]
    assert last["review_requests"][-1]["verdict"] == "pass"
    calls.clear()
    discussion_reviews.verify_reviews(last, path.parent / "assets")
    assert calls == [1]


def test_changed_source_during_review_keeps_integrity_warning_but_finishes_request(discussion, monkeypatch):
    path, original, turn = discussion
    root = path.parent / "assets"
    citations = json.loads((root / turn["literature_citations_ref"]["path"]).read_bytes())
    source, = citations["documents"].values()
    source_path = root / source["source_ref"]["path"]
    initial = source_path.read_bytes()

    def replace_source(payload):
        source_path.write_bytes(b"changed")
        return _reply(payload, dispute=True)

    sent = wire(monkeypatch, replace_source)
    doc = _request(discussion)
    record, = doc["review_requests"]
    assert record["status"] == "failed" and record["error_code"] == "integrity_error"
    assert record["verdict"] == "insufficient" and not record["claim_checks"] and not record["disagreements"]
    assert len(sent) == record["request_count"] == 1
    assert json.loads((root / record["result_ref"]["path"]).read_bytes())["raw"] is None
    assert json.loads(path.read_bytes())["pending_request"] is None
    assert doc["draft_question"] == original["draft_question"] and doc["turns"][0]["reply"] == turn["reply"]
    assert discussions.load_discussion(path) == doc and discussions.discussion_issues(path)
    source_path.write_bytes(initial)
    assert discussions.discussion_issues(path) == [] and discussions.load_discussion(path) == doc


@pytest.mark.parametrize("cancel", [False, True])
def test_late_reader_failure_still_closes_review_and_respects_cancel(discussion, monkeypatch, cancel):
    from pypdf.errors import PdfReadError

    path, _, _ = discussion
    sent = wire(monkeypatch)
    stopped = threading.Event()
    extract = corpus._document_text

    def damaged(*args, **kwargs):
        if sent:
            if cancel:
                stopped.set()
            raise PdfReadError("reader disconnected")
        return extract(*args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(corpus, "_document_text", damaged)
        doc = _request(discussion, check_cancelled=stopped.is_set)
    review, = doc["review_requests"]
    assert review["status"] == ("cancelled" if cancel else "failed")
    assert review["error_code"] == ("cancelled" if cancel else "integrity_error")
    assert len(sent) == review["request_count"] == 1 and not review["claim_checks"]
    assert review["verdict"] == "insufficient" and doc["pending_request"] is None
    assert discussions.load_discussion(path) == doc and discussions.discussion_issues(path) == []


@pytest.mark.parametrize("rights", ["local_only", "partial"])
@pytest.mark.parametrize("mode", ["whole", "split", "detached", "unused", "untagged"])
def test_another_review_source_cannot_certify_an_unavailable_original_tag(tmp_path, monkeypatch, local, rights, mode):
    built, manifest = _make_sample_corpus(tmp_path, approved=True)
    spec = json.loads(manifest.read_bytes())
    body = b"# Additional contact penalty\nDetails about penalty contact convergence within one model.\n"
    second = dict(spec["sources"][0], source_id="second-manual", local_relative_path="second.md",
                  title="Additional contact penalty", sha256=hashlib.sha256(body).hexdigest(), byte_length=len(body))
    if rights == "local_only":
        second["license"] = dict(second["license"], redistribution="local_only")
    else:
        second["extraction_quality"] = "partial"
    (manifest.parent / "second.md").write_bytes(body)
    spec["sources"].append(second)
    manifest.write_text(json.dumps(spec), encoding="utf-8")
    corpus.build_corpus(manifest, output_root=built)
    index, _ = corpus.load_corpus_bundle(built)
    ids = {entry.source_id: entry.corpus_chunk.citation for entry in index.chunks}
    verified, missing = ids["calculix-contact"], ids["second-manual"]
    tag = f"[근거: {missing}]"
    good = f"정상 🧭 [근거: {verified}]."
    answer = good + " 다음 주장 " + tag
    if mode == "unused":
        answer = good
    elif mode == "untagged":
        answer = "Claim"
    elif mode == "whole":
        answer = "Claim " + tag
    path = tmp_path / "mixed.json"
    discussions.create_discussion(path)
    author = _ScriptedToolProvider([provider_steps.ProviderStep(assistant_message={}, final_text=answer)])
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built))
    monkeypatch.setattr(experts, "get_provider", lambda _: author)
    turn = _ask_theory(path)
    doc = discussions.load_discussion(path)
    trace = discussions.verified_turn_trace(doc, turn, path.parent / "assets")
    assert trace["literature_citations"][verified]["status"] == "verified"
    assert trace["literature_citations"][missing]["status"] == (
        "source_unavailable" if rights == "local_only" else "unreviewed")
    monkeypatch.delenv("CAELAB_CORPUS_INDEX_DIR")
    monkeypatch.setattr(experts, "get_provider", lambda _: local)

    def only_first(payload):
        assert set(payload["shown_chunks"]) == {verified, missing}
        result = _reply(payload)
        parts = result["segments"][0]["parts"]
        assert parts[0]["citation_ids"] == [verified]
        if mode in {"split", "detached"}:
            cut = answer.index(tag) + (5 if mode == "split" else 0)
            parts[:] = [dict(parts[0], start=a, end=b)
                        for a, b in ((0, len(good)), (len(good), cut), (cut, len(answer)))]
        return result

    sent = wire(monkeypatch, only_first)
    reviewed = _request((path, doc, turn))
    review, = reviewed["review_requests"]
    assert review["status"] == "completed" and len(sent) == 1
    clean = mode in {"unused", "untagged"}
    assert review["verdict"] == ("pass" if clean else "insufficient")
    expected = (["supported"] if clean else ["not_assessed"] if mode == "whole"
                else ["supported", "not_assessed", "not_assessed"])
    assert [c["support"] for c in review["claim_checks"]] == expected
    assert all(c["citation_ids"] == [verified] for c in review["claim_checks"])
    assert reviewed["turns"][0]["citations"] == turn["citations"]
    assert discussions.load_discussion(path) == reviewed and discussions.discussion_issues(path) == []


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
