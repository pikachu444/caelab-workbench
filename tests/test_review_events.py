"""Follow-up decisions against the published lifecycle fixture and on-disk v2 CAS."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from caelab import assist
from caelab.artifact_refs import canonical_sha256
from caelab.assist import discussions as store, review_events as events
from caelab.assist.contracts import ReassessmentLinkV1


_FIXTURE = Path(__file__).parents[1] / "docs/specs/cae-research/evidence/C/tool-review-lifecycle-bundle.json"
_RID = "66666666-6666-5666-8666-666666666666"
_IID = "55555555-5555-5555-8555-555555555555"
_TURN = "88888888-8888-5888-8888-888888888888"
_NEXT = "99999999-9999-5999-8999-999999999999"
_REVIEWER = {"kind": "reviewer", "reference_id": _NEXT}


@pytest.fixture
def case(tmp_path, monkeypatch):
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))["review_followup"]
    path = tmp_path / "discussion.json"
    document = store.create_discussion(path, question_scope="theory")
    original = fixture["original_review"]
    newer = fixture["completed_reviewer"]
    for review in (original, newer):
        # In the application review_id is also the separate request ID.
        review.update(request_id=review["review_id"], request_count=1)
        review["reviewer"]["request_id"] = review["request_id"]
    response = fixture["responding_turn"]
    response.update(status="completed", answer_review_ids=[_NEXT], request_context_ref={"sha256": "b" * 64})
    document.update(
        review_requests=[original, newer],
        turns=[{"id": original["source_turn_id"], "status": "completed", "reply": "First answer",
                "request_context_ref": {"sha256": "a" * 64}, "answer_review_ids": [_RID]}, response],
    )
    store.atomic_json(path, document)
    # The service is a separate integration dependency. Stub only its checks of
    # the two source requests. Exercise real locks, CAS, event assets and replay.
    def original_source(doc, turn, root):
        assert doc["id"] == document["id"] and root == path.parent / "assets"
        if turn["reply"] != fixture["responding_turn"]["reply"]:
            raise ValueError("altered reply")

    monkeypatch.setattr(assist, "discussion_reviews", SimpleNamespace(
        verify_reviews=events.validate_resolutions, _original=original_source,
    ), raising=False)
    return path, document


def _record(path, doc, *, actor=_REVIEWER, decision="resolve", reason="Independent check.",
            rid=_RID, iid=_IID, turn=_TURN):
    return events.record_review_resolution(
        path, rid, iid, decision=decision, reason=reason, responding_turn_id=turn,
        actor=actor, expected_revision=doc["revision"],
    )


def _refuse(path, doc, *, expected="EVIDENCE_SCOPE_MISMATCH", **kwargs):
    store.atomic_json(path, doc)
    before = path.read_bytes()
    with pytest.raises(events.ReviewContextMismatch) as failure:
        _record(path, doc, **kwargs)
    assert failure.value.code == "REVIEW_CONTEXT_MISMATCH"
    assert failure.value.details == {"reason": expected}
    assert path.read_bytes() == before
    assert not list(path.parent.rglob("review_resolution.json"))


def test_original_context_and_reviewed_response_survive_explicit_decisions(case):
    path, doc = case
    first, second = doc["review_requests"]
    assert first["request_context_hash"] != second["request_context_hash"]
    assert first["request_context_hash"] != doc["turns"][0]["request_context_ref"]["sha256"]
    assert events.item_statuses(doc) == {(_RID, _IID): "unresolved"}
    links = events.links_for_turn(doc, doc["turns"][1])
    assert links == (ReassessmentLinkV1(_RID, _IID, first["request_context_hash"]),)
    assert events.validate_reassessment(doc, doc["turns"][1], links) == second["reassessment_of"]
    assert events.validate_reassessment(doc, doc["turns"][1], ()) == []
    assert events.links_for_turn(doc, doc["turns"][0]) == ()
    kept = _record(path, doc, actor=events.user_action(), decision="keep", reason="응답 대기")
    resolved = _record(path, kept)
    assert events.item_statuses(resolved) == {(_RID, _IID): "resolved"}
    withdrawn = _record(path, resolved, actor=events.user_action(), decision="withdraw", reason="직접 확인")
    assert events.item_statuses(withdrawn) == {(_RID, _IID): "withdrawn"}
    reopened = _record(path, withdrawn, actor=events.user_action(), decision="keep", reason="재확인 요청")
    assert events.item_statuses(reopened) == {(_RID, _IID): "unresolved"}
    assert reopened["review_resolution_events"][:3] == withdrawn["review_resolution_events"]
    assert reopened["review_resolution_refs"][:2] == resolved["review_resolution_refs"]
    assert reopened["review_requests"] == doc["review_requests"] and reopened["turns"] == doc["turns"]
    assert reopened["revision"] == doc["revision"] + 4
    assert store.load_discussion(path) == reopened
    root = path.parent / "assets"
    events.validate_resolutions(reopened, root)
    for event in reopened["review_resolution_events"]:
        assert event["request_context_hash"] == first["request_context_hash"]
        assert event["responding_turn_id"] == _TURN
        assert set(event) == {"schema_version", "event_id", "review_id", "item_id", "responding_turn_id",
                              "decision", "reason", "actor", "request_context_hash", "created_at"}
    assert reopened["review_resolution_events"][1]["actor"] == _REVIEWER
    assert [row["action"] for row in reopened["actual_user_actions"]] == [
        "keep_review_item", "withdraw_review_item", "keep_review_item",
    ]
    assert len(list(root.rglob("review_resolution.json"))) == 4


def test_old_unreviewed_history_has_no_resolution_state():
    doc = {"turns": [{"reply": "legacy"}], "review_requests": [], "review_resolution_events": []}
    assert events.item_statuses(doc) == {}
    assert events.validate_resolutions(doc) is None


def test_user_can_act_before_reassessment_but_cannot_reuse_token(case):
    path, doc = case
    later = doc["review_requests"].pop()
    doc["turns"][1]["answer_review_ids"] = []
    store.atomic_json(path, doc)
    actor = events.user_action()
    saved = _record(path, doc, actor=actor)
    assert events.item_statuses(saved) == {(_RID, _IID): "resolved"}
    with pytest.raises(events.ReviewContextMismatch):
        _record(path, saved, actor=actor, decision="keep")
    assert store.load_discussion(path) == saved
    saved["turns"][1]["answer_review_ids"].append(_NEXT)
    saved["review_requests"].append(later)
    events.validate_resolutions(saved, path.parent / "assets")


@pytest.mark.parametrize("actor", [
    {"kind": "user", "reference_id": "user-action-fixture-1"},
    {"kind": "reviewer", "reference_id": "proposer-request"},
    {"kind": "reviewer", "reference_id": _TURN},
    {"kind": "reviewer", "reference_id": _RID},
    {"kind": "reviewer", "reference_id": _NEXT, "result": "pass"},
    {"kind": "reviewer", "reference_id": ""}, "user", None,
])
def test_serialized_user_or_proposer_cannot_impersonate_a_reviewer(case, actor):
    _refuse(*case, actor=actor)


@pytest.mark.parametrize("bad,reason", [
    ({"rid": "missing"}, "UNKNOWN_REVIEW"), ({"iid": "missing"}, "UNKNOWN_ITEM"),
    ({"turn": "missing"}, "UNKNOWN_TURN"), ({"decision": "pass"}, "EVIDENCE_SCOPE_MISMATCH"),
    ({"reason": " "}, "EVIDENCE_SCOPE_MISMATCH"), ({"reason": True}, "EVIDENCE_SCOPE_MISMATCH"),
])
def test_invalid_resolution_appends_nothing(case, bad, reason):
    _refuse(*case, expected=reason, **bad)


@pytest.mark.parametrize("bad", [
    "missing_link", "two_fields", "wrong_item", "wrong_hash", "wrong_review", "extra", "duplicate", "tuple",
])
def test_link_selection_and_record_require_the_same_exact_original(case, bad):
    path, doc = case
    newer = doc["review_requests"][1]
    selected = newer["reassessment_of"]
    link = selected[0]
    if bad == "missing_link":
        selected.clear()
    elif bad == "two_fields":
        del link["original_context_hash"]
    elif bad == "wrong_item":
        link["item_id"] = "other"
    elif bad == "wrong_hash":
        link["original_context_hash"] = newer["request_context_hash"]
    elif bad == "wrong_review":
        link["review_id"] = _NEXT
    elif bad == "extra":
        link["check_id"] = _IID
    elif bad == "duplicate":
        selected.append(deepcopy(link))
    elif bad == "tuple":
        selected[0] = (_RID, _IID)
    if selected:
        with pytest.raises(events.ReviewContextMismatch):
            events.validate_reassessment(doc, doc["turns"][1], selected)
    _refuse(path, doc)


@pytest.mark.parametrize("fault", [
    "wrong_claim", "duplicate_item", "duplicate_review", "duplicate_turn", "duplicate_response",
    "missing_response", "failed_response", "earlier_response", "own_response", "wrong_turn",
    "pending", "failed", "timed_out", "cancelled", "interrupted", "no_request", "boolean_request_count",
    "insufficient", "revise", "proposer", "different_doc", "missing_claim",
    "wrong_actor", "duplicate_claim", "boolean_original_count",
])
def test_model_cannot_close_without_a_completed_linked_reassessment(case, fault):
    path, doc = case
    original, reviewer = doc["review_requests"]
    response = doc["turns"][1]
    reason = "EVIDENCE_SCOPE_MISMATCH"
    if fault == "wrong_claim":
        original["disagreements"][0]["claim_id"] = reviewer["claim_checks"][0]["claim_id"]
    elif fault == "missing_claim":
        del original["disagreements"][0]["claim_id"]
    elif fault == "duplicate_claim":
        reviewer["claim_checks"][0]["claim_id"] = original["claim_checks"][0]["claim_id"]
    elif fault == "boolean_original_count":
        original["request_count"] = True
    elif fault == "wrong_actor":
        reviewer["reviewer"]["request_id"] = "proposer-request"
    elif fault == "duplicate_item":
        reviewer["disagreements"] = deepcopy(original["disagreements"])
        reviewer["disagreements"][0]["claim_id"] = reviewer["claim_checks"][0]["claim_id"]
    elif fault == "duplicate_review":
        doc["review_requests"].append(deepcopy(reviewer))
    elif fault == "duplicate_turn":
        doc["turns"].append(deepcopy(response))
    elif fault == "duplicate_response":
        response["responds_to_review_ids"].append(_RID)
    elif fault == "missing_response":
        response["responds_to_review_ids"] = []
    elif fault == "failed_response":
        response["status"] = "failed"
    elif fault == "earlier_response":
        doc["turns"].reverse()
    elif fault == "own_response":
        original["source_turn_id"] = _TURN
    elif fault == "wrong_turn":
        reviewer["source_turn_id"] = original["source_turn_id"]
    elif fault in {"pending", "failed", "timed_out", "cancelled", "interrupted"}:
        reviewer["status"] = fault
    elif fault == "no_request":
        reviewer["request_count"] = 0
    elif fault == "boolean_request_count":
        reviewer["request_count"] = True
    elif fault in {"insufficient", "revise"}:
        reviewer["verdict"] = fault
    elif fault == "proposer":
        reviewer["proposer"]["request_id"] = _NEXT
    elif fault == "different_doc":
        response["discussion_id"] = "different"
        reason = "CROSS_DISCUSSION"
    _refuse(path, doc, expected=reason)


def test_nonclaim_and_multiple_items_are_distinct_and_only_selected_item_is_closed(case):
    path, doc = case
    original, newer = doc["review_requests"]
    original["disagreements"].append({**original["disagreements"][0], "item_id": "heading", "claim_id": None})
    all_links = events.links_for_turn(doc, doc["turns"][1])
    assert len(all_links) == 2
    assert events.validate_reassessment(doc, doc["turns"][1], all_links[:1]) == newer["reassessment_of"]
    _refuse(path, doc, iid="heading")
    saved = _record(path, doc)
    assert events.item_statuses(saved) == {(_RID, _IID): "resolved", (_RID, "heading"): "unresolved"}
    decided = _record(path, saved, iid="heading", actor=events.user_action(), decision="withdraw")
    assert events.item_statuses(decided)[_RID, "heading"] == "withdrawn"


def test_reviewer_request_is_single_use_per_item_even_after_user_keep(case):
    path, doc = case
    original, newer = doc["review_requests"]
    original["disagreements"].append({**original["disagreements"][0], "item_id": "second"})
    newer["reassessment_of"].append({**newer["reassessment_of"][0], "item_id": "second"})
    store.atomic_json(path, doc)
    resolved = _record(path, doc)
    reopened = _record(path, resolved, actor=events.user_action(), decision="keep")
    before = path.read_bytes()
    for decision in ("keep", "resolve", "withdraw"):
        with pytest.raises(events.ReviewContextMismatch):
            _record(path, reopened, decision=decision)
    assert path.read_bytes() == before
    assert len(list(path.parent.rglob("review_resolution.json"))) == 2
    remaining = _record(path, reopened, iid="second")
    assert events.item_statuses(remaining) == {(_RID, _IID): "unresolved", (_RID, "second"): "resolved"}
    # A repeated completed review must also be rejected during history replay,
    # even if a new receipt ID and a matching chain have been supplied.
    duplicate = deepcopy(remaining["review_resolution_events"][0])
    duplicate["event_id"] = "repeated"
    previous = remaining["review_resolution_refs"][-1]
    root = path.parent / "assets"
    payload = json.loads((root / remaining["review_resolution_refs"][0]["path"]).read_bytes())
    payload.update(event=duplicate, request_id="repeated", previous_sha256=canonical_sha256(previous))
    receipt = store._write_immutable_request_json(
        root, "requests/repeated/review_resolution.json", "review_resolution:repeated",
        "review_resolution", "cae-review_resolution-v1", payload,
    )
    remaining["review_resolution_events"].append(duplicate)
    remaining["review_resolution_refs"].append(receipt)
    remaining["review_resolution_head_sha256"] = canonical_sha256(receipt)
    with pytest.raises(events.ReviewContextMismatch) as failure:
        events.validate_resolutions(remaining, root)
    assert failure.value.details["reason"] == "EVIDENCE_SCOPE_MISMATCH"


def test_removing_the_latest_user_decision_cannot_silently_restore_resolved(case):
    path, doc = case
    resolved = _record(path, doc)
    reopened = _record(path, resolved, actor=events.user_action(), decision="keep")
    for key in ("review_resolution_events", "review_resolution_refs", "actual_user_actions"):
        reopened[key].pop()
    with pytest.raises(events.ReviewContextMismatch) as failure:
        events.validate_resolutions(reopened, path.parent / "assets")
    assert failure.value.details["reason"] == "REFERENCE_HASH_MISMATCH"
    with pytest.raises(events.ReviewContextMismatch):
        events.item_statuses(reopened)


def test_revision_and_busy_precede_append_and_original_corruption_is_distinct(case):
    path, doc = case
    before = path.read_bytes()
    for bad_revision in (1, False, 0.0):
        with pytest.raises(store.DiscussionConflict):
            _record(path, {**doc, "revision": bad_revision})
    for request in (False, True):
        with store._lock(path, request=request), pytest.raises(store.DiscussionBusy):
            _record(path, doc)
    assert path.read_bytes() == before
    damaged = deepcopy(doc)
    damaged["turns"][1]["reply"] = "Edited text"
    store.atomic_json(path, damaged)
    with pytest.raises(events.ReviewIntegrityError, match="integrity_error"):
        _record(path, damaged, actor=events.user_action())
    assert not list(path.parent.rglob("review_resolution.json"))


@pytest.mark.parametrize("fault", [
    "reason", "decision", "actor", "event_id", "context", "alias", "user_action", "raw", "missing_ref",
    "old_review", "new_review", "reply", "swap", "drop_first", "orphan", "reference_alias",
    "first_producer", "last_producer", "head",
])
def test_receipts_detect_mutation_on_reopening(case, fault):
    path, doc = case
    first = _record(path, doc, actor=events.user_action(), decision="keep")
    saved = _record(path, first)
    root = path.parent / "assets"
    history = saved["review_resolution_events"]
    refs = saved["review_resolution_refs"]
    if fault == "reason":
        history[0]["reason"] = "Changed"
    elif fault == "decision":
        history[0]["decision"] = "withdraw"
        saved["actual_user_actions"][0]["action"] = "withdraw_review_item"
    elif fault == "actor":
        history[1]["actor"]["reference_id"] = _TURN
    elif fault == "event_id":
        history[1]["event_id"] = history[0]["event_id"]
    elif fault == "context":
        history[0]["request_context_hash"] = saved["review_requests"][1]["request_context_hash"]
    elif fault == "alias":
        history[0]["response_turn_id"] = history[0].pop("responding_turn_id")
    elif fault == "user_action":
        saved["actual_user_actions"].clear()
    elif fault == "raw":
        (root / refs[0]["path"]).write_bytes(b"{}")
    elif fault == "missing_ref":
        refs.pop()
    elif fault == "reference_alias":
        refs[0]["id"] = refs[1]["id"]
    elif fault == "first_producer":
        refs[0]["producer"]["id"] = "altered"
    elif fault == "last_producer":
        refs[-1]["producer"]["id"] = "altered"
    elif fault == "head":
        saved["review_resolution_head_sha256"] = "0" * 64
    elif fault == "old_review":
        saved["review_requests"][0]["disagreements"][0]["reason"] = "Changed"
    elif fault == "new_review":
        saved["review_requests"][1]["request_context_hash"] = "a" * 64
    elif fault == "reply":
        saved["turns"][1]["reply"] = "Changed"
    elif fault == "swap":
        refs.reverse()
        history.reverse()
    elif fault == "drop_first":
        del refs[0], history[0]
        saved["actual_user_actions"].clear()
    elif fault == "orphan":
        saved["actual_user_actions"].append({**saved["actual_user_actions"][0], "event_id": "orphan"})
    store.atomic_json(path, saved)
    expected = events.ReviewIntegrityError if fault == "raw" else events.ReviewContextMismatch
    with pytest.raises(expected):
        events.validate_resolutions(store.load_discussion(path), root)
    with pytest.raises(expected):
        _record(path, saved)
    assert len(list(root.rglob("review_resolution.json"))) == 2
