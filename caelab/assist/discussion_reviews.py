"""Explicit theory answer reviews. Freeze, send once, and verify on reopening."""
from __future__ import annotations

import hashlib
from pathlib import Path
import time
import uuid

from filelock import Timeout

from ..artifact_refs import canonical_json_bytes, canonical_sha256
from ..native.run_store import utc_now
from . import answer_review, discussions as store, experts, review_events, review_transport
from .contracts import RoleReadPolicyV1
from .knowledge import _CITATION


def _turn(document, source_id):
    turns = [item for item in document["turns"] if item["id"] == source_id]
    if len(turns) != 1 or turns[0].get("status") != "completed" or not turns[0].get("reply", "").strip():
        raise ValueError("검토할 완료 답변을 확인할 수 없습니다.")
    if turns[0].get("question_scope") != "theory":
        raise ValueError("이론·문헌 질문의 답변만 검토할 수 있습니다.")
    return turns[0]


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _ReviewStopped(Exception):
    """Stop source extraction without classifying cancellation as damaged evidence."""


def _source_identity(document, turn, root):
    context = store._read_request_json(root, turn["request_context_ref"], turn["id"], "request_context")
    proposer = {"provider_id": turn["provider_id"], "model_id": turn.get("provider_model")}
    if context.get("answer_provider", proposer) != proposer:
        raise ValueError("원답변 작성자와 요청 기록이 일치하지 않습니다.")
    if turn.get("responds_to_review_ids", []) != context.get("responds_to_review_ids", []):
        raise ValueError("답변이 연결된 검토 기록이 다릅니다.")
    source = {
        "discussion_id": document["id"], "source_turn_id": turn["id"], "proposer": proposer,
        "request_context_hash": (context.get("initial_request_context_ref") or turn["request_context_ref"])["sha256"],
        "final_context_sha256": turn["request_context_ref"]["sha256"],
        "question_sha256": _sha(turn["question"]), "answer_sha256": _sha(turn["reply"]),
    }
    segments = store._segment_reply_claims(turn["reply"], turn["id"], turn["citations"]["verified"])
    return source, {"answer": turn["reply"], "segments": segments}, context


def _stopped_source(document, turn, root):
    # A preparation stop pins the turn, not an assertion of verified literature.
    source, inputs, _ = _source_identity(document, turn, root)
    source.update(preparation_stopped=True, turn_sha256=canonical_sha256(turn, exclude_keys=("answer_review_ids",)))
    return source, inputs


def _original(document, turn, root, *, check_cancelled=None):
    trace = store.verified_turn_trace(document, turn, root, check_cancelled=check_cancelled)
    source, inputs, context = _source_identity(document, turn, root)
    # A collected source, or a pre-delivery legacy snapshot, does not establish
    # that the writer saw any of its text. Never look it up in today's corpus.
    chunks = trace["chunks"] if "literature_delivery" in trace else []
    policy = RoleReadPolicyV1.from_dict(context["role_policy"])
    if (policy.template_id != turn["template_id"]
            or policy.policy_sha256 != turn["capability_limits"]["role_policy_sha256"]
            or (chunks and "knowledge" not in policy.allowed_evidence_sources)):
        raise ValueError("원답변에 허용된 자료 범위를 확인할 수 없습니다.")
    shown = {item["citation_id"]: item["text"] for item in chunks}
    if len(shown) != len(chunks) or any(_sha(item["text"]) != item["text_sha256"] for item in chunks):
        raise ValueError("원답변에 전달한 문헌의 식별자 또는 내용이 다릅니다.")
    source.update({
        "evidence_pack_sha256": turn.get("evidence_pack_sha256"),
        "trace_sha256": turn["tool_trace_ref"]["sha256"],
        "role_policy_sha256": policy.policy_sha256,
        "delivery_sha256": (turn.get("literature_delivery_ref") or {}).get("sha256"),
        "literature": [{k: v for k, v in item.items() if k != "text"} for item in chunks],
        "citations": trace.get("literature_citations", {}),
    })
    return source, {**inputs, "shown_chunks": shown}


def _independence(proposer, reviewer):
    if not proposer.get("model_id") or not reviewer.get("model_id"):
        return "unknown"
    if proposer["model_id"] == reviewer["model_id"]:
        return "separate_request_same_model"
    return "separate_model"


def _targets(document, turn, links):
    selected = review_events.validate_reassessment(document, turn, links)
    targets = []
    for link in selected:
        prior = next(r for r in document["review_requests"] if r["review_id"] == link["review_id"])
        item = next(d for d in prior["disagreements"] if d["item_id"] == link["item_id"])
        targets.append({key: item[key] for key in ("category", "reason", "required_action")})
    return selected, targets


def _unavailable_author_claims(inputs, checks, missing):
    """Bind the writer's tags in original Unicode coordinates, even across part cuts."""
    affected = set()
    if not missing:
        return affected
    answer = inputs["answer"]
    plain = _CITATION.sub(lambda match: " " * len(match[0]), answer)
    ordered = sorted(checks, key=lambda c: c["text_span"])
    for segment in inputs["segments"]:
        low, high = segment["text_span"]
        spans = [m.span() for m in _CITATION.finditer(answer, low, high) if m[1] in missing]
        if not spans:
            continue
        previous = None
        for claim in ordered:
            start, end = claim["text_span"]
            if start < low or end > high:
                continue
            has_text = bool(plain[start:end].strip())
            if any(a < end and b > start for a, b in spans):
                affected.add(claim["claim_id"])
                # A citation-only part belongs to the preceding statement in
                # this paragraph. Do not invalidate unrelated earlier claims.
                if not has_text and previous:
                    affected.add(previous)
            if has_text:
                previous = claim["claim_id"]
    return affected


def _outcome(raw, review_id, inputs, source):
    result = answer_review.evaluate(raw, review_id=review_id, **inputs)
    missing = {alias for alias in inputs["shown_chunks"]
               if source["citations"].get(alias, {}).get("status") != "verified"}
    if missing or not inputs["shown_chunks"]:
        result["limitations"].append("REVIEW_SOURCE_UNAVAILABLE")
    if not inputs["shown_chunks"] or any(missing.intersection(row["evidence_refs"])
                                         for row in result["disagreements"]):
        result["verdict"] = "insufficient"
    author_missing = _unavailable_author_claims(inputs, result["claim_checks"], missing)
    for claim in result["claim_checks"]:
        if claim["claim_id"] in author_missing or missing.intersection(claim["citation_ids"]):
            claim["support"] = "not_assessed"
            result["verdict"] = "insufficient"
    return result


def _save_artifact(root, rid, role, payload):
    return store._write_immutable_request_json(
        root, f"requests/{rid}/{role}.json", f"{role}:{rid}", role, f"cae-{role}-v1", payload,
    )


def _save_result(root, record, raw):
    rid = record["review_id"]
    record["result_ref"] = _save_artifact(root, rid, "review_result", {
        "schema_version": 1, "request_id": rid, "review": record, "raw": raw,
    })


def _review_one(document, review, root, read_original):
    rid = review["review_id"]
    if not isinstance(rid, str) or str(uuid.UUID(rid)) != rid or review["request_id"] != rid:
        raise ValueError("검토 요청 식별자가 올바르지 않습니다.")
    turn = _turn(document, review["source_turn_id"])
    frozen = store._read_request_json(root, review["context_ref"], rid, "review_context")
    early_stop = "preparation_stopped" in frozen["source"]
    if early_stop:
        source, inputs = _stopped_source(document, turn, root)
        expected = {
            **answer_review.insufficient(turn["reply"], inputs["segments"]),
            "error_code": review["status"], "request_count": 0, "usage": {}, "launch_unconfirmed": False,
        }
        if (review["status"] not in {"cancelled", "timed_out"} or not review["finished_at"]
                or frozen["prompt_sha256"] is not None or frozen["source"]["preparation_stopped"] is not True
                or canonical_json_bytes({k: review[k] for k in expected}) != canonical_json_bytes(expected)):
            raise ValueError("검토 자료 준비 중단 기록이 올바르지 않습니다.")
    else:
        source, inputs = read_original(turn)
    _, targets = _targets(document, turn, review["reassessment_of"])
    if (frozen["source"] != source or frozen["reviewer"] != review["reviewer"]
            or frozen["prior_issues"] != targets):
        raise ValueError("원답변·근거 또는 검토 담당자가 바뀌었습니다.")
    if (any(review[key] != source[key] for key in ("source_turn_id", "proposer", "request_context_hash"))
            or review["independence"] != _independence(source["proposer"], review["reviewer"])
            or review["reassessment_of"] != frozen["reassessment_of"]):
        raise ValueError("원답변과 검토의 연결이 다릅니다.")
    if review["status"] in {"pending", "interrupted"}:
        if (review["verdict"] != "insufficient" or review["disagreements"] or review.get("result_ref")
                or (review["status"] == "pending" and (document.get("pending_request") or {}).get("id") != rid)):
            raise ValueError("미완료 검토의 결과 기록이 잘못되었습니다.")
        return
    artifact = store._read_request_json(root, review["result_ref"], rid, "review_result")
    if (canonical_json_bytes(artifact["review"]) != canonical_json_bytes(review, exclude_keys=("result_ref",))
            or (early_stop and artifact["raw"] is not None)):
        raise ValueError("저장된 검토 결과가 대화 기록과 일치하지 않습니다.")
    if review["status"] == "completed":
        expected = _outcome(artifact["raw"], rid, inputs, source)
        if review["request_count"] != 1 or any(review[key] != value for key, value in expected.items()):
            raise ValueError("검토 응답과 근거가 일치하지 않습니다.")
    elif review["status"] not in {"failed", "timed_out", "cancelled"} or review["verdict"] != "insufficient":
        raise ValueError("검토 종료 상태가 잘못되었습니다.")


def verify_reviews(document, root, *, target=None, checkpoint=None):
    """Verify the history and optionally return the same pass's checked target."""
    originals = {}

    def read_original(turn):
        if turn["id"] not in originals:
            if checkpoint:
                checkpoint()
            originals[turn["id"]] = _original(document, turn, root, check_cancelled=checkpoint)
            if checkpoint:
                checkpoint()
        return originals[turn["id"]]

    links = {}
    ids = set()
    for review in document["review_requests"]:
        if checkpoint:
            checkpoint()
        rid = review["review_id"]
        if rid in ids:
            raise ValueError("겹치는 검토 식별자가 있습니다.")
        ids.add(rid)
        _review_one(document, review, root, read_original)
        links.setdefault(review["source_turn_id"], []).append(rid)
    for turn in document["turns"]:
        if checkpoint:
            checkpoint()
        if turn.get("answer_review_ids", []) != links.get(turn["id"], []):
            raise ValueError("원답변에 연결된 검토 목록이 다릅니다.")
        if turn.get("status") == "completed" and turn.get("responds_to_review_ids"):
            read_original(turn)
            review_events.links_for_turn(document, turn)
    review_events.validate_resolutions(document, root)
    if target is not None:
        return read_original(target)


def interrupt(document, rid):
    for record in document["review_requests"]:
        if record["review_id"] == rid and record["status"] in {"pending", "interrupted"}:
            record.update(status="interrupted", error_code="interrupted")
            return
    raise store.DiscussionFormatError("중단된 검토 요청을 찾을 수 없습니다.")


def request_answer_review(path, source_turn_id, *, expected_revision, provider_id=None, check_cancelled=None,
                          reassessment_of=()):
    """One separately authorized provider call. Never edits an answer or its citations."""
    path = Path(path).resolve()
    root = path.parent / "assets"
    started = time.monotonic()
    created_at = utc_now()
    deadline = started + store.OVERALL_TIMEOUT_SECONDS
    cutoff = min(deadline, started + store.PREPARATION_TIMEOUT_SECONDS)
    rid = str(uuid.uuid4())
    stopped = None

    def stop_reason():
        nonlocal stopped
        if stopped is None:
            try:
                if check_cancelled is not None and check_cancelled():
                    stopped = "cancelled"
                elif time.monotonic() >= cutoff:
                    stopped = "timed_out"
            except TimeoutError:
                stopped = "timed_out"
            except Exception:
                stopped = "cancelled"
        return stopped

    def checkpoint():
        if stop_reason():
            raise _ReviewStopped

    try:
        with store._lock(path, request=True):
            with store._lock(path):
                document, _ = store._current_raw(path, expected_revision, idle=False)
                store._interrupt(document)
                turn = _turn(document, source_turn_id)
                provider = experts.get_provider(provider_id or document.get("provider_id"))
                if provider.id == "none":
                    raise ValueError("답변 검토에 사용할 공급자를 먼저 설정하세요.")
                reviewer = {"provider_id": provider.id, "model_id": getattr(provider, "model", None)}
                links, targets = _targets(document, turn, reassessment_of)
                try:
                    checkpoint()
                    source, inputs = verify_reviews(document, root, target=turn, checkpoint=checkpoint)
                    checkpoint()
                    messages = answer_review.messages(question=turn["question"], reassess=targets, **inputs)
                except _ReviewStopped:
                    source, inputs = _stopped_source(document, turn, root)
                    messages = None
                except answer_review.ReviewTooLarge:
                    messages = None
                frozen = {
                    "schema_version": 1, "request_id": rid, "source": source, "reviewer": reviewer,
                    "reassessment_of": links, "prior_issues": targets,
                    "prompt_sha256": canonical_sha256(messages) if messages else None,
                }
                ref = _save_artifact(root, rid, "review_context", frozen)
                record = {
                    "schema_version": 1, "review_id": rid, "request_id": rid, "source_turn_id": source_turn_id,
                    "request_context_hash": source["request_context_hash"], "proposer": source["proposer"],
                    "reviewer": reviewer, "independence": _independence(source["proposer"], reviewer),
                    "context_ref": ref, "reassessment_of": links, "created_at": created_at, "finished_at": None,
                    "status": "pending", "error_code": None, "request_count": 0, "usage": {},
                    **answer_review.insufficient(turn["reply"], inputs["segments"]),
                }
                document["review_requests"].append(record)
                turn.setdefault("answer_review_ids", []).append(rid)
                if stopped:
                    record.update(status=stopped, error_code=stopped, launch_unconfirmed=False,
                                  finished_at=utc_now(), elapsed_seconds=time.monotonic() - started)
                    _save_result(root, record, None)
                    return store._write(path, document)
                document["pending_request"] = {
                    "kind": "answer_review", "id": rid, "source_turn_id": source_turn_id,
                    "question": turn["question"], "created_at": record["created_at"],
                }
                pending = store._write(path, document)
            if stop_reason():
                response = review_transport.ReviewResponse(stopped, error_code=stopped)
            elif messages is None:
                response = review_transport.ReviewResponse("failed", error_code="budget_exhausted")
            else:
                cutoff = deadline
                response = review_transport.request_review(
                    provider, messages, deadline=deadline, check_cancelled=check_cancelled,
                )
            record.update(status=response.status, error_code=response.error_code,
                          request_count=response.request_count, usage=response.usage,
                          launch_unconfirmed=response.launch_unconfirmed)
            if response.status in {"cancelled", "timed_out"}:
                stopped = response.status
            candidate = None
            if response.status == "completed" and not stop_reason():
                try:
                    candidate = _outcome(response.raw, rid, inputs, source)
                except answer_review.InvalidReview:
                    record.update(status="failed", error_code="invalid_provider_action")
            with store._lock(path):
                current = store._current(path, pending["revision"], idle=False)
                if current != pending:
                    raise store.DiscussionConflict("요청 중 대화가 바뀌었습니다.")
                # A fresh verification is required after the provider returns.
                # The original may have changed since preparation's cached read.
                try:
                    checkpoint()
                    _review_one(current, current["review_requests"][-1], root,
                                lambda item: _original(current, item, root, check_cancelled=checkpoint))
                except _ReviewStopped:
                    pass
                except Exception:
                    # Reader-specific failures (including PDF extraction) must
                    # close the pending request without publishing an assessment.
                    candidate = None
                    record.update(status="failed", error_code="integrity_error")
                record.update(finished_at=utc_now(), elapsed_seconds=time.monotonic() - started)
                # Do not publish a candidate or its raw text if cancellation
                # or the overall deadline arrived during final source checks.
                raw = None
                if stop_reason():
                    record.update(status=stopped, error_code=stopped)
                elif candidate is not None:
                    record.update(candidate)
                    raw = response.raw
                _save_result(root, record, raw)
                current["review_requests"][-1] = record
                current["pending_request"] = None
                return store._write(path, current)
    except Timeout as exc:
        raise store.DiscussionBusy("이 대화에 진행 중인 요청이 있습니다.") from exc
