"""Link explicit disagreement decisions to frozen reviews and responding turns.

The review service verifies original questions, answers, literature and reviewer
requests. This module verifies relationships and the append-only decision log.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import uuid

from filelock import Timeout

from ..artifact_refs import canonical_sha256
from ..native.run_store import utc_now
from .contracts import ReassessmentLinkV1


_STATE = {"keep": "unresolved", "resolve": "resolved", "withdraw": "withdrawn"}
_EVENT_KEYS = {
    "schema_version", "event_id", "review_id", "item_id", "responding_turn_id",
    "decision", "reason", "actor", "request_context_hash", "created_at",
}


class ReviewContextMismatch(ValueError):
    code = "REVIEW_CONTEXT_MISMATCH"

    def __init__(self, reason="EVIDENCE_SCOPE_MISMATCH"):
        self.details = {"reason": reason}
        super().__init__(f"{self.code} ({reason})")


class ReviewIntegrityError(ValueError):
    code = "integrity_error"

    def __init__(self):
        super().__init__(self.code)


@dataclass(frozen=True)
class _UserAction:
    reference_id: str = field(default_factory=lambda: str(uuid.uuid4()), init=False)


def user_action():
    """Issue a fresh host action for a deliberate user command, never from model JSON."""
    return _UserAction()


def _require(condition, reason="EVIDENCE_SCOPE_MISMATCH"):
    if not condition:
        raise ReviewContextMismatch(reason)


def _text(value):
    _require(isinstance(value, str) and value.strip() and "\x00" not in value)
    return value


def _index(rows, field):
    _require(isinstance(rows, list))
    result = {}
    for row in rows:
        _require(isinstance(row, dict))
        key = _text(row.get(field))
        _require(key not in result)
        result[key] = row
    return result


def _links(values):
    _require(isinstance(values, (list, tuple)))
    try:
        links = [v if isinstance(v, ReassessmentLinkV1) else ReassessmentLinkV1.from_dict(v) for v in values]
    except (TypeError, ValueError):
        raise ReviewContextMismatch() from None
    _require(len(links) == len(set(links)))
    return links


class _Records:
    """Index the verified history without introducing mutable item status fields."""

    def __init__(self, document):
        self.document_id = document["id"]
        self.turns = _index(document["turns"], "id")
        self.position = {tid: n for n, tid in enumerate(self.turns)}
        self.reviews = _index(document["review_requests"], "review_id")
        self.items = {}
        claim_ids = set()
        _require(self.turns.keys().isdisjoint(self.reviews))
        for rid, review in self.reviews.items():
            _require(review.get("request_id") == rid)
            _require(review.get("discussion_id", self.document_id) == self.document_id, "CROSS_DISCUSSION")
            _require(isinstance(review.get("proposer"), dict) and review["proposer"].get("request_id") != rid)
            _require(isinstance(review.get("reviewer"), dict) and review["reviewer"].get("request_id", rid) == rid)
            if review["status"] == "completed":
                _require(type(review.get("request_count")) is int and review["request_count"] == 1)
            claims = _index(review["claim_checks"], "claim_id")
            _require(claim_ids.isdisjoint(claims))
            claim_ids.update(claims)
            for iid, item in _index(review["disagreements"], "item_id").items():
                _require(iid not in self.items and review["status"] == "completed")
                # A verified nonclaim (e.g. a heading) deliberately has no claim ID.
                _require("claim_id" in item and (item["claim_id"] is None or _text(item["claim_id"]) in claims))
                self.items[iid] = rid

    def turn(self, tid):
        _require(_text(tid) in self.turns, "UNKNOWN_TURN")
        turn = self.turns[tid]
        _require(turn.get("discussion_id", self.document_id) == self.document_id, "CROSS_DISCUSSION")
        _require(turn.get("status") == "completed")
        _text(turn.get("reply"))
        return turn

    def original(self, rid, iid):
        _require(_text(rid) in self.reviews, "UNKNOWN_REVIEW")
        _require(self.items.get(_text(iid)) == rid, "UNKNOWN_ITEM")
        review = self.reviews[rid]
        self.turn(review["source_turn_id"])
        try:
            return ReassessmentLinkV1(rid, iid, review["request_context_hash"])
        except ValueError:
            raise ReviewContextMismatch("REFERENCE_HASH_MISMATCH") from None

    def candidates(self, turn):
        tid = turn["id"]
        _require(self.turn(tid) == turn, "CROSS_DISCUSSION")
        ids = turn.get("responds_to_review_ids", [])
        _require(isinstance(ids, list) and all(_text(rid) in self.reviews for rid in ids))
        _require(len(ids) == len(set(ids)))
        result = []
        for rid in ids:
            review = self.reviews[rid]
            _require(review["status"] == "completed" and review["disagreements"])
            for item in review["disagreements"]:
                result.append(self.original(rid, item["item_id"]))
            _require(self.position[review["source_turn_id"]] < self.position[tid])
        return tuple(result)

    def check_links(self, turn, links):
        selected = _links(links)
        if selected:
            _require(set(selected).issubset(self.candidates(turn)))
        return [link.to_dict() for link in selected]

    def event_snapshot(self, event, action, previous):
        _require(isinstance(event, dict) and set(event) == _EVENT_KEYS)
        _require(type(event["schema_version"]) is int and event["schema_version"] == 1)
        _text(event["reason"])
        _text(event["created_at"])
        _require(_text(event["decision"]) in _STATE)
        link = self.original(event["review_id"], event["item_id"])
        _require(event["request_context_hash"] == link.original_context_hash, "REFERENCE_HASH_MISMATCH")
        response = self.turn(event["responding_turn_id"])
        _require(link in self.candidates(response))
        actor = event["actor"]
        _require(isinstance(actor, dict) and set(actor) == {"kind", "reference_id"})
        ref = _text(actor["reference_id"])
        reviewer = None
        if actor["kind"] == "user":
            _require(ref not in self.turns and ref not in self.reviews and action == _action_row(event))
        else:
            _require(actor["kind"] == "reviewer" and action is None and ref in self.reviews)
            reviewer = self.reviews[ref]
            _require(ref != link.review_id and reviewer["source_turn_id"] == response["id"])
            _require(reviewer["status"] == "completed" and link in _links(reviewer["reassessment_of"]))
            _require(event["decision"] == "keep" or reviewer["verdict"] == "pass")
        # The initial context hash belongs to the review. For tool answers the
        # turn's final context points to a different artifact. Pin both via
        # their owners, without copying text, and omit future answer_review_ids.
        frozen = {k: response.get(k) for k in ("id", "reply", "question", "request_context_ref",
                                               "responds_to_review_ids", "evidence_pack_sha256")}
        return {
            "schema_version": 1, "request_id": event["event_id"], "discussion_id": self.document_id,
            "event": event, "user_action": action, "previous_sha256": previous,
            "original_review_sha256": canonical_sha256(self.reviews[link.review_id], exclude_keys=()),
            "response_sha256": canonical_sha256(frozen, exclude_keys=()),
            "reviewer_sha256": canonical_sha256(reviewer, exclude_keys=()) if reviewer else None,
        }


def links_for_turn(document, turn):
    """Return eligible items only. Calling this function never closes an item."""
    return _Records(document).candidates(turn)


def validate_reassessment(document, turn, links):
    """Validate the selected subset before the service creates a reviewer request."""
    return _Records(document).check_links(turn, links)


def _action_row(event):
    return {
        "event_id": event["actor"]["reference_id"], "action": f"{event['decision']}_review_item",
        "review_id": event["review_id"], "item_id": event["item_id"],
        "responding_turn_id": event["responding_turn_id"], "created_at": event["created_at"],
    }


def _check_reviewer_use(events):
    """A decision must not reuse a review after the user reopens that item."""
    used = set()
    for event in events:
        actor = event.get("actor")
        _require(isinstance(actor, dict))
        if actor.get("kind") == "reviewer":
            key = (_text(actor.get("reference_id")), _text(event.get("review_id")), _text(event.get("item_id")))
            _require(key not in used)
            used.add(key)


def _replay(document, root):
    from . import discussions as store

    if not any(document.get(k) for k in ("review_requests", "review_resolution_events",
                                        "review_resolution_refs", "review_resolution_head_sha256", "actual_user_actions")):
        return {}
    records = _Records(document)
    earlier = set()
    for rid, review in records.reviews.items():
        selected = review["reassessment_of"]
        _require(isinstance(selected, list))
        if selected:
            links = records.check_links(records.turn(review["source_turn_id"]), selected)
            _require(all(link["review_id"] in earlier for link in links))
        earlier.add(rid)

    statuses = {(rid, iid): "unresolved" for iid, rid in records.items.items()}
    events = _index(document["review_resolution_events"], "event_id")
    _check_reviewer_use(events.values())
    actions = _index(document.get("actual_user_actions", []), "event_id")
    _require(events.keys().isdisjoint(actions))
    refs = document.get("review_resolution_refs", [])
    _require(isinstance(refs, list) and len(refs) == len(events), "REFERENCE_HASH_MISMATCH")
    previous = None
    for (eid, event), ref in zip(events.items(), refs):
        action = actions.pop(_text(event["actor"].get("reference_id")), None)
        snapshot = records.event_snapshot(event, action, previous)
        _require(isinstance(ref, dict) and ref.get("sha256") == canonical_sha256(snapshot, exclude_keys=())
                 and ref.get("id") == f"review_resolution:{eid}"
                 and ref.get("path") == f"requests/{eid}/review_resolution.json"
                 and ref.get("role") == "review_resolution" and ref.get("format_id") == "cae-review_resolution-v1",
                 "REFERENCE_HASH_MISMATCH")
        if root is not None:
            try:
                actual = store._read_request_json(root, ref, eid, "review_resolution")
            except (OSError, ValueError, KeyError, TypeError):
                raise ReviewIntegrityError() from None
            _require(actual == snapshot, "REFERENCE_HASH_MISMATCH")
        # The next receipt seals the entire reference, including its producer.
        previous = canonical_sha256(ref, exclude_keys=())
        statuses[event["review_id"], event["item_id"]] = _STATE[event["decision"]]
    _require(document.get("review_resolution_head_sha256") == previous, "REFERENCE_HASH_MISMATCH")
    _require(not actions)
    return statuses


def validate_resolutions(document, root=None):
    """Verify item links, action provenance, order and, when available, original bytes."""
    _replay(document, root)


def item_statuses(document):
    """Compute the current view from a verified document. A later keep reopens."""
    return _replay(document, None)


def record_review_resolution(path, review_id, item_id, *, decision, reason, responding_turn_id,
                             actor, expected_revision):
    """Append one explicit decision with its immutable receipt under the discussion lock."""
    from . import discussion_reviews, discussions as store

    path = Path(path).resolve()
    root = path.parent / "assets"
    try:
        with store._lock(path):
            if type(expected_revision) is not int:
                raise store.DiscussionConflict("대화 개정 번호를 확인하세요.")
            document, raw = store._current_raw(path, expected_revision)
            try:
                discussion_reviews.verify_reviews(document, root)
                records = _Records(document)
                link = records.original(review_id, item_id)
                turn = records.turn(responding_turn_id)
                _require(link in records.candidates(turn))
                # A user can act before another reviewer has checked this reply.
                discussion_reviews._original(document, turn, root)
            except ReviewContextMismatch:
                raise
            except (OSError, KeyError, TypeError, ValueError, AttributeError):
                raise ReviewIntegrityError() from None
            user = type(actor) is _UserAction
            if user:
                actor = {"kind": "user", "reference_id": actor.reference_id}
                _require(all(a["event_id"] != actor["reference_id"] for a in document.get("actual_user_actions", [])))
            else:
                _require(isinstance(actor, dict) and actor.get("kind") == "reviewer")
                actor = dict(actor)
            eid = str(uuid.uuid4())
            event = {
                "schema_version": 1, "event_id": eid, "review_id": review_id, "item_id": item_id,
                "responding_turn_id": responding_turn_id, "decision": decision, "reason": reason,
                "actor": actor, "request_context_hash": link.original_context_hash, "created_at": utc_now(),
            }
            action = _action_row(event) if user else None
            refs = document.setdefault("review_resolution_refs", [])
            _check_reviewer_use((*document["review_resolution_events"], event))
            snapshot = records.event_snapshot(event, action, document.get("review_resolution_head_sha256"))
            refs.append(store._write_immutable_request_json(
                root, f"requests/{eid}/review_resolution.json", f"review_resolution:{eid}",
                "review_resolution", "cae-review_resolution-v1", snapshot,
            ))
            document["review_resolution_head_sha256"] = canonical_sha256(refs[-1], exclude_keys=())
            if user:
                document.setdefault("actual_user_actions", []).append(action)
            document["review_resolution_events"].append(event)
            return store._write(path, document, raw_v1_bytes=raw)
    except Timeout as exc:
        raise store.DiscussionBusy("다른 창에서 대화를 저장하고 있습니다.") from exc
