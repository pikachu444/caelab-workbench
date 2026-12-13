"""Receipts for complete CalculiX DAT total-force objects sent on answer calls.

The caller supplies the role-filtered, pinned DAT object from the request context.
No live case, FRD frame, answer text or independently inferred force is consulted.
An exposure establishes neither citation validity nor the meaning of a force.
"""
from __future__ import annotations

import hashlib
import json
import re

from ..artifact_refs import canonical_json_bytes, canonical_sha256


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _render(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _initial_line(source):
    return json.dumps(source, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _verified(source):
    """Check the bounded D20 source shape without re-reading the solver job."""
    if not isinstance(source, dict) or source.get("status") != "verified":
        return False
    try:
        sets, counts = source["sets"], source["counts"]
        total, valid, returned = (counts[key] for key in ("total", "valid", "returned"))
        return (
            set(source) == {"status", "source", "quantity", "selection", "evidence_id", "run_id", "frame",
                            "units", "unit_source", "sets", "counts", "truncated", "dat_sha256", "job_sha256",
                            "size_bytes", "fit"}
            and source["source"] == "model.dat" and source["quantity"] == "total_force"
            and source["selection"] == "final_frame" and source["fit"] is False
            and all(isinstance(source[k], str) and source[k].strip() for k in ("evidence_id", "run_id", "unit_source"))
            and all(re.fullmatch("[0-9a-f]{64}", source[k]) for k in ("dat_sha256", "job_sha256"))
            and type(source["size_bytes"]) is int and source["size_bytes"] > 0
            and set(source["units"]) == {"symbol", "dimension"} and source["units"]["dimension"] == "force"
            and isinstance(source["units"]["symbol"], str) and source["units"]["symbol"].strip()
            and set(source["frame"]) == {"step", "increment", "value"}
            and all(type(source["frame"][k]) is int or source["frame"][k] is None for k in ("step", "increment"))
            and type(source["frame"]["value"]) in (int, float)
            and set(counts) == {"total", "valid", "returned"} and all(type(n) is int for n in (total, valid, returned))
            and isinstance(sets, dict) and 0 < len(sets) == returned <= min(16, valid)
            and valid == total and source["truncated"] is (returned < total)
            and all(isinstance(name, str) and name.strip() and isinstance(row, dict) and set(row) == {"x", "y", "z"}
                    and all(type(n) in (int, float) for n in row.values()) for name, row in sets.items())
            and len(_render(source)) <= 4096
        )
    except (KeyError, TypeError, ValueError):
        return False


def _describe(event, source, round_number):
    call = event.get("call") or {}
    refs = event.get("evidence_refs") or []
    if len(refs) != 1 or refs[0].get("kind") != "evidence":
        return False
    pin = {k: source[k] for k in ("dat_sha256", "job_sha256", "frame", "units", "counts", "truncated")}
    pin["sha256"] = canonical_sha256(source, exclude_keys=())
    return (
        event.get("stage") == "tool_dispatch" and event.get("status") == "completed"
        and event.get("tool_status") == "ok" and type(event.get("round")) is int
        and 0 < event["round"] < round_number
        and call.get("tool_name", "").strip() in ("evidence.describe", "evidence_describe")
        and (call.get("arguments") or {}).get("section", "overview") in ("overview", "summary")
        and isinstance(call.get("call_id"), str) and call["call_id"].strip()
        and refs[0].get("evidence_id") == source["evidence_id"] and refs[0].get("run_id") == source["run_id"]
        and canonical_json_bytes(refs[0].get("dat_totals")) == canonical_json_bytes(pin)
    )


def _tool_display(raw, event, source):
    """Extract only data.dat_totals. Never search strings such as summary_text.

    Chat/CLI carry the bounded JSON string verbatim. Gemini serializes the
    parsed response as canonical JSON. Require an exact full-envelope round
    trip in the corresponding encoding before retaining the nested bytes.
    """
    if not isinstance(raw, str):
        return None
    try:
        envelope = json.loads(raw)
        data = envelope["data"]
        totals = data["dat_totals"]
        if (envelope["status"] != "ok" or envelope["call_id"] != event["call"]["call_id"]
                or data["evidence_id"] != source["evidence_id"] or data["run_id"] != source["run_id"]
                or canonical_json_bytes(envelope["evidence_refs"]) != canonical_json_bytes(event["evidence_refs"])
                or canonical_json_bytes(totals) != canonical_json_bytes(source)):
            return None
        if _render(envelope) == raw:
            return _render(totals)
        if canonical_json_bytes(envelope).decode() == raw:
            return canonical_json_bytes(totals).decode()
    except (KeyError, TypeError, ValueError):
        return None
    return None


def capture(round_number, user, tools, initial, offset, dispatches, dat_totals):
    """Collect just this answer call's intact DAT objects at their host positions."""
    if not _verified(dat_totals):
        return []
    batch = []
    if initial is not None:
        start, rendered = initial
        start += offset
        end = start + len(rendered)
        if (start >= 0 and (not start or user[start - 1:start] == "\n")
                and user[start:end] == rendered and (user[end:end + 1] in ("", "\n") or user[end:] == "...[절단]")
                and rendered == _initial_line(dat_totals)):
            batch.append({"kind": "initial", "round": round_number, "offset": start, "display": rendered})
    for index, (wire, (event, _)) in enumerate(zip(tools, dispatches)):
        if not _describe(event, dat_totals, round_number):
            continue
        text = _tool_display(wire, event, dat_totals)
        if text is not None:
            batch.append({"kind": "evidence.describe", "round": round_number, "dispatch_index": index,
                          "dispatch_round": event["round"], "call_id": event["call"]["call_id"], "display": text})
    return batch


def freeze(dat_totals, deliveries):
    """Build an immutable-JSON-ready receipt, deduplicating exact UTF-8 displays."""
    displays, records = {}, []
    for delivery in deliveries:
        record = dict(delivery)
        raw = record.pop("display")
        digest = _hash(raw)
        displays[digest] = raw
        records.append({**record, "display_sha256": digest})
    return {"schema_version": 1, "source_sha256": canonical_sha256(dat_totals, exclude_keys=()),
            "displays": displays, "deliveries": records}


def verify(manifest, dat_totals, events, rounds):
    """Return only displayed sets from an intact receipt and the frozen request."""
    try:
        return _verify(manifest, dat_totals, events, rounds)
    except (KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError("Malformed DAT delivery receipt") from error


def _verify(manifest, dat_totals, events, rounds):
    if (type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
            or manifest["source_sha256"] != canonical_sha256(dat_totals, exclude_keys=())
            or type(rounds) is not int or rounds < 0):
        raise ValueError("DAT delivery source mismatch")
    displays, deliveries = manifest["displays"], manifest["deliveries"]
    if (not isinstance(displays, dict) or not isinstance(deliveries, list)
            or set(displays) != {record["display_sha256"] for record in deliveries}):
        raise ValueError("DAT delivery byte references mismatch")
    if not deliveries:
        return {}
    if not _verified(dat_totals):
        raise ValueError("Unverified DAT source")
    source = canonical_json_bytes(dat_totals)
    for digest, raw in displays.items():
        if not isinstance(raw, str) or len(raw) > 4096 or _hash(raw) != digest:
            raise ValueError("DAT display SHA256 mismatch")
        payload = json.loads(raw)
        if canonical_json_bytes(payload) != source or raw not in (_render(payload), source.decode()):
            raise ValueError("DAT display differs from frozen source")
    assessments = {ev["round"] for ev in events if ev.get("stage") == "retrieval_assessment"}
    dispatches = [ev for ev in events if ev.get("stage") == "tool_dispatch"]
    previous = (0, -1)
    initial_offset = None
    for record in deliveries:
        number = record["round"]
        if type(number) is not int or not 1 <= number <= rounds or number in assessments:
            raise ValueError("Invalid DAT answer round")
        if record["kind"] == "initial":
            index = -1
            if (type(record["offset"]) is not int or record["offset"] < 0
                    or initial_offset is not None and record["offset"] != initial_offset
                    or displays[record["display_sha256"]] != _initial_line(dat_totals)):
                raise ValueError("Invalid initial DAT display")
            initial_offset = record["offset"]
        elif record["kind"] == "evidence.describe":
            index = record["dispatch_index"]
            if type(index) is not int or not 0 <= index < len(dispatches):
                raise ValueError("Unknown DAT tool dispatch")
            event = dispatches[index]
            if (not _describe(event, dat_totals, number) or type(record["dispatch_round"]) is not int
                    or record["dispatch_round"] != event["round"] or record["call_id"] != event["call"]["call_id"]):
                raise ValueError("DAT dispatch mismatch")
        else:
            raise ValueError("Unknown DAT display kind")
        if (number, index) <= previous:
            raise ValueError("Duplicate or out-of-order DAT exposure")
        previous = (number, index)
    return json.loads(source)
