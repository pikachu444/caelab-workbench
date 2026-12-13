"""Bind a host-rendered numeric citation to a complete answer-tool transmission."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import re
from uuid import UUID

from ..artifact_refs import canonical_json_bytes, canonical_sha256
from ..result_readers import ResultError
from .contracts import ROLE_POLICY_V2_ID
from .query_tools import MAX_RESULT_CHARS, MAX_TOOL_ROUNDS, MAX_VALUES_LIMIT, normalize_tool_name


class NumericSourceError(ValueError):
    """A saved numeric dependency is missing or no longer matches its receipt."""

    def __init__(self, availability):
        self.availability = availability
        super().__init__("보관된 수치 근거 파일이 없어 원래 값을 확인할 수 없습니다."
                         if availability == "source_unavailable" else
                         "보관된 수치 근거가 원래 기록과 달라 값을 확인할 수 없습니다.")


class Checkpoint:
    """Keep caller interrupts distinct from identically typed file/validation errors."""

    def __init__(self, callback):
        self.callback = callback
        self.interrupted = None

    def __call__(self):
        if self.callback is not None:
            try:
                if self.callback() is True:
                    raise RuntimeError("근거 확인이 취소되었습니다.")
            except Exception as error:
                self.interrupted = error
                raise


def enabled(evidence, policy):
    return bool(
        evidence and evidence.get("source_kind") in ("run", "native_run") and evidence.get("run_id")
        and evidence.get("solver_id") == "calculix" and type(evidence.get("frame_index")) is int
        and evidence["frame_index"] >= 0
        and policy.policy_id == ROLE_POLICY_V2_ID and "result_summary" in policy.allowed_evidence_sources
        and "evidence.query_field" in policy.allowed_query_tools
        and "selected-node-vector-v1" in policy.allowed_result_projections
    )


def _alias(record):
    identifier = UUID(record["citation_id"])
    if identifier.version != 5 or str(identifier) != record["citation_id"]:
        raise ValueError("Invalid numeric citation identifier")
    return "N-" + identifier.hex[:16]


def _envelope(tool, alias, display):
    # Keep the immutable ToolResult intact. Only the answer transport gets the
    # additional citation presentation. The provider cannot supply these fields.
    return {**tool, "data": {**tool["data"], "numeric_citation": {
        "alias": alias, "display": display,
        "instruction": f"이 절점 수치를 답변에 쓸 때 [수치: {alias}]를 함께 표시하세요.",
    }}}


def _text(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Offer:
    record: dict
    wire: str
    canonical_wire: str


def prepare(root, *, request_context_hash, role_policy_sha256, tool_result, projection, evidence, run_store,
            check_cancelled):
    from .numeric_citations import build_record

    check = Checkpoint(check_cancelled)
    try:
        record, display = build_record(
            root, request_context_hash=request_context_hash, role_policy_sha256=role_policy_sha256,
            tool_result=tool_result, projection=projection, evidence=evidence, run_store=run_store,
            check_cancelled=check,
        )
    except (ValueError, OSError) as error:
        if (error is check.interrupted or isinstance(error, TimeoutError)
                or isinstance(error, ResultError) and error.code == "POLICY_DENIED"):
            raise
        # A diagnostic field query may still be useful without a provable citation.
        return None
    payload = _envelope(tool_result.to_dict(), _alias(record), display)
    wire = _text(payload)
    if len(wire) > MAX_RESULT_CHARS:
        return None
    return Offer(record, wire, canonical_json_bytes(payload).decode())


def _binding(record, call, index, step):
    return {"alias": _alias(record), "record_sha256": canonical_sha256(record, exclude_keys=()),
            "query_sha256": canonical_sha256({"call": call, "dispatch_index": index, "round": step}, exclude_keys=())}


def dispatch_binding(offer, call, index, step):
    # The ordinary JSON byte order cannot be reconstructed from canonical
    # artifacts. Pin it before the provider adapter receives the result.
    return {**_binding(offer.record, call.to_dict(), index, step), "envelope_sha256": _sha(offer.canonical_wire),
            "wire_sha256": _sha(offer.wire)}


def capture(round_number, tools, dispatches, offers):
    """Observe intact tool fields at the actual adapter boundary, never by text search."""
    if len(tools) != len(dispatches):
        return []
    delivered = []
    for i, wire in enumerate(tools):
        event = dispatches[i][0]
        offer = offers.get(i)
        if (offer and event.get("numeric_offer") and event["round"] < round_number
                and wire in (offer.wire, offer.canonical_wire)):
            delivered.append((i, round_number, wire))
    return delivered


def freeze(events, offers, deliveries):
    """Deduplicate exact transmitted strings, keeping unexposed dispatches separate."""
    tools = [event for event in events if event.get("stage") == "tool_dispatch"]
    entries, shown, wires = [], [], {}
    for i, event in enumerate(tools):
        if "numeric_offer" in event:
            entries.append({"dispatch_index": i, "record": offers[i].record})
            event["numeric_deliveries"] = []
    for i, round_number, wire in deliveries:
        if i >= len(tools) or "numeric_offer" not in tools[i]:
            continue
        digest = _sha(wire)
        wires[digest] = wire
        delivery = {"dispatch_index": i, "round": round_number, "wire_sha256": digest}
        shown.append(delivery)
        tools[i]["numeric_deliveries"].append(delivery)
    return {"schema_version": 1, "dispatches": entries, "deliveries": shown, "wires": wires}


def _match_tool(tool, event, evidence, context_hash, ref):
    call = event["call"]
    args = call["arguments"]
    data = tool["data"]
    requested = args.get("selection") or {}
    ids = requested.get("ids")
    limit = args.get("limit", 200)
    prov = tool["provenance"]
    if (event["status"] != "completed" or tool["status"] != "ok" or event["tool_status"] != tool["status"]
            or tool["error"] is not None or event["error"] is not None
            or tool["limits"]["truncated"] is not False or len(data["validity"]) != 1 or data["validity"][0] is not True
            or normalize_tool_name(call["tool_name"]) != "evidence.query_field"
            or not isinstance(call["call_id"], str) or not call["call_id"].strip() or call["call_id"] != tool["call_id"]
            or set(args) - {"dataset_id", "field_id", "component", "selection", "operator", "limit"}
            or args["dataset_id"] != "native-vtu" or not isinstance(args["field_id"], str)
            or args["field_id"].strip() != "DISP" or type(limit) is not int or not 1 <= limit <= MAX_VALUES_LIMIT
            or args.get("operator", "values") != data["operator"] or data["operator"] not in ("values", "identity")
            or args["component"] != data["component"]
            or requested.get("kind", "node_ids") != "node_ids" or set(requested) - {"kind", "ids"}
            or not isinstance(ids, list) or len(ids) != 1 or type(ids[0]) is not int or ids[0] <= 0
            or canonical_json_bytes({k: v for k, v in ref["selection"].items() if k != "revision_sha256"})
            != canonical_json_bytes(requested)
            or data["entity_ids"] != ids or data["projection_id"] != "selected-node-vector-v1"
            or prov["request_context_hash"] != context_hash or prov["run_id"] != evidence["run_id"]
            or type(prov["frame_index"]) is not int or prov["frame_index"] != evidence["frame_index"]
            or data["frame_index"] != evidence["frame_index"]
            or round(event["elapsed_ms"], 3) != tool["elapsed_ms"]
            or any(canonical_json_bytes(event[k]) != canonical_json_bytes(tool[k])
                   for k in ("evidence_refs", "provenance", "limits"))):
        raise ValueError("Numeric result does not match its original field query")


def verify(root, manifest, events, *, context, policy, evidence, status, rounds, check_cancelled=None):
    """Reopen frozen evidence. The current run store and the current provider are irrelevant."""
    if (type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
            or set(manifest) != {"schema_version", "request_id", "dispatches", "deliveries", "wires"}
            or not isinstance(manifest["dispatches"], list) or not isinstance(manifest["deliveries"], list)
            or not isinstance(manifest["wires"], dict) or type(rounds) is not int or not 0 <= rounds <= MAX_TOOL_ROUNDS
            or not enabled(evidence, policy) or context["role_policy"] != policy.to_dict()):
        raise ValueError("Invalid numeric evidence policy or delivery record")
    context_hash = context["initial_request_context_ref"]["sha256"]
    # A rejected oversized batch has a terminal event but no dispatched calls.
    tools = [event for event in events if event.get("stage") == "tool_dispatch"
             and not (event.get("status") == "budget_exhausted" and "call" not in event)]
    if any(type(event["round"]) is not int or not 0 < event["round"] <= rounds
           or (i and event["round"] < tools[i - 1]["round"]) for i, event in enumerate(tools)):
        raise ValueError("Invalid tool dispatch order")
    positions = [i for i, event in enumerate(tools) if "numeric_offer" in event]
    if (canonical_json_bytes([entry["dispatch_index"] for entry in manifest["dispatches"]])
            != canonical_json_bytes(positions)):
        raise ValueError("Numeric dispatch list differs from the trace")
    offered = {}
    check = Checkpoint(check_cancelled)
    for i, entry in zip(positions, manifest["dispatches"]):
        from .numeric_citations import resolve_record

        check()
        record = entry["record"]
        event = tools[i]
        bound = event["numeric_offer"]
        # Validate the locator's owner before interpreting a missing target as
        # lost evidence. A changed record or a different query is not a loss.
        if (set(entry) != {"dispatch_index", "record"}
                or not re.fullmatch(r"[0-9a-f]{64}", bound["wire_sha256"])
                or {k: v for k, v in bound.items() if k not in ("envelope_sha256", "wire_sha256")}
                != _binding(record, event["call"], i, event["round"])):
            raise ValueError("Numeric dispatch identity mismatch")
        try:
            display, tool = resolve_record(
                root, record, request_context_hash=context_hash, role_policy_sha256=policy.policy_sha256,
                evidence=evidence, check_cancelled=check,
            )
        except (FileNotFoundError, ValueError) as error:
            if error is check.interrupted:
                raise
            if isinstance(error, ResultError):
                if error.code == "POLICY_DENIED" or error.availability not in ("source_unavailable", "corrupt"):
                    raise
                raise NumericSourceError(error.availability) from error
            raise NumericSourceError("source_unavailable" if isinstance(error, FileNotFoundError) else "corrupt") from error
        _match_tool(tool, event, evidence, context_hash, record["source"]["source_result_ref"])
        alias = _alias(record)
        payload = _envelope(tool, alias, display)
        if bound["envelope_sha256"] != canonical_sha256(payload, exclude_keys=()):
            raise ValueError("Numeric envelope identity mismatch")
        offered[i] = (alias, record, display, canonical_json_bytes(payload))

    calls = Counter(event["call"]["call_id"] for event in tools)
    aliases = Counter(item[0] for item in offered.values())
    received = {i: [] for i in offered}
    used = set()
    final_answer = any(ev.get("stage") == "provider" and ev.get("status") == "completed" and type(ev.get("round")) is int
                       and ev.get("round") == rounds for ev in events)
    visible = {}
    for delivery in manifest["deliveries"]:
        i, step, digest = (delivery[k] for k in ("dispatch_index", "round", "wire_sha256"))
        if (set(delivery) != {"dispatch_index", "round", "wire_sha256"}
                or type(i) is not int or i not in offered or type(step) is not int
                or not tools[i]["round"] < step <= rounds
                or (received[i] and received[i][-1]["round"] >= step)):
            raise ValueError("Invalid numeric delivery round")
        wire = manifest["wires"][digest]
        alias, record, display, canonical = offered[i]
        # Gemini transmits a parsed object. Other adapters retain a JSON string.
        parsed = json.loads(wire)
        if (_sha(wire) != digest or len(wire) > MAX_RESULT_CHARS or canonical_json_bytes(parsed) != canonical
                or not (wire == canonical.decode()
                        or (wire == _text(parsed) and digest == tools[i]["numeric_offer"]["wire_sha256"]))):
            raise ValueError("Incomplete or changed numeric tool display")
        received[i].append(delivery)
        used.add(digest)
        if (status == "completed" and final_answer and step == rounds
                and aliases[alias] == calls[tools[i]["call"]["call_id"]] == 1):
            visible[alias] = {"record": record, "display": display}
    if (set(manifest["wires"]) != used or any(canonical_json_bytes(tools[i]["numeric_deliveries"])
                                             != canonical_json_bytes(rows) for i, rows in received.items())):
        raise ValueError("Numeric deliveries differ from the trace")
    return visible
