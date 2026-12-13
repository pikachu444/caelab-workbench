"""DAT exposure uses the actual answer envelope, not an FRD label or generated prose."""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

from caelab.artifact_refs import canonical_json_bytes, canonical_sha256
from caelab.assist import dat_delivery, literature_delivery, provider_steps, query_tools


@pytest.fixture
def totals():
    return {
        "status": "verified", "source": "model.dat", "quantity": "total_force", "selection": "final_frame",
        "evidence_id": "ev-A", "run_id": "run-A",
        "frame": {"step": 2, "increment": None, "value": 2.0},
        "units": {"symbol": "N", "dimension": "force"}, "unit_source": "declared",
        "sets": {"LEFT": {"x": -0.0, "y": 1.0, "z": 508.9764},
                 '우측 "고정"': {"x": 0.0, "y": -1.0, "z": 491.0236}},
        "counts": {"total": 3, "valid": 3, "returned": 2}, "truncated": True,
        "dat_sha256": "a" * 64, "job_sha256": "b" * 64, "size_bytes": 7000, "fit": False,
    }


def _describe(totals, *, section="summary", call_id="d1", round_number=1):
    call = query_tools.ToolCallV1(call_id, "evidence_describe", {"section": section})
    pin = {k: totals[k] for k in ("dat_sha256", "job_sha256", "frame", "units", "counts", "truncated")}
    pin["sha256"] = canonical_sha256(totals, exclude_keys=())
    refs = [{"kind": "evidence", "evidence_id": totals["evidence_id"], "run_id": totals["run_id"],
             "source_kind": "native_run", "dat_totals": pin}]
    # The attached FRD frame number is deliberately different from the DAT step.
    data = {"evidence_id": totals["evidence_id"], "run_id": totals["run_id"], "frame_index": 17,
            "summary_text": "private model note", "dat_totals": totals}
    result = query_tools.ToolResultV1(call_id=call_id, status="ok", data=data, error=None,
                                     evidence_refs=refs, provenance={}, limits={"truncated": True}, elapsed_ms=2)
    event = {"stage": "tool_dispatch", "round": round_number, "status": "completed", "call": call.to_dict(),
             "tool_status": "ok", "evidence_refs": refs}
    return event, result


def _capture(source, wire, event, number=2):
    return dat_delivery.capture(number, "", [wire], None, 0, [(event, [])], source)


def test_initial_line_and_repeated_tool_rounds_preserve_exact_bytes_only(totals):
    event, result = _describe(totals, section="overview")
    wire, _ = result.to_bounded_json()
    rendered = json.dumps(totals, ensure_ascii=False, sort_keys=True)
    prefix = "review advice\n\n"
    prompt = "호스트 결과\n" + rendered + "\nprivate question"
    initial = (prompt.index(rendered), rendered)
    deliveries = []
    dispatches = []

    def record(number, user, tools):
        deliveries.extend(dat_delivery.capture(number, user, tools, initial, len(prefix), dispatches, totals))

    messages = [{"role": "user", "content": prefix + prompt}]
    with literature_delivery.answer_boundary(object(), messages, 1, record):
        pass
    dispatches.append((event, []))
    messages.append({"role": "tool", "content": wire})
    for number in (3, 4):
        with literature_delivery.answer_boundary(object(), messages, number, record):
            pass
    manifest = dat_delivery.freeze(totals, deliveries)
    assert [(r["round"], r["kind"]) for r in manifest["deliveries"]] == [
        (1, "initial"), (3, "initial"), (3, "evidence.describe"), (4, "initial"), (4, "evidence.describe"),
    ]
    assert manifest["deliveries"][0]["offset"] == len(prefix) + initial[0]
    assert len(manifest["displays"]) == 2
    for sha, raw in manifest["displays"].items():
        assert sha == hashlib.sha256(raw.encode("utf-8")).hexdigest()
        assert raw == rendered or raw in wire
    assert "private" not in str(manifest) and "review advice" not in str(manifest)
    # Reload from canonical storage, with no live project, job or active model.
    events = [event, {"stage": "retrieval_assessment", "round": 2}]
    loaded = json.loads(canonical_json_bytes(manifest))
    shown = dat_delivery.verify(loaded, json.loads(canonical_json_bytes(totals)), events, 4)
    assert shown == totals and shown["counts"]["returned"] < shown["counts"]["total"]
    assert shown["truncated"] and len(shown["sets"]) == 2 and "SUPPORT" not in shown["sets"]
    assert shown["frame"]["step"] == 2 and "frame_index" not in shown
    assert shown["fit"] is False and "citation_id" not in shown


@pytest.mark.parametrize("mode", ["raw", "canonical"])
def test_tool_only_original_json_member_survives_wire_format_conversion(totals, mode):
    event, result = _describe(totals)
    wire, _ = result.to_bounded_json()
    if mode == "canonical":
        wire = canonical_json_bytes(json.loads(wire)).decode()
    manifest = dat_delivery.freeze(totals, _capture(totals, wire, event))
    record, = manifest["deliveries"]
    raw = manifest["displays"][record["display_sha256"]]
    assert raw in wire and "private model note" not in raw
    assert record["call_id"] == "d1" and record["dispatch_index"] == 0 and record["dispatch_round"] == 1
    assert dat_delivery.verify(manifest, totals, [event], 2) == totals


def test_complete_initial_only_without_field_tool_or_live_case(totals):
    totals.update(counts={"total": 2, "valid": 2, "returned": 2}, truncated=False)
    totals["frame"]["step"] = None
    line = json.dumps(totals, sort_keys=True, ensure_ascii=False)
    batch = dat_delivery.capture(1, line, [], (0, line), 0, [], totals)
    manifest = dat_delivery.freeze(totals, batch)
    assert dat_delivery.verify(manifest, totals, [], 1) == totals
    assert not dat_delivery.capture(1, line, [], (0, line), 0, [], {})


@pytest.mark.parametrize("change", ["partial_axis", "nan", "extra", "too_large", "bad_count"])
def test_malformed_or_oversized_frozen_source_is_not_displayed(totals, change):
    if change == "partial_axis":
        del totals["sets"]["LEFT"]["y"]
    elif change == "nan":
        totals["sets"]["LEFT"]["z"] = float("nan")
    elif change == "extra":
        totals["extra"] = "private"
    elif change == "too_large":
        totals["unit_source"] = "x" * 4096
    elif change == "bad_count":
        totals["counts"]["returned"] = 1
    line = json.dumps(totals, sort_keys=True, ensure_ascii=False)
    assert not dat_delivery.capture(1, line, [], (0, line), 0, [], totals)


@pytest.mark.parametrize("mode", ["omitted", "cut", "fake", "wrong_position", "inline", "wrong_run"])
def test_only_the_entire_host_line_at_the_real_position_counts(totals, mode):
    row = json.dumps(totals, ensure_ascii=False, sort_keys=True)
    initial = None if mode == "omitted" else (0, row)
    user = {
        "omitted": row, "cut": row[:-1] + "\n... [프롬프트 상한 절단]",
        "fake": 'Question: {"dat_totals":' + row + "}", "wrong_position": "\n" + row,
        "inline": row + ", more text", "wrong_run": row.replace("run-A", "run-B"),
    }[mode]
    captured = dat_delivery.capture(1, user, [], initial, 0, [], totals)
    assert captured == [] and dat_delivery.verify(dat_delivery.freeze(totals, captured), totals, [], 1) == {}


@pytest.mark.parametrize("case", ["unsent", "summary", "opaque", "invalid", "nested", "field", "same_round",
                                  "call_id", "wrong_identity", "wrong_pin", "swapped", "unverified"])
def test_missing_or_non_matching_tool_data_is_never_promoted(totals, case):
    event, result = _describe(totals)
    wire, _ = result.to_bounded_json()
    expected = copy.deepcopy(totals)
    if case == "unsent":
        assert dat_delivery.verify(dat_delivery.freeze(totals, []), totals, [event], 1) == {}
        return
    if case == "summary":
        wire, shrunk = result.to_bounded_json(max_chars=850)
        assert shrunk and "dat_totals" not in json.loads(wire).get("data", {})
    elif case == "opaque":
        wire = provider_steps._enforce_messages_char_budget(
            [{"role": "tool", "content": wire}], max_chars=700)[0]["content"]
    elif case == "invalid":
        wire = wire[:-1]
    elif case == "nested":
        payload = json.loads(wire)
        payload["data"]["summary_text"] = json.dumps(payload["data"].pop("dat_totals"))
        wire = json.dumps(payload, ensure_ascii=False)
    elif case == "field":
        event["call"]["tool_name"] = "evidence.query_field"
    elif case == "same_round":
        event["round"] = 2
    elif case == "call_id":
        event["call"]["call_id"] = "d2"
    elif case == "wrong_identity":
        event["evidence_refs"][0]["run_id"] = "run-B"
    elif case == "wrong_pin":
        event["evidence_refs"][0]["dat_totals"]["sha256"] = "f" * 64
    elif case == "swapped":
        expected["run_id"] = "run-B"
    elif case == "unverified":
        expected = {"status": "unverified", "reason": "SOURCE_CHANGED"}
    assert _capture(expected, wire, event) == []


@pytest.mark.parametrize("key, replacement", [
    ("sets", {"LEFT": {"x": 0.0, "y": 1.0}}),
    ("sets", {"LEFT": {"x": False, "y": 1.0, "z": 508.9764},
              '우측 "고정"': {"x": 0.0, "y": -1.0, "z": 491.0236}}),
    ("frame", {"step": 1, "increment": 1, "value": 2.0}),
    ("units", {"symbol": "kN", "dimension": "force"}),
    ("unit_source", "other"), ("dat_sha256", "d" * 64), ("job_sha256", "e" * 64),
    ("counts", {"total": 3, "valid": 2, "returned": 2}), ("truncated", 1),
    ("fit", 0), ("source", "model.frd"), ("evidence_id", "ev-B"), ("quantity", "reaction"),
])
def test_cross_case_or_axis_tampering_and_type_substitution(totals, key, replacement):
    event, result = _describe(totals)
    wire, _ = result.to_bounded_json()
    receipt = dat_delivery.freeze(totals, _capture(totals, wire, event))
    changed = {**totals, key: replacement}
    with pytest.raises(ValueError):
        dat_delivery.verify(receipt, changed, [event], 2)
    altered = json.loads(wire)
    altered["data"]["dat_totals"] = changed
    substituted = json.dumps(altered, ensure_ascii=False)
    assert not _capture(totals, substituted, event)
    # A recomputed display hash cannot replace the frozen source.
    display = json.dumps(changed, ensure_ascii=False)
    digest = hashlib.sha256(display.encode()).hexdigest()
    receipt["displays"] = {digest: display}
    receipt["deliveries"][0]["display_sha256"] = digest
    with pytest.raises(ValueError):
        dat_delivery.verify(receipt, totals, [event], 2)


@pytest.mark.parametrize("change", ["text", "future", "assessment", "dispatch", "call", "duplicate", "source"])
def test_reopen_rejects_mismatched_round_event_or_display_bytes(totals, change):
    event, result = _describe(totals)
    wire, _ = result.to_bounded_json()
    receipt = dat_delivery.freeze(totals, _capture(totals, wire, event))
    record, = receipt["deliveries"]
    events = [event]
    if change == "text":
        receipt["displays"][record["display_sha256"]] += " "
    elif change == "future":
        record["round"] = 3
    elif change == "assessment":
        events.append({"stage": "retrieval_assessment", "round": 2})
    elif change == "dispatch":
        record["dispatch_index"] = True
    elif change == "call":
        record["call_id"] = "other"
    elif change == "duplicate":
        receipt["deliveries"].append(dict(record))
    else:
        receipt["source_sha256"] = "x" * 64
    with pytest.raises(ValueError):
        dat_delivery.verify(receipt, totals, events, 2)
