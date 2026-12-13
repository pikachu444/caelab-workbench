"""Display separately requested literature reviews beside the original answer."""
from __future__ import annotations

from caelab.assist import discussion_reviews, review_events

_VERDICT = {"pass": "문헌 근거 확인", "revise": "수정 필요", "insufficient": "근거 부족"}
_STATUS = {"pending": "검토 중", "interrupted": "중단됨", "failed": "검토 실패",
           "timed_out": "시간 초과", "cancelled": "취소됨"}
_SUPPORT = {"supported": "근거 확인", "contradicted": "원문과 모순", "not_assessed": "미확인"}
_DISCIPLINE = {"assumptions": "가정", "units": "단위", "measures": "물리량 정의", "BC": "경계조건",
               "mesh": "격자", "contact": "접촉", "convergence": "수렴", "interpretation": "결과 해석"}
_ERRORS = {"invalid_provider_action": "응답 형식 또는 인용 범위를 확인할 수 없습니다.",
           "budget_exhausted": "검토할 내용이 요청 한도를 넘었습니다.",
           "provider_unavailable": "검토 공급자 설정을 확인하세요.",
           "provider_error": "공급자 요청을 완료하지 못했습니다.",
           "integrity_error": "검토 중에 보존된 원문을 확인할 수 없었습니다. 출처와 원본 파일을 확인하세요.",
           "REVIEW_SOURCE_UNAVAILABLE": "원문까지 대조할 수 없는 자료가 있습니다.",
           "REVIEW_SOURCE_CITATION_UNVERIFIED": "원답변의 출처를 확인할 수 없습니다.",
           "REVIEW_QUOTATION_MISSING": "주장을 뒷받침하는 인용 구간이 없습니다.",
           "REVIEW_NUMERIC_EVIDENCE_REQUIRED": "해석·시험 수치를 원자료에서 확인해야 합니다."}


def summary(review):
    result = _STATUS.get(review["status"]) or _VERDICT[review["verdict"]]
    return f"답변 검토 · {result} · 이견 {len(review['disagreements'])}건"


def _quote(text):
    return "\n".join("│ " + line for line in text.splitlines())


def details(document, root, turn, trace):
    """Quote all model-authored text. Never turn pasted headings into host verdicts."""
    discussion_reviews.verify_reviews(document, root)
    states = review_events.item_statuses(document)
    chunks = {item["citation_id"]: item["text"] for item in trace.get("chunks", ())}
    lines = ["[질문]", _quote(turn["question"]), "[원답변]", _quote(turn["reply"]), ""]
    for review in reversed(document.get("review_requests", ())):
        if review["source_turn_id"] != turn["id"]:
            continue
        reviewer = review["reviewer"]
        model = reviewer.get("model_id") or reviewer["provider_id"]
        mode = {"separate_model": "다른 모델", "separate_request_same_model": "같은 모델에 별도 요청",
                "unknown": "모델 구분 미확인"}[review["independence"]]
        requests = "기동 여부 미확인" if review.get("launch_unconfirmed") else f"요청 {review['request_count']}회"
        lines.extend([f"[{summary(review)}]", f"  {model} · {mode} · {requests} · {review['created_at']}"])
        if review["error_code"] in _ERRORS:
            lines.append(_ERRORS[review["error_code"]])
        for claim in review["claim_checks"]:
            start, end = claim["text_span"]
            lines.extend([f"  {_SUPPORT[claim['support']]}", _quote(turn["reply"][start:end]), _quote(claim["reason"])])
            for span in claim["quoted_spans"]:
                cid = span["citation_id"]
                lines.extend([f"  {cid}", _quote(chunks[cid][span["start"]:span["end"]])])
        for row in review["modeling_checks"]:
            if row["result"] in {"issue", "not_assessed"}:
                lines.extend([_DISCIPLINE[row["category"]], _quote(row["reason"])])
        for i, item in enumerate(review["disagreements"], 1):
            state = states[(review["review_id"], item["item_id"])]
            label = {"resolved": "해결", "unresolved": "미해결", "withdrawn": "철회"}[state]
            lines.extend([f"  이견 {i} · {_DISCIPLINE[item['category']]} · {label}",
                          _quote(item["reason"]), _quote(item["required_action"])])
        for message in review["required_evidence"] + review["limitations"]:
            lines.append(_quote(_ERRORS.get(message, message)))
        for event in document["review_resolution_events"]:
            if event["review_id"] == review["review_id"]:
                action = {"resolve": "해결", "withdraw": "철회", "keep": "미해결 유지"}[event["decision"]]
                lines.extend([f"  {action} · {event['created_at']}", _quote(event["reason"])])
        lines.append("")
    return lines

def review_choices(document, turn):
    for i, review in enumerate(document["review_requests"], 1):
        rid = review["review_id"]
        if review["source_turn_id"] == turn["id"] and review["disagreements"]:
            yield f"검토 {i} · 이견 {len(review['disagreements'])}건", rid


def decision_choices(document, turn):
    states = review_events.item_statuses(document)
    for link in review_events.links_for_turn(document, turn):
        rid, iid = link.review_id, link.item_id
        review = next(r for r in document["review_requests"] if r["review_id"] == rid)
        item = next(row for row in review["disagreements"] if row["item_id"] == iid)
        state = {"resolved": "해결", "unresolved": "미해결", "withdrawn": "철회"}[states[rid, iid]]
        yield f"{state} · {_DISCIPLINE[item['category']]} · {' '.join(item['reason'].split())[:90]}", (rid, iid)


def response_text(document, review_id):
    review = next(r for r in document["review_requests"] if r["review_id"] == review_id)
    turn = next(t for t in document["turns"] if t["id"] == review["source_turn_id"])
    lines = ["기존 질문", _quote(turn["question"]), "원답변", _quote(turn["reply"]), "검토 의견"]
    for item in review["disagreements"]:
        lines.extend([_quote(item["reason"]), _quote(item["required_action"])])
    lines.extend(["", "위 이견과 문헌을 대조해 다시 답해 주세요."])
    return "\n".join(lines)
