"""Prove what reached an answer call, separately from tool dispatch and collected evidence."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import shutil
from uuid import UUID

import pytest

from caelab.artifact_refs import canonical_json_bytes
from caelab.assist import discussions, experts, numeric_delivery, openscience, provider_steps
from caelab.assist.contracts import ROLE_POLICY_V1_ID, build_role_read_policy
from caelab.assist.query_tools import ToolCallV1
from caelab.native.evidence import capture_run_evidence
from test_assist_d20_tools import _FakeHTTPResp, _ScriptedToolProvider
from test_assist_literature_delivery import _cli_process
from test_assist_pinned_fields import _case as _field_case
from test_openscience_provider import configured  # noqa: F401 — isolated local CLI


def _case(tmp_path):
    case = _field_case(tmp_path)
    # The field-only fixture omits the input inventory used by saved discussions.
    deck = case.workdir / "model.inp"
    (case.workdir / "source").mkdir()
    shutil.copyfile(deck, case.workdir / "source/000000.inp")
    snapshot = case.run.snapshot
    snapshot["files"][0].update(source_copy="source/000000.inp", source_path=str(deck))
    snapshot.update(includes=[], outputs={"model.frd": snapshot["artifacts"]["model.frd"]})
    case.store.write(case.run)
    case.ev = capture_run_evidence(case.run, case.assets, frame_index=1)
    return case


def _args(**changes):
    return {"dataset_id": "native-vtu", "field_id": "DISP", "component": "x",
            "selection": {"ids": [40]}, **changes}


def _field(cid="calc", **changes):
    return ToolCallV1(cid, "evidence_query_field", _args(**changes))


def _step(*calls):
    return provider_steps.ProviderStep(assistant_message={"role": "assistant", "content": ""}, tool_calls=calls)


def _final():
    return provider_steps.ProviderStep(assistant_message={}, final_text="측정값 [수치: N-ffffffffffffffff]")


def _ask(case, monkeypatch, provider, *, template="interpretation", policy=None, check_cancelled=None):
    path = case.assets.parent / "discussion.json"
    doc = discussions.create_discussion(path)
    if policy:
        doc["tool_policy_id"] = policy
        path.write_bytes(canonical_json_bytes(doc))
    doc = discussions.attach_evidence(path, case.ev, expected_revision=doc["revision"])
    monkeypatch.setattr(experts, "get_provider", lambda *_: provider)
    answer = discussions.ask_discussion(
        path, "40번 절점의 x 변위는? [수치: N-ffffffffffffffff]", evidence_id=case.ev["id"],
        template_id=template, expected_revision=doc["revision"], check_cancelled=check_cancelled)
    return path, answer["turns"][-1]


def _trace(path):
    doc = discussions.load_discussion(path)
    return discussions.verified_turn_trace(doc, doc["turns"][-1], path.parent / "assets")


@pytest.mark.parametrize("protocol", ["chat", "anthropic", "gemini", "structured"])
def test_complete_native_tool_wire_in_real_adapters_without_dat(tmp_path, monkeypatch, configured, protocol):
    case = _case(tmp_path)
    monkeypatch.setenv("CAELAB_EXPERT_API_KEY", "test-token-1234")
    monkeypatch.setenv("CAELAB_EXPERT_MODEL", "fake")
    monkeypatch.setenv("CAELAB_EXPERT_ENDPOINT", "https://example.invalid")
    requests = []
    name = "evidence_query_field"

    def answer():
        if protocol == "gemini":
            return canonical_json_bytes(requests[-1]["contents"][-1]["parts"][0]["functionResponse"]["response"]).decode()
        if protocol == "anthropic":
            return requests[-1]["messages"][-1]["content"][0]["content"]
        if protocol == "structured":
            return requests[-1].split("\n[tool] ")[1]
        return requests[-1]["messages"][-1]["content"]

    def reply():
        return "6 mm [수치: " + json.loads(answer())["data"]["numeric_citation"]["alias"] + "]"

    def post(request, timeout):
        requests.append(json.loads(request.data))
        first = len(requests) == 1
        if protocol == "anthropic":
            block = ({"type": "tool_use", "id": "a", "name": name, "input": _args()}
                     if first else {"type": "text", "text": reply()})
            return _FakeHTTPResp({"content": [block], "stop_reason": "tool_use" if first else "end_turn"})
        if protocol == "gemini":
            part = {"functionCall": {"name": name, "args": _args()}} if first else {"text": reply()}
            return _FakeHTTPResp({"candidates": [{"content": {"parts": [part]}, "finishReason": "STOP"}]})
        message = {"role": "assistant", "content": None if first else reply()}
        if first:
            message["tool_calls"] = [{"id": "a", "type": "function",
                                      "function": {"name": name, "arguments": json.dumps(_args())}}]
        return _FakeHTTPResp({"choices": [{"message": message, "finish_reason": "tool_calls" if first else "stop"}]})

    def launch(command, **kwargs):
        requests.append(kwargs["stdin"].read().decode("utf-8"))
        if len(requests) == 1:
            return _cli_process(json.dumps({"type": "tool_call", "calls": [
                {"id": "a", "name": name, "arguments": _args()}]}))
        return _cli_process(json.dumps({"type": "final", "answer": reply(), "claims": []}))

    if protocol == "structured":
        monkeypatch.setenv("CAELAB_EXPERT_MODEL", "openai-codex/fake")
        provider = experts.OpenScienceProvider(structured_action=True)
        monkeypatch.setattr(openscience.subprocess, "Popen", launch)
    else:
        provider = {"chat": experts.LocalLLMProvider, "anthropic": experts.AnthropicProvider,
                    "gemini": experts.GeminiProvider}[protocol]()
    monkeypatch.setattr(provider_steps.urllib.request, "urlopen", post)
    path, turn = _ask(case, monkeypatch, provider)
    assert turn["status"] == "completed", turn["error"]
    assert len(requests) == turn["budget_used"]["rounds"] == 2
    assert "dat_delivery_ref" not in turn and turn["citations"]["shown_ids"] == []
    assert turn["reply"] == reply()
    wire = answer()
    offered = json.loads(wire)["data"]["numeric_citation"]
    trace = _trace(path)
    assert not trace["chunks"]
    (alias, visible), = trace["numeric_citations"].items()
    assert alias == offered["alias"] == "N-" + UUID(visible["record"]["citation_id"]).hex[:16]
    assert visible["display"] == offered["display"] and f"[수치: {alias}]" in offered["instruction"]
    assert json.loads(wire)["data"]["values"] == [6.0] and json.loads(wire)["data"]["entity_ids"] == [40]
    receipt = trace["numeric_delivery"]
    delivery, = receipt["deliveries"]
    assert delivery == {"dispatch_index": 0, "round": 2, "wire_sha256": hashlib.sha256(wire.encode()).hexdigest()}
    assert receipt["wires"] == {delivery["wire_sha256"]: wire}
    assert not discussions.discussion_issues(path)
    # A copied conversation cannot silently ask the live run or re-render a different display.
    copied = shutil.copytree(path.parent, tmp_path / "새 위치") / path.name
    assert _trace(copied)["numeric_citations"] == trace["numeric_citations"]


@pytest.mark.parametrize("template", ["interpretation", "convergence", "material", "next_test"])
def test_registered_result_readers_keep_literature_and_numeric_aliases_apart(tmp_path, monkeypatch, template):
    case = _case(tmp_path)
    monkeypatch.setattr(discussions, "pin_knowledge_index", lambda **kw: None)
    calls = [_step(ToolCallV1("describe", "evidence.describe", {"section": "datasets"})),
             _step(_field()), _final()]
    path, turn = _ask(case, monkeypatch, _ScriptedToolProvider(calls), template=template)
    assert turn["status"] == "completed", turn["error"]
    trace = _trace(path)
    assert len(trace["numeric_citations"]) == 1 and "N-ffffffffffffffff" not in trace["numeric_citations"]
    assert trace["numeric_delivery"]["deliveries"][0]["dispatch_index"] == 1
    assert not turn["citations"]["verified"]


@pytest.mark.parametrize("limit", [1, 1000])
def test_normalized_field_preserves_actual_selection_and_query(tmp_path, monkeypatch, limit):
    case = _case(tmp_path)
    selection = {"kind": "node_ids", "ids": [40]}
    call = _field(field_id=" DISP ", selection=selection, limit=limit, component="D1", operator="identity")
    path, turn = _ask(case, monkeypatch, _ScriptedToolProvider([_step(call), _final()]))
    assert turn["status"] == "completed"
    trace = _trace(path)
    visible, = trace["numeric_citations"].values()
    ref = visible["record"]["source"]["source_result_ref"]
    assert ref["field_id"] == "DISP" and ref["component"] == "D1"
    assert {k: v for k, v in ref["selection"].items() if k != "revision_sha256"} == selection
    assert next(e["call"] for e in trace["events"] if "numeric_offer" in e) == call.to_dict()


@pytest.mark.parametrize("prior_call", [False, True])
def test_oversized_batch_failure_preserves_earlier_receipt(tmp_path, monkeypatch, prior_call):
    case = _case(tmp_path)
    calls = [_step(_field())] if prior_call else []
    calls.append(_step(*[_field(str(index)) for index in range(4)]))
    path, turn = _ask(case, monkeypatch, _ScriptedToolProvider(calls))
    assert turn["status"] == "failed"
    trace = _trace(path)
    assert any(e.get("requested_calls") == 4 and e["status"] == "budget_exhausted" for e in trace["events"])
    assert len(trace["numeric_delivery"]["dispatches"]) == len(trace["numeric_delivery"]["deliveries"]) == int(prior_call)
    assert not trace["numeric_citations"]
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("scenario", ["never_requested", "wrong_tool", "duplicate_call", "masked", "aggregate", "v1"])
def test_no_numeric_authority_from_unrelated_or_incomplete_result(tmp_path, monkeypatch, scenario):
    case = _case(tmp_path)
    shared = ToolCallV1("calc", "evidence.describe", {"section": "summary"})
    calls = {"never_requested": (), "wrong_tool": (shared,), "duplicate_call": (_field(), shared),
             "masked": (_field(selection={"ids": [25]}),), "aggregate": (_field(operator="mean"),),
             "v1": (_field(),)}[scenario]
    provider = _ScriptedToolProvider(([_step(*calls)] if calls else []) + [_final()])
    path, turn = _ask(case, monkeypatch, provider, policy=ROLE_POLICY_V1_ID if scenario == "v1" else None)
    assert turn["status"] == "completed", turn["error"]
    trace = _trace(path)
    assert not trace.get("numeric_citations")
    if scenario == "v1":
        assert "numeric_delivery_ref" not in turn
    elif scenario != "duplicate_call":
        assert not trace["numeric_delivery"]["deliveries"]


@pytest.mark.parametrize("case_name", ["shortened", "never_exposed", "cancelled", "timed_out", "budget"])
def test_dispatch_and_earlier_exposure_are_not_final_answer_authority(tmp_path, monkeypatch, case_name):
    case = _case(tmp_path)

    def describe(i):
        return _step(ToolCallV1(str(i), "evidence.describe", {"section": "summary"}))

    sequence = [_step(_field()), describe(1), _final()]
    if case_name == "shortened":
        original = provider_steps._enforce_messages_char_budget

        def shrink_final(messages, *, max_chars):
            count = sum(message["role"] == "tool" for message in messages)
            if count == 2:
                max_chars = len(messages[0]["content"]) + 64
            return original(messages, max_chars=max_chars)

        monkeypatch.setattr(provider_steps, "_enforce_messages_char_budget", shrink_final)
    elif case_name == "never_exposed":
        sequence = [describe(1), describe(2), describe(3), _step(_field())]
    elif case_name == "budget":
        sequence = [_step(_field()), describe(1), describe(2), describe(3)]
    provider = _ScriptedToolProvider(sequence)

    def cancel():
        if case_name == "cancelled" and len(provider.seen_messages) == 2:
            raise RuntimeError("cancel")

    if case_name == "timed_out":
        original_step = provider.step

        def timeout(*args, **kwargs):
            step = original_step(*args, **kwargs)
            if len(provider.seen_messages) == 2:
                raise TimeoutError("timeout")
            return step

        provider.step = timeout
    path, turn = _ask(case, monkeypatch, provider, check_cancelled=cancel)
    expected = {"shortened": "completed", "never_exposed": "failed", "budget": "failed"}.get(case_name, case_name)
    assert turn["status"] == expected, turn["error"]
    trace = _trace(path)
    dispatch, = trace["numeric_delivery"]["dispatches"]
    assert dispatch["dispatch_index"] == (3 if case_name == "never_exposed" else 0)
    delivered = trace["numeric_delivery"]["deliveries"]
    assert [record["round"] for record in delivered] == {
        "never_exposed": [], "budget": [2, 3, 4],
    }.get(case_name, [2])
    assert not trace["numeric_citations"]
    if case_name == "shortened":
        clipped = json.loads(next(m["content"] for m in provider.seen_messages[-1] if m["role"] == "tool"))
        assert not clipped.get("data")


def test_tampered_wire_dispatch_round_and_identity_fail_even_with_rehashed_envelope(tmp_path, monkeypatch):
    case = _case(tmp_path)
    provider = _ScriptedToolProvider([_step(_field()), _final()])
    path, turn = _ask(case, monkeypatch, provider)
    assert turn["status"] == "completed"
    trace = _trace(path)
    context = json.loads((case.assets / turn["request_context_ref"]["path"]).read_bytes())
    role = build_role_read_policy("interpretation", ("result_summary",))

    def verify(manifest, events):
        return numeric_delivery.verify(case.assets, manifest, events, context=context, policy=role, evidence=case.ev,
                                       status="completed", rounds=2)

    for mutation in ("dispatch", "round", "tool", "position", "mask", "alias", "text", "missing",
                     "order", "query", "bool_limit", "limit", "kind", "explicit_kind", "redirect"):
        manifest, events = deepcopy((trace["numeric_delivery"], trace["events"]))
        event, = [e for e in events if e["stage"] == "tool_dispatch"]
        record, = manifest["deliveries"]
        if mutation == "dispatch":
            event["call"]["arguments"]["selection"]["ids"][0] = 90
        elif mutation == "redirect":
            manifest["dispatches"][0]["record"]["display_ref"]["sha256"] = "1" * 64
        elif mutation in ("query", "bool_limit", "limit"):
            event["call"]["arguments"]["limit"] = {"query": 1, "bool_limit": True, "limit": 1001}[mutation]
        elif mutation in ("kind", "explicit_kind"):
            event["call"]["arguments"]["selection"]["kind"] = "node_ids" if mutation == "explicit_kind" else "cells"
        elif mutation == "round":
            record["round"] = 1
        elif mutation == "tool":
            event["call"]["tool_name"] = "knowledge_search"
        elif mutation == "position":
            record["dispatch_index"] = True
        elif mutation == "missing":
            manifest["deliveries"].clear()
        else:
            wire = json.loads(manifest["wires"][record["wire_sha256"]])
            if mutation == "mask":
                wire["data"]["validity"] = [False]
            elif mutation == "alias":
                wire["data"]["numeric_citation"]["alias"] = "N-ffffffffffffffff"
            elif mutation == "text":
                wire["data"]["numeric_citation"]["display"] += " 3 mm"
            altered = (json.dumps(dict(reversed(wire.items())), ensure_ascii=False)
                       if mutation == "order" else canonical_json_bytes(wire).decode())
            digest = hashlib.sha256(altered.encode()).hexdigest()
            manifest["wires"] = {digest: altered}
            record["wire_sha256"] = digest
            event["numeric_deliveries"] = [record]
        with pytest.raises(ValueError) as failed:
            verify(manifest, events)
        assert not isinstance(failed.value, numeric_delivery.NumericSourceError)

    # The outer artifact is bound into both the frozen pack and the trace.
    artifact = case.assets / turn["numeric_delivery_ref"]["path"]
    artifact.write_bytes(artifact.read_bytes() + b" ")
    with pytest.raises(ValueError):
        _trace(path)


@pytest.mark.parametrize("target", ["display", "tool", "numeric", "job", "frd"])
@pytest.mark.parametrize("missing", [True, False])
def test_missing_or_altered_numeric_sources_do_not_erase_the_original_dialogue(
        tmp_path, monkeypatch, target, missing):
    case = _case(tmp_path)
    path, turn = _ask(case, monkeypatch, _ScriptedToolProvider([_step(_field()), _final()]))
    entry, = _trace(path)["numeric_citations"].values()
    record = entry["record"]
    source = record["source"]
    receipt = source["source_result_ref"]["source_receipt_sha256"]
    original = case.assets / case.ev["id"]
    dep = {
        "display": case.assets / record["display_ref"]["path"],
        "tool": case.assets / source["tool_result_ref"]["path"],
        "numeric": case.assets / source["numeric_result_ref"]["path"],
        "job": original / "numeric" / receipt / "job.json",
        "frd": original / "data/model.frd",
    }[target]
    before = path.read_bytes()
    if missing:
        dep.unlink()
    else:
        dep.write_bytes(dep.read_bytes() + b" ")
    with pytest.raises(numeric_delivery.NumericSourceError) as failed:
        _trace(path)
    assert failed.value.availability == ("source_unavailable" if missing else "corrupt")
    assert ("파일이 없어" if missing else "원래 기록과 달라") in str(failed.value)
    assert str(tmp_path) not in str(failed.value)
    issues = discussions.discussion_issues(path)
    assert any("numeric_delivery_ref" in issue and str(failed.value) in issue for issue in issues)
    assert discussions.load_discussion(path)["turns"][-1]["reply"] == turn["reply"]
    assert path.read_bytes() == before


def test_verify_preserves_policy_and_user_interrupts_and_checks_one_source_per_dispatch(tmp_path, monkeypatch):
    from caelab.native import result_adapters
    from caelab.result_readers import ResultError

    case = _case(tmp_path)
    more = ToolCallV1("explain", "evidence.describe", {"section": "summary"})
    path, turn = _ask(case, monkeypatch, _ScriptedToolProvider([_step(_field()), _step(more), _final()]))
    doc = discussions.load_discussion(path)
    original = result_adapters.verify_archived_displacement
    calls = []

    def verify(*args, **kwargs):
        calls.append(args[2].ref.component)
        return original(*args, **kwargs)

    monkeypatch.setattr(result_adapters, "verify_archived_displacement", verify)
    trace = _trace(path)
    assert len(trace["numeric_delivery"]["deliveries"]) == 2 and calls == ["x"]
    with pytest.raises(RuntimeError, match="취소"):
        discussions.verified_turn_trace(doc, turn, case.assets, check_cancelled=lambda: True)

    for failure in (RuntimeError("stop"), TimeoutError("timeout"), ValueError("cancel"), FileNotFoundError("stop")):
        calls.clear()

        def check():
            if calls:
                raise failure

        with pytest.raises(type(failure)) as caught:
            discussions.verified_turn_trace(doc, turn, case.assets, check_cancelled=check)
        assert caught.value is failure and calls == ["x"]

    def deny(*args, **kwargs):
        raise ResultError("POLICY_DENIED", "operator not allowed", availability="corrupt")

    monkeypatch.setattr(result_adapters, "verify_archived_displacement", deny)
    with pytest.raises(ResultError) as denied:
        _trace(path)
    assert denied.value.code == "POLICY_DENIED"


def test_numeric_receipts_only_apply_to_native_calculix_frames(tmp_path):
    case = _case(tmp_path)
    role = build_role_read_policy("interpretation", ("result_summary",))
    assert numeric_delivery.enabled(case.ev, role)
    for wrong in ({"solver_id": "opencourant"}, {"solver_id": ""}, {"frame_index": True},
                  {"frame_index": None}, {"source_kind": "manual"}):
        assert not numeric_delivery.enabled({**case.ev, **wrong}, role)


@pytest.mark.parametrize("previous,current,include", [
    ("interpretation", "interpretation", True),
    ("next_test", "interpretation", True),  # this run has no solver log
    ("convergence", "interpretation", False),  # the earlier turn included the model
    ("interpretation", "theory", False),
])
def test_verify_only_eligible_history_and_keep_current_evidence(
        tmp_path, monkeypatch, previous, current, include):
    from caelab.native import result_adapters

    case = _case(tmp_path)
    provider = _ScriptedToolProvider([_step(_field()), _final(), _final()])
    monkeypatch.setattr(discussions, "pin_knowledge_index", lambda **kw: None)
    path, turn = _ask(case, monkeypatch, provider, template=previous)
    assert turn["status"] == "completed"
    assert _trace(path)["numeric_citations"]
    calls = []
    original = result_adapters.verify_archived_displacement

    def observe(*args, **kwargs):
        calls.append(args[2].ref.field_id)
        return original(*args, **kwargs)

    monkeypatch.setattr(result_adapters, "verify_archived_displacement", observe)
    doc = discussions.load_discussion(path)
    new = discussions.ask_discussion(
        path, "후속 질문", template_id=current, evidence_id=None if current == "theory" else case.ev["id"],
        expected_revision=doc["revision"],
    )
    assert new["turns"][-1]["status"] == "completed", new["turns"][-1]["error"]
    assert calls == (["DISP"] if include else [])
    prompt = "\n".join(message["content"] for message in provider.seen_messages[-1])
    assert ("측정값" in prompt) is include
    assert "후속 질문" in prompt
    assert (json.dumps(case.ev["summary_text"], ensure_ascii=False) in prompt) is (current != "theory")
    assert new["turns"][0]["reply"] == turn["reply"]
