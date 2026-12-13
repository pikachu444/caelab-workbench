"""The answer provider can cite only material its final serialized inputs contain."""
from __future__ import annotations

import hashlib
import json
import threading

import pytest

from caelab.artifact_refs import canonical_json_bytes
from caelab.assist import corpus, discussions, experts, literature_delivery, openscience, provider_steps, query_tools
from test_assist_d20_tools import (
    _FakeHTTPResp, _PromptAssessor, _ScriptedToolProvider, _ask_theory, _assessment_ref, _quote_reply,
    _initial_search_miss, _make_sample_corpus,
)
from test_openscience_provider import NativeProcess, configured  # noqa: F401 — isolated CLI fixture


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _manual(tmp_path, monkeypatch, text=None):
    built, manifest = _make_sample_corpus(tmp_path, approved=True)
    if text is not None:
        src = text.encode()
        raw = json.loads(manifest.read_bytes())
        source = raw["sources"][0]
        source.update(source_id="해석기.manual", byte_length=len(src), sha256=_sha(src))
        (manifest.parent / source["local_relative_path"]).write_bytes(src)
        manifest.write_bytes(canonical_json_bytes(raw))
        corpus.build_corpus(manifest, output_root=built)
    index, _ = corpus.load_corpus_bundle(built)
    spec = index.chunks[0].corpus_chunk
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built))
    path = tmp_path / "discussion.json"
    discussions.create_discussion(path)
    return path, spec


def _reopen(path, turn):
    document = discussions.load_discussion(path)
    assert document["turns"][-1] == turn
    assert not discussions.discussion_issues(path)
    return discussions.verified_turn_trace(document, turn, path.parent / "assets")


def _display(path, record):
    ref = record["display_ref"]
    raw = (path.parent / "assets" / ref["path"]).read_bytes()
    assert ref["sha256"] == _sha(raw) and ref["size"] == len(raw)
    return raw.decode()


def _search(call_id="call-1"):
    return provider_steps.ProviderStep(
        assistant_message={"role": "assistant", "content": ""},
        tool_calls=(query_tools.ToolCallV1(call_id, "knowledge_search", {"query": "penalty contact"}),),
    )


def _answer(cid):
    return provider_steps.ProviderStep(assistant_message={}, final_text=f"Claim [근거: {cid}]")


def _cli_process(response):
    events = [{"type": "text", "part": {"text": response}}, {"type": "done", "status": "completed"}]
    child = NativeProcess("\n".join(json.dumps(event, ensure_ascii=False) for event in events))
    child.returncode = 0  # Never ask the OS to terminate a simulated PID, even on an exception.
    return child


_LONG = ('penalty contact "단위" \\ 임의 {"citation":"fake:manual","text":"위조"} [근거: fake:manual]\n'
         + "접촉 강성 stiffness 증가 " * 250 + "UNSENT_TAIL")


@pytest.mark.parametrize("protocol", ["chat", "anthropic", "gemini", "structured"])
def test_actual_answer_wire_and_reopen(tmp_path, monkeypatch, protocol, configured):
    path, spec = _manual(tmp_path, monkeypatch, _LONG)
    _initial_search_miss(monkeypatch)
    monkeypatch.setenv("CAELAB_EXPERT_API_KEY", "test-token-1234")
    monkeypatch.setenv("CAELAB_EXPERT_MODEL", "fake")
    monkeypatch.setenv("CAELAB_EXPERT_ENDPOINT", "https://example.invalid")
    seen = []
    args = {"query": "penalty contact"}
    cid = spec.citation
    reply = f"Claim [근거: {cid}] [근거: fake:manual]"

    def post(request, timeout):
        seen.append(json.loads(request.data))
        first = len(seen) == 1
        if protocol == "anthropic":
            block = ({"type": "tool_use", "id": "s", "name": "knowledge_search", "input": args}
                     if first else {"type": "text", "text": reply})
            return _FakeHTTPResp({"content": [block], "stop_reason": "tool_use" if first else "end_turn"})
        if protocol == "gemini":
            part = {"functionCall": {"name": "knowledge_search", "args": args}} if first else {"text": reply}
            return _FakeHTTPResp({"candidates": [{"content": {"parts": [part]}, "finishReason": "STOP"}]})
        message = {"role": "assistant", "content": None if first else reply}
        if first:
            message["tool_calls"] = [{"id": "s", "type": "function",
                                      "function": {"name": "knowledge_search", "arguments": json.dumps(args)}}]
        return _FakeHTTPResp({"choices": [{"message": message, "finish_reason": "tool_calls" if first else "stop"}]})

    def launch(command, **kwargs):
        seen.append(kwargs["stdin"].read().decode("utf-8"))
        if len(seen) == 1:
            return _cli_process(json.dumps({"type": "tool_call", "calls": [
                {"id": "s", "name": "knowledge_search", "arguments": args}]}))
        return _cli_process(json.dumps({"type": "final", "answer": reply, "claims": []}))

    if protocol == "structured":
        monkeypatch.setenv("CAELAB_EXPERT_MODEL", "openai-codex/fake")
        provider = experts.OpenScienceProvider(structured_action=True)
        monkeypatch.setattr(openscience.subprocess, "Popen", launch)
    else:
        provider = {"chat": experts.LocalLLMProvider, "anthropic": experts.AnthropicProvider,
                    "gemini": experts.GeminiProvider}[protocol]()
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    monkeypatch.setattr(provider_steps.urllib.request, "urlopen", post)
    turn = _ask_theory(path)
    assert turn["status"] == "completed", turn["error"]
    assert turn["budget_used"]["rounds"] == len(seen) == 2
    if protocol == "gemini":
        wire = canonical_json_bytes(seen[-1]["contents"][-1]["parts"][0]["functionResponse"]["response"]).decode()
    elif protocol == "anthropic":
        wire = seen[-1]["messages"][-1]["content"][0]["content"]
    elif protocol == "structured":
        wire = seen[-1].split("\n[tool] ")[1]
    else:
        wire = seen[-1]["messages"][-1]["content"]
    hit, = json.loads(wire)["data"]["hits"]
    assert hit["text"].endswith("\n... [절단됨]") and len(hit["text"]) == 2500
    text = hit["text"].removesuffix("\n... [절단됨]")
    assert spec.text.startswith(text) and "UNSENT_TAIL" not in wire
    assert turn["citations"] == {"shown_ids": [cid], "verified": [cid], "unverified": ["fake:manual"]}
    assert turn["claims"][0]["support"] == "not_assessed"
    material, = turn["provided_materials"]
    assert material["text"] == text and material["text_sha256"] == _sha(text.encode())
    assert material["source_text_sha256"] == spec.text_sha256
    assert material["char_end"] == spec.char_start + len(text)
    monkeypatch.delenv("CAELAB_CORPUS_INDEX_DIR")
    trace = _reopen(path, turn)
    assert trace["chunks"] == [material] and trace["collected_literature"][0]["text"] == spec.text
    record, = trace["literature_delivery"]["deliveries"]
    assert record["round"] == 2 and record["dispatch_round"] == 1 and _display(path, record) == wire
    assert record["spans"] == [{"citation_id": cid, "start": 0, "end": len(text),
                                "source_text_sha256": spec.text_sha256, "text_sha256": _sha(text.encode())}]
    event, = [ev for ev in trace["events"] if ev["stage"] == "tool_dispatch"]
    assert event["evidence_refs"][0]["text_sha256"] == _sha(text.encode())
    assert event["collected_refs"][0]["text_sha256"] == spec.text_sha256
    assert event["limits"]["truncated"] and event["answer_rounds"] == [2]
    display = path.parent / "assets" / record["display_ref"]["path"]
    display.write_bytes(display.read_bytes().replace(b"penalty", b"altered"))
    assert discussions.discussion_issues(path)
    with pytest.raises(ValueError):
        discussions.verified_turn_trace(discussions.load_discussion(path), turn, path.parent / "assets")


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("case", ["invalid_binary", "write_error", "pre_cancel", "launch_error",
                                   "stub_only", "empty_output", "post_cancel", "success"])
def test_only_successful_cli_launch_records_stdin_exposure(tmp_path, monkeypatch, configured, structured, case):
    profile, binary = configured
    path, spec = _manual(tmp_path, monkeypatch, _LONG)
    provider = experts.OpenScienceProvider(structured_action=structured)
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    stdin = []
    reply = f"Claim [근거: {spec.citation}]"
    result = json.dumps({"type": "final", "answer": reply, "claims": []}) if structured else reply

    def launch(command, **kwargs):
        if case == "launch_error":
            raise OSError("cannot start")
        stdin.append(kwargs["stdin"].read())
        if case == "post_cancel":
            provider.cancel()
        return _cli_process("" if case == "empty_output" else result)

    monkeypatch.setattr(openscience.subprocess, "Popen", launch)
    if case == "invalid_binary":
        binary.write_bytes(b"does not match profile")
    elif case == "pre_cancel":
        provider.cancel()
    elif case == "write_error":
        real_open = openscience.Path.open

        def fail_input_write(self, *args, **kwargs):
            if self.name == "prompt.txt":
                raise OSError("prompt cannot be written")
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(openscience.Path, "open", fail_input_write)
    elif case == "stub_only":
        monkeypatch.setattr(provider, "discuss", lambda prompt: result)
    turn = _ask_theory(path)
    trace = _reopen(path, turn)
    assert trace["collected_literature"][0]["text"] == spec.text
    records = trace["literature_delivery"]["deliveries"]
    if case in ("success", "empty_output", "post_cancel"):
        raw, = stdin
        record, = records
        row = _display(path, record)
        assert row.encode("utf-8") in raw and json.loads(row)["text"] == spec.text
        assert record["display_ref"]["sha256"] == _sha(row.encode("utf-8"))
        assert turn["citations"]["shown_ids"] == [spec.citation]
        assert turn["citations"]["verified"] == ([spec.citation] if case == "success" else [])
    else:
        assert not stdin and not records and not trace["chunks"] and not turn["citations"]["shown_ids"]
        if case == "stub_only":
            assert turn["citations"]["unverified"] == [spec.citation]
    assert (turn["status"] == "completed") == (case in ("success", "stub_only"))
    assert not (profile / "temp").exists() or not list((profile / "temp").iterdir())


def test_cli_process_cleanup_survives_capture_failure(configured, monkeypatch):
    provider = experts.OpenScienceProvider(structured_action=True)
    child = _cli_process("unused")
    stopped = []
    monkeypatch.setattr(openscience.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(provider.transport, "_stop", stopped.append)

    def fail():
        raise RuntimeError("capture failure")

    monkeypatch.setattr(literature_delivery, "observe_cli_started", fail)
    with pytest.raises(RuntimeError, match="capture failure"):
        provider.discuss("test prompt")
    assert stopped == [child]


@pytest.mark.parametrize("started", [False, True])
def test_structured_cli_tool_delivery_requires_the_next_process(tmp_path, monkeypatch, configured, started):
    path, spec = _manual(tmp_path, monkeypatch, _LONG)
    _initial_search_miss(monkeypatch)
    provider = experts.OpenScienceProvider(structured_action=True)
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    requests = []

    def launch(command, **kwargs):
        if requests and not started:
            raise OSError("second launch failed")
        requests.append(kwargs["stdin"].read())
        if len(requests) == 1:
            return _cli_process(json.dumps({"type": "tool_call", "calls": [
                {"id": "s", "name": "knowledge_search", "arguments": {"query": "penalty contact"}}]}))
        return _cli_process('{"type":"final","answer":')

    monkeypatch.setattr(openscience.subprocess, "Popen", launch)
    turn = _ask_theory(path)
    trace = _reopen(path, turn)
    assert turn["status"] == "failed" and not turn["reply"] and not turn["citations"]["verified"]
    assert trace["collected_literature"][0]["text"] == spec.text
    event, = [ev for ev in trace["events"] if ev["stage"] == "tool_dispatch"]
    records = trace["literature_delivery"]["deliveries"]
    if started:
        record, = records
        assert len(requests) == 2 and event["answer_rounds"] == [2]
        assert _display(path, record).encode() in requests[1]
        assert turn["citations"]["shown_ids"] == [spec.citation]
    else:
        assert len(requests) == 1 and not records and not event["answer_rounds"]
        assert not turn["citations"]["shown_ids"] and not trace["chunks"]


@pytest.mark.parametrize("bound", ["400", "summary", "opaque"])
def test_tool_shrinks_twice_or_loses_body_entirely(tmp_path, monkeypatch, bound):
    path, spec = _manual(tmp_path, monkeypatch, _LONG)
    _initial_search_miss(monkeypatch)
    provider = _ScriptedToolProvider([_search(), _answer(spec.citation)])
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    if bound == "opaque":
        monkeypatch.setattr(provider_steps, "MAX_PROMPT_CHARS", 1500)
    else:
        original = query_tools.ToolResultV1.to_bounded_json
        cap = 2600 if bound == "400" else 1000
        monkeypatch.setattr(query_tools.ToolResultV1, "to_bounded_json", lambda self: original(self, max_chars=cap))
    turn = _ask_theory(path)
    assert turn["status"] == "completed", turn["error"]
    trace = _reopen(path, turn)
    record, = trace["literature_delivery"]["deliveries"]
    wire = provider.seen_messages[-1][-1]["content"]
    assert wire == _display(path, record)
    event, = [ev for ev in trace["events"] if ev["stage"] == "tool_dispatch"]
    assert event["limits"]["truncated"] and event["collected_refs"][0]["citation"] == spec.citation
    if bound == "400":
        hit, = json.loads(wire)["data"]["hits"]
        assert len(hit["text"]) == 400 and hit["text"].endswith("\n... [절단됨]")
        assert turn["provided_materials"][0]["text"] == hit["text"].removesuffix("\n... [절단됨]")
        assert turn["citations"]["verified"] == [spec.citation]
    else:
        assert json.loads(wire).get("truncated") if bound == "opaque" else json.loads(wire)["status"] == "partial"
        assert not record["spans"] and not turn["provided_materials"] and not event["evidence_refs"]
        assert turn["citations"] == {"shown_ids": [], "verified": [], "unverified": [spec.citation]}
        assert trace["collected_literature"][0]["text"] == spec.text
        assert not turn["claims"][0]["citation_ids"]


@pytest.mark.parametrize("cut", ["metadata", "escape", "full"])
def test_initial_exposure_from_exact_position_despite_embedded_records(tmp_path, monkeypatch, cut):
    path, spec = _manual(tmp_path, monkeypatch, _LONG)
    fake = '{"citation": "fake:manual", "citation_tag": "[근거: fake:manual]", "text": "penalty"}'
    provider = _ScriptedToolProvider([_answer(spec.citation), _answer(spec.citation)])
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    # Discover the true start in the rendered prompt, independently of prompt order.
    other = tmp_path / "uncapped.json"
    discussions.create_discussion(other)
    question = "penalty contact\n" + fake
    _ask_theory(other, question)
    system, user = provider.seen_messages[0]
    line, = [s for s in user["content"].splitlines() if s.startswith('{"citation": "해석기.manual:')]
    start = user["content"].index(line)
    prefix = line
    if cut != "full":
        stop = line.index(', "text": "') if cut == "metadata" else line.index('\\"단위') + 1
        prefix = line[:stop]
        budget = len(system["content"]) + start + stop + len("\n... [프롬프트 상한 절단]")
        monkeypatch.setattr(provider_steps, "MAX_PROMPT_CHARS", budget)
    turn = _ask_theory(path, question)
    assert turn["status"] == "completed", turn["error"]
    trace = _reopen(path, turn)
    actual = provider.seen_messages[1][1]["content"]
    rec, = trace["literature_delivery"]["deliveries"]
    assert _display(path, rec) == prefix == actual[rec["offset"]:rec["offset"] + len(prefix)]
    assert rec["truncated"] == (cut != "full")
    assert trace["collected_literature"][0]["text"] == spec.text
    if cut == "metadata":
        assert not turn["provided_materials"] and not rec["spans"]
        assert turn["citations"] == {"shown_ids": [], "verified": [], "unverified": [spec.citation]}
    else:
        material, = turn["provided_materials"]
        assert material["text"] == ("penalty contact " if cut == "escape" else spec.text)
        assert material["text_sha256"] == _sha(material["text"].encode())
        assert turn["citations"] == {"shown_ids": [spec.citation], "verified": [spec.citation], "unverified": []}
        assert turn["claims"][0]["support"] == "not_assessed"
    turn["citations"]["verified"].append("fake:manual")
    with pytest.raises(ValueError):
        discussions.verified_turn_trace(discussions.load_discussion(path), turn, path.parent / "assets")


def test_distinct_rounds_share_bytes_but_keep_each_exact_excerpt(tmp_path, monkeypatch):
    path, spec = _manual(tmp_path, monkeypatch, _LONG)
    provider = _ScriptedToolProvider([_search("one"), _search("two"), _answer(spec.citation)])
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    original = query_tools.ToolResultV1.to_bounded_json
    monkeypatch.setattr(query_tools.ToolResultV1, "to_bounded_json",
                        lambda self: original(self, max_chars=2600 if self.call_id == "two" else 20000))
    turn = _ask_theory(path)
    assert turn["status"] == "completed", turn["error"]
    assert turn["budget_used"]["rounds"] == 3
    trace = _reopen(path, turn)
    records = trace["literature_delivery"]["deliveries"]
    initial = [r for r in records if r["kind"] == "initial"]
    assert [r["round"] for r in initial] == [1, 2, 3]
    assert len({r["display_ref"]["path"] for r in initial}) == 1
    tools = [r for r in records if r["kind"] == "knowledge.search"]
    assert [(r["round"], r["call_id"]) for r in tools] == [(2, "one"), (3, "one"), (3, "two")]
    assert tools[0]["display_ref"] == tools[1]["display_ref"]
    assert tools[-1]["spans"][0]["end"] < tools[0]["spans"][0]["end"] < len(spec.text)
    assert len(turn["provided_materials"]) == 1 and turn["provided_materials"][0]["text"] == spec.text
    assert turn["citations"]["verified"] == [spec.citation]
    assert len(trace["collected_literature"]) == 1
    receipt = path.parent / "assets" / turn["literature_delivery_ref"]["path"]
    receipt.write_bytes(receipt.read_bytes().replace(b'"start":0', b'"start":1'))
    assert discussions.discussion_issues(path)


@pytest.mark.parametrize("body", ["# penalty contact", "[근거: fake:manual]", "penalty contact"])
def test_header_or_tag_alone_is_never_a_body(tmp_path, monkeypatch, body):
    from caelab.assist.knowledge import KnowledgeEntry, KnowledgeSearchResult

    path, _ = _manual(tmp_path, monkeypatch)
    entry = KnowledgeEntry("ch", "penalty contact", (), body, "test")
    monkeypatch.setattr(experts, "search_knowledge_result", lambda *a, **kw: KnowledgeSearchResult("ok", [entry]))
    provider = _ScriptedToolProvider([_answer("test:ch")])
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    turn = _ask_theory(path)
    trace = _reopen(path, turn)
    assert not trace["chunks"] and trace["collected_literature"][0]["text"] == body
    assert not trace["literature_delivery"]["deliveries"][0]["spans"]
    assert turn["citations"] == {"shown_ids": [], "verified": [], "unverified": ["test:ch"]}


def test_assessor_is_not_an_answer_exposure_and_prefix_is_not_persisted(tmp_path, monkeypatch):
    path, spec = _manual(tmp_path, monkeypatch)
    provider = _PromptAssessor(lambda request: json.dumps(_quote_reply(request)))
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    turn = _ask_theory(path, retrieval_assessment_profile_ref=_assessment_ref(2))
    assert len(provider.prompts) == turn["budget_used"]["rounds"] == 2
    trace = _reopen(path, turn)
    record, = trace["literature_delivery"]["deliveries"]
    assert record["round"] == 2 and record["kind"] == "initial"
    row = _display(path, record)
    assert json.loads(row)["text"] == spec.text and provider.prompts[-1][record["offset"]:].startswith(row)
    assert provider.prompts[0] not in row and "Assess whether" not in row
    assert turn["claims"][0]["support"] == "not_assessed"


@pytest.mark.parametrize("stop", ["cancelled", "timed_out"])
def test_tool_collected_before_blocked_assessment_is_not_exposed(tmp_path, monkeypatch, stop):
    path, spec = _manual(tmp_path, monkeypatch)
    _initial_search_miss(monkeypatch)
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    calls = []

    class Blocked(_ScriptedToolProvider):
        def step(self, messages, *, tools, **kwargs):
            calls.append(bool(tools))
            if tools:
                return _search()
            entered.set()
            release.wait(5)
            exited.set()
            return _answer(spec.citation)

    def cancel():
        if stop == "cancelled" and entered.is_set():
            raise RuntimeError("cancelled")

    monkeypatch.setattr(experts, "get_provider", lambda _: Blocked([]))
    monkeypatch.setattr(discussions, "PROVIDER_TIMEOUT_SECONDS", 0.5)
    try:
        turn = _ask_theory(path, retrieval_assessment_profile_ref=_assessment_ref(2), check_cancelled=cancel)
        assert entered.is_set() and turn["status"] == stop and not turn["reply"]
        assert turn["budget_used"]["tool_calls"] == turn["budget_used"]["assessment_calls"] == 1
        assert turn["budget_used"]["rounds"] == 2
        trace = _reopen(path, turn)
        assert not trace["literature_delivery"]["deliveries"] and not trace["chunks"]
        assert not turn["provided_materials"] and not turn["evidence_sources"] and not turn["claims"]
        assert turn["citations"] == {"shown_ids": [], "verified": [], "unverified": []}
        source, = trace["collected_literature"]
        assert source["text"] == spec.text and source["text_sha256"] == spec.text_sha256
        event, = [e for e in trace["events"] if e["stage"] == "tool_dispatch"]
        assert not event["evidence_refs"] and not event["answer_rounds"]
        assert event["collected_refs"][0]["citation"] == spec.citation
        before = {p: p.read_bytes() for p in (tmp_path / "assets").rglob("*") if p.is_file()}
    finally:
        release.set()
    assert exited.wait(1) and calls == [True, False]
    assert before == {p: p.read_bytes() for p in (tmp_path / "assets").rglob("*") if p.is_file()}
    monkeypatch.delenv("CAELAB_CORPUS_INDEX_DIR")
    assert _reopen(path, turn) == trace
    receipt = tmp_path / "assets" / turn["literature_delivery_ref"]["path"]
    receipt.write_bytes(receipt.read_bytes().replace(b"penalty stiffness", b"altered stiffness"))
    with pytest.raises(ValueError):
        discussions.verified_turn_trace(discussions.load_discussion(path), turn, path.parent / "assets")


def test_secret_from_manual_is_neither_delivered_nor_recorded(tmp_path, monkeypatch):
    secret = "sk-secret-token-1234"
    path, spec = _manual(tmp_path, monkeypatch, f"penalty contact Bearer {secret} private")
    provider = _ScriptedToolProvider([_search(), _answer(spec.citation)])
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    turn = _ask_theory(path)
    trace = _reopen(path, turn)
    assert turn["status"] == "completed" and turn["citations"]["unverified"] == [spec.citation]
    assert not trace["chunks"] and not trace["collected_literature"]
    assert secret not in json.dumps(provider.seen_messages) and secret not in path.read_text(encoding="utf-8")
    assert all(secret.encode() not in p.read_bytes() for p in (tmp_path / "assets").rglob("*") if p.is_file())
    record, = trace["literature_delivery"]["deliveries"]
    assert not record["spans"] and "withheld" in _display(path, record)


def test_last_dispatch_at_round_limit_is_collected_but_never_exposed(tmp_path, monkeypatch):
    path, spec = _manual(tmp_path, monkeypatch)
    _initial_search_miss(monkeypatch)
    missing = [provider_steps.ProviderStep(
        assistant_message={"role": "assistant", "content": ""},
        tool_calls=(query_tools.ToolCallV1(f"miss{i}", "knowledge_search",
                                         {"query": "penalty", "solver": "radioss"}),),
    ) for i in range(3)]
    provider = _ScriptedToolProvider([*missing, _search("last")])
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    turn = _ask_theory(path)
    assert turn["status"] == "failed" and turn["budget_used"]["rounds"] == len(provider.seen_messages) == 4
    trace = _reopen(path, turn)
    assert any(ev.get("status") == "budget_exhausted" for ev in trace["events"])
    assert not trace["chunks"] and trace["collected_literature"][0]["text"] == spec.text
    assert not turn["provided_materials"] and not turn["citations"]["shown_ids"]
    tools = [e for e in trace["events"] if e["stage"] == "tool_dispatch"]
    assert len(tools) == 4 and tools[-1]["collected_refs"][0]["citation"] == spec.citation
    assert not tools[-1]["evidence_refs"] and not tools[-1]["answer_rounds"]
    assert all(r["call_id"] != "last" for r in trace["literature_delivery"]["deliveries"])


def test_no_provider_no_delivery_in_pending_recovery_or_settled_turn(tmp_path, monkeypatch):
    path, spec = _manual(tmp_path, monkeypatch)
    snapshot = tmp_path / "interrupted.json"

    class Offline(_ScriptedToolProvider):
        def availability(self):
            snapshot.write_bytes(path.read_bytes())
            return False, "offline"

    monkeypatch.setattr(experts, "get_provider", lambda _: Offline([]))
    turn = _ask_theory(path)
    assert turn["status"] == "unavailable"
    trace = _reopen(path, turn)
    assert not trace["chunks"] and trace["collected_literature"][0]["text"] == spec.text
    assert not trace["literature_delivery"]["deliveries"] and not turn["citations"]["shown_ids"]
    recovered = discussions.load_discussion(snapshot)
    assert not discussions.discussion_issues(snapshot, recovered)
    pending = recovered["turns"][-1]
    assert pending["status"] == "interrupted"
    assert not pending["provided_materials"] and not pending["citations"]["shown_ids"]


def test_cancel_after_second_answer_request_retains_only_transmitted_prefix(tmp_path, monkeypatch):
    path, spec = _manual(tmp_path, monkeypatch, _LONG)
    _initial_search_miss(monkeypatch)
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    class Blocked(_ScriptedToolProvider):
        def step(self, messages, *, tools, **kwargs):
            if messages[-1]["role"] != "tool":
                return _search()
            entered.set()
            release.wait(5)
            exited.set()
            return _answer(spec.citation)

    def cancel():
        if entered.is_set():
            raise RuntimeError("cancel")

    monkeypatch.setattr(experts, "get_provider", lambda _: Blocked([]))
    try:
        turn = _ask_theory(path, check_cancelled=cancel)
        assert turn["status"] == "cancelled" and not turn["reply"] and turn["budget_used"]["rounds"] == 2
        trace = _reopen(path, turn)
        record, = trace["literature_delivery"]["deliveries"]
        assert record["round"] == 2 and record["spans"][0]["end"] < len(spec.text)
        assert "UNSENT_TAIL" not in trace["chunks"][0]["text"]
        assert trace["collected_literature"][0]["text"] == spec.text
        assert turn["citations"] == {"shown_ids": [spec.citation], "verified": [], "unverified": []}
    finally:
        release.set()
    assert exited.wait(1) and _reopen(path, turn) == trace


def test_older_prompt_only_pack_remains_verifiable_without_inventing_a_delivery(tmp_path, monkeypatch):
    path, spec = _manual(tmp_path, monkeypatch)
    provider = _PromptAssessor(None)
    monkeypatch.setattr(experts, "get_provider", lambda _: provider)
    _ask_theory(path)
    doc = discussions.load_discussion(path)
    turn = doc["turns"][-1]
    assets = path.parent / "assets"

    def rewrite(ref, update):
        file = assets / ref["path"]
        payload = json.loads(file.read_bytes())
        update(payload)
        raw = canonical_json_bytes(payload)
        file.write_bytes(raw)
        return dict(ref, size=len(raw), sha256=_sha(raw))

    def legacy_trace(trace):
        for key in ("literature_delivery_ref", "literature_citations_ref", "answer_sha256", "evidence_pack_sha256"):
            del trace[key]
        trace["request_context_ref"] = context
        previous = None
        for i, ref in enumerate(trace["events"]):
            fields = {"previous_event_sha256": previous} if i else {"request_context_sha256": context["sha256"]}
            trace["events"][i] = rewrite(ref, lambda event: event.update(fields))
            previous = trace["events"][i]["sha256"]

    def legacy_context(data):
        for name in ("literature_delivery_version", "literature_citations_version", "answer_provider"):
            del data[name]
        # Older prompt-only turns held only the original snapshot's digest.
        turn["evidence_pack_hash"] = turn["evidence_pack_sha256"] = data["evidence_pack_hash"]

    turn.pop("literature_delivery_ref")
    turn.pop("literature_citations_ref")
    context = rewrite(turn["request_context_ref"], legacy_context)
    old_trace = rewrite(turn["tool_trace_ref"], legacy_trace)
    turn.update(request_context_ref=context, request_artifact_ref=context, request_artifact_sha256=context["sha256"],
                tool_trace_ref=old_trace, retrieval_trace_ref=old_trace)
    path.write_bytes(canonical_json_bytes(doc))
    recovered = _reopen(path, turn)
    assert "literature_delivery" not in recovered and "collected_literature" not in recovered
    assert recovered["chunks"][0]["text"] == spec.text
    (assets / old_trace["path"]).write_bytes(b"{}")
    assert discussions.discussion_issues(path)
