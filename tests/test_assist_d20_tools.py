"""Tests for D20 live AI tool-calling, multi-provider adapters, probes, profiles, and ExpertWindow UI."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from caelab.artifact_refs import canonical_json_bytes
from caelab.assist import corpus, discussions, experts, provider_steps, query_tools
from caelab.assist.contracts import ROLE_POLICY_V2_ID, build_role_read_policy
from caelab.jobs import JobManager
from caelab.native import operations
from caelab.native.evidence import capture_run_evidence, import_file_evidence
from caelab.native.run_store import NativeRun, RunStore, utc_now
from caelab.workbench import Workbench


# ------------------------------------------------------------------ Helpers
def _make_sample_corpus(tmp_path: Path, *, approved=False) -> tuple[Path, Path]:
    src = tmp_path / "corpus_src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "LICENSE").write_bytes(b"Synthetic test license")
    manual_text = (
        "# Penalty Contact Convergence\n"
        "In nonlinear structural contact analysis, excessive penalty stiffness causes contact chatter\n"
        "and slow Newton-Raphson convergence. Reducing *CONTACT PAIR stiffness or adding small stabilization\n"
        "helps stabilize tangent stiffness during sliding.\n"
    ).encode("utf-8")
    (src / "calculix_contact.md").write_bytes(manual_text)
    manifest = {
        "schema_version": 1,
        "corpus_id": "d20-test-corpus",
        "revision": "2026.12-test",
        "sources": [
            {
                "source_id": "calculix-contact",
                "source_kind": "solver_manual",
                "title": "CalculiX Contact Manual",
                "edition": "2.22",
                "commit": None,
                "uri": "https://example.invalid/ccx/2.22",
                "local_relative_path": "calculix_contact.md",
                "sha256": hashlib.sha256(manual_text).hexdigest(),
                "byte_length": len(manual_text),
                "license": {
                    "id": "GPL-2.0-or-later",
                    "source_uri": "https://example.invalid/license",
                    "redistribution": "allowed",
                },
                "solver_scope": ["calculix"],
                "parser": {"id": "markdown-line-v1", "version": "1.0"},
                "extraction_quality": "verified",
            }
        ],
    }
    if approved:
        manifest["sources"][0]["review_status"] = "approved"
    manifest_path = src / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    built = tmp_path / "corpus_idx"
    corpus.build_corpus(manifest_path, output_root=built)
    return built, manifest_path


def _vtu_bytes() -> bytes:
    xml = (
        '<VTKFile type="UnstructuredGrid" byte_order="LittleEndian">'
        '<UnstructuredGrid><Piece NumberOfPoints="4" NumberOfCells="1">'
        '<Points><DataArray type="Float64" NumberOfComponents="3">0 0 0 1 0 0 0 1 0 0 0 1</DataArray></Points>'
        '<Cells><DataArray type="Int64" Name="connectivity">0 1 2 3</DataArray>'
        '<DataArray type="Int64" Name="offsets">4</DataArray>'
        '<DataArray type="UInt8" Name="types">10</DataArray></Cells>'
        '<PointData>'
        '<DataArray type="Int64" Name="NativeNodeId">81 82 83 84</DataArray>'
        '<DataArray type="Float64" Name="DISP" NumberOfComponents="3" '
        'ComponentName0="D1" ComponentName1="D2" ComponentName2="D3">3 4 0 0 0 2 0 2 0 2 0 0</DataArray>'
        '<DataArray type="Int64" Name="Coverage_DISP">1 1 1 1</DataArray>'
        '</PointData>'
        '<CellData><DataArray type="Int64" Name="NativeElementId">12</DataArray></CellData>'
        '</Piece></UnstructuredGrid></VTKFile>'
    )
    return xml.encode("utf-8")


class _FakeHTTPResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_http_transport_keeps_the_deadline_even_on_coarse_clocks(monkeypatch):
    now = 470.007  # (now + 60) - now rounds up on an unchanged tick.
    monkeypatch.setattr(provider_steps.time, "monotonic", lambda: now)
    timeouts = []

    def post(seconds):
        def respond(req, timeout):
            timeouts.append(timeout)
            return _FakeHTTPResp({})

        return provider_steps._http_post_json(
            "http://localhost.invalid/v1", {}, headers={}, deadline=now + seconds,
            transport_urlopen=respond,
        )

    post(60.0)
    post(0.125)
    with pytest.raises(TimeoutError):
        post(0.0)
    assert timeouts == [60.0, 0.125]


class _ScriptedToolProvider(experts.ExpertProvider):
    id = "scripted_native"
    name = "스크립티드 도구 공급자"

    def __init__(self, steps: list[provider_steps.ProviderStep], *, model: str = "mock-native-1") -> None:
        self._steps = list(steps)
        self.model = model
        self.seen_messages: list[list[dict]] = []
        self.seen_tools: list[list[dict]] = []

    def availability(self) -> tuple[bool, str]:
        return True, "ok"

    def capabilities(self) -> provider_steps.ProviderCapabilities:
        return provider_steps.ProviderCapabilities(
            provider_id=self.id,
            model_id=self.model,
            transport_mode="native_tools",
            supported_tool_schema_version=query_tools.TOOL_SCHEMA_VERSION,
            max_context=128000,
            configured=True,
            probe_status="not_run",
            verification_level="contract-verified",
        )

    def step(self, messages, *, tools, deadline=None, cancel=None):
        self.seen_messages.append([dict(m) for m in messages])
        self.seen_tools.append([dict(t) for t in tools])
        if not self._steps:
            return provider_steps.ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error="no more scripted steps",
            )
        return self._steps.pop(0)


# ------------------------------------------------------------------ Tool Contracts & Dispatch
def test_tool_call_aliases_validation_and_size_bounds():
    assert query_tools.normalize_tool_name("knowledge_search") == "knowledge.search"
    assert query_tools.normalize_tool_name("evidence.describe") == "evidence.describe"
    assert query_tools.normalize_tool_name("evidence_query_field") == "evidence.query_field"

    with pytest.raises(ValueError):
        query_tools.ToolCallV1.from_wire(call_id="c1", name="knowledge_search", raw_arguments='{"limit": NaN}')
    with pytest.raises(ValueError):
        query_tools.ToolCallV1.from_wire(call_id="c1", name="knowledge_search", raw_arguments='{"a":1,"a":2}')

    big = "X" * 35_000
    res = query_tools.ToolResultV1(
        call_id="c1",
        status="ok",
        data={"excerpt": big},
        error=None,
        evidence_refs=[],
        provenance={"request_context_hash": "a" * 64, "corpus_revision": None, "source_hashes": {},
                    "run_id": None, "frame_index": None, "units": {}, "basis": None, "measure": None},
        limits={"truncated": False, "valid_count": None, "total_count": None},
        elapsed_ms=1.0,
    )
    bounded, was_cut = res.to_bounded_json()
    assert was_cut is True
    assert len(bounded) <= query_tools.MAX_RESULT_CHARS


def test_role_policy_denies_forbidden_tools_with_zero_reads(tmp_path):
    theory_policy = build_role_read_policy("theory", ("knowledge",), policy_id=ROLE_POLICY_V2_ID)
    evidence = import_file_evidence(tmp_path / "assets", files={}, solver_id="calculix")
    dispatcher = query_tools.QueryToolDispatcher(
        question_scope="theory",
        role_policy=theory_policy,
        request_context_hash="a" * 64,
        evidence=evidence,
    )
    assert [d["function"]["name"] for d in dispatcher.available_tool_declarations()] == ["knowledge_search"]

    res_desc = dispatcher.dispatch(query_tools.ToolCallV1("c1", "evidence_describe", {"section": "overview"}))
    res_field = dispatcher.dispatch(query_tools.ToolCallV1("c2", "evidence.query_field", {"dataset_id": "x", "field_id": "DISP"}))
    assert res_desc.status == "error" and res_desc.error["code"] == "POLICY_DENIED"
    assert res_desc.error["retryable"] is False and res_desc.data is None and res_desc.evidence_refs == []
    assert res_field.status == "error" and res_field.error["code"] == "POLICY_DENIED"

    interp_policy = build_role_read_policy("interpretation", ("result_summary", "knowledge"), policy_id=ROLE_POLICY_V2_ID)
    interp_disp = query_tools.QueryToolDispatcher(
        question_scope="case_analysis",
        role_policy=interp_policy,
        request_context_hash="b" * 64,
        evidence=evidence,
    )
    denied_model = interp_disp.dispatch(query_tools.ToolCallV1("c3", "evidence.describe", {"section": "model"}))
    assert denied_model.status == "error" and denied_model.error["code"] == "POLICY_DENIED"


def test_query_field_rejects_manual_and_reads_real_runstore_vtu(tmp_path):
    manual_dir = tmp_path / "manual"
    manual_dir.mkdir()
    inp = manual_dir / "model.inp"
    inp.write_text("** input\n", encoding="utf-8")
    manual_ev = import_file_evidence(tmp_path / "assets_m", files={"input": inp}, solver_id="calculix")
    full_policy = build_role_read_policy("convergence", ("model_summary", "result_summary", "solver_log", "knowledge"), policy_id=ROLE_POLICY_V2_ID)
    m_disp = query_tools.QueryToolDispatcher(
        question_scope="case_analysis",
        role_policy=full_policy,
        request_context_hash="c" * 64,
        evidence=manual_ev,
    )
    m_res = m_disp.dispatch(query_tools.ToolCallV1("c1", "evidence_query_field", {"dataset_id": "VTU-1", "field_id": "DISP"}))
    assert m_res.status == "error" and m_res.error["code"] == "UNSUPPORTED_CAPABILITY"

    # Real RunStore + VTU-1 conversion
    from caelab.native.results import collect_results
    from test_native_results import _field, _geometry

    store = RunStore(tmp_path / "store")
    run_id = "1" * 32
    workdir = store.root / run_id
    (workdir / "results").mkdir(parents=True)
    nodes = (81, 10, 90, 25)
    frd = _geometry(ids=nodes, connectivity=nodes) + _field([(node, [3, 4, 0]) for node in nodes])
    (workdir / "model.frd").write_text(frd + " 9999\n", encoding="ascii")
    result = collect_results(workdir)
    selected = result["frames"][0]["vtu_file"]
    artifacts = {name: hashlib.sha256((workdir / name).read_bytes()).hexdigest()
                 for name in ("model.frd", *result["exchange_files"])}
    (workdir / "model.inp").write_text("** test", encoding="utf-8")
    revision = hashlib.sha256((workdir / "model.inp").read_bytes()).hexdigest()
    deck = {"execution_path": "model.inp", "execution_sha256": revision, "original_sha256": revision}
    run = NativeRun(
        id=run_id,
        node_id="node-1",
        workdir=workdir,
        solver_id="calculix",
        state="completed",
        parse_state="readable",
        input_path=str(workdir / "model.inp"),
        input_revision=revision,
        units={"length": "mm", "force": "N"},
        unit_source="declared",
        snapshot={"artifacts": artifacts, "files": [deck], "input_revision": revision},
        result=result,
        finished_at=utc_now(),
        returncode=0,
    )
    store.write(run)

    mgr = JobManager()
    try:
        plan = operations.plan_conversion(store, run_id, "VTU-1", frame_ids=[selected])
        submitted = operations.submit_conversion(mgr, store, plan)
        deadline = time.monotonic() + 10.0
        receipt = submitted
        while receipt["state"] not in operations.TERMINAL_OPERATIONS and time.monotonic() < deadline:
            receipt = operations.operation_snapshot(mgr, store, run_id, receipt["id"])
            time.sleep(0.02)
        assert receipt["state"] == "completed", receipt.get("error")
    finally:
        assert mgr.close(timeout=10)

    ev = capture_run_evidence(run, store.root / "discussions/t1/assets", frame_index=0)
    r_disp = query_tools.QueryToolDispatcher(
        question_scope="case_analysis",
        role_policy=full_policy,
        request_context_hash="d" * 64,
        evidence=ev,
        asset_root=store.root / "discussions/t1/assets",
    )
    desc = r_disp.dispatch(query_tools.ToolCallV1("d1", "evidence_describe", {"section": "datasets"}))
    assert desc.status == "ok" and desc.data["derived_datasets"]
    q_res = r_disp.dispatch(
        query_tools.ToolCallV1(
            "d2",
            "evidence_query_field",
            {"dataset_id": "VTU-1", "field_id": "DISP", "component": "x", "selection": {"ids": [81]}},
        )
    )
    assert q_res.status == "ok"
    assert q_res.data["values"] == [3.0]
    assert q_res.data["entity_ids"] == [81]
    assert q_res.data["units"] == {"symbol": "mm", "dimension": "length"}
    assert q_res.provenance["run_id"] == run_id
    assert q_res.evidence_refs[0]["kind"] == "result_ref"


# ------------------------------------------------------------------ Providers, HTTP Adapters, Probe & Multi-step Grounding
def test_provider_adapters_secrets_and_two_post_probe(monkeypatch):
    monkeypatch.setenv("CAELAB_EXPERT_API_KEY", "secret-openai-token")
    captured: list[tuple[str, dict, dict]] = []

    def fake_urlopen_openai(req, timeout=30.0):
        body = json.loads(req.data.decode("utf-8"))
        headers = {k.lower(): v for k, v in req.header_items()}
        captured.append((req.full_url, headers, body))
        if len(captured) == 1:
            return _FakeHTTPResp({
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "evidence_describe", "arguments": '{"section": "overview"}'},
                        }],
                    },
                }],
            })
        return _FakeHTTPResp({
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "Synthetic probe passed cleanly."},
            }],
        })

    # Configured alone does NOT pass probe!
    experts.configure_provider_runtime(provider_id="openai", endpoint="https://api.openai.com/v1", model="gpt-4o-mini", api_key="secret-openai-token")
    provider = experts.get_provider("openai")
    assert provider.availability()[0] is True
    caps_before = provider.capabilities()
    assert caps_before.configured is True
    assert caps_before.probe_status == "not_run"
    assert caps_before.verification_level == "contract-verified"
    assert "secret-openai-token" not in json.dumps(caps_before.to_dict())

    monkeypatch.setattr(provider, "_adapter", lambda: provider_steps.ChatToolsAdapter(
        endpoint=provider.endpoint, model=provider.model, api_key=provider.api_key, urlopen=fake_urlopen_openai,
    ))
    caps_after = provider_steps.probe_provider_tools(provider)
    assert len(captured) == 2
    assert caps_after.probe_status == "passed"
    assert caps_after.verification_level == "live-provider-verified"
    assert captured[0][1]["authorization"] == "Bearer secret-openai-token"

    # Changing model invalidates probe fingerprint!
    monkeypatch.setenv("CAELAB_EXPERT_MODEL", "gpt-4o")
    changed_caps = experts.get_provider("openai").capabilities()
    assert changed_caps.probe_status == "not_run"

    # Local LLM allows empty API key
    experts.configure_provider_runtime(provider_id="local_llm", endpoint="http://127.0.0.1:11434/v1", model="llama3.1", api_key="")
    local_p = experts.get_provider("local_llm")
    assert local_p.availability()[0] is True

    # Anthropic adapter uses x-api-key + tool_use/tool_result
    anth_calls: list[dict] = []
    def fake_anth_urlopen(req, timeout=30.0):
        body = json.loads(req.data.decode("utf-8"))
        headers = {k.lower(): v for k, v in req.header_items()}
        anth_calls.append({"headers": headers, "body": body})
        return _FakeHTTPResp({
            "content": [{"type": "tool_use", "id": "tu_1", "name": "knowledge_search", "input": {"query": "contact"}}],
            "stop_reason": "tool_use",
        })
    anth = provider_steps.AnthropicMessagesAdapter(model="claude-sonnet-4-20250514", api_key="sk-ant-test", urlopen=fake_anth_urlopen)
    a_step = anth.step([{"role": "user", "content": "hi"}], tools=query_tools.TOOL_DECLARATIONS_V1[:1])
    assert anth_calls[0]["headers"]["x-api-key"] == "sk-ant-test"
    assert a_step.tool_calls[0].canonical_name == "knowledge.search"

    # Gemini adapter passes key via header (NOT query string) and emits distinct multi-round IDs
    gem_calls: list[dict] = []
    def fake_gem_urlopen(req, timeout=30.0):
        headers = {k.lower(): v for k, v in req.header_items()}
        gem_calls.append({"url": req.full_url, "headers": headers})
        return _FakeHTTPResp({
            "candidates": [{"content": {"parts": [{"functionCall": {"name": "knowledge_search", "args": {"query": "friction"}}}]}, "finishReason": "STOP"}],
        })
    gem = provider_steps.GeminiGenerateContentAdapter(model="gemini-2.5-flash", api_key="gem-key-123", urlopen=fake_gem_urlopen)
    g_step = gem.step([{"role": "user", "content": "hi"}], tools=query_tools.TOOL_DECLARATIONS_V1[:1])
    g_step2 = gem.step([{"role": "user", "content": "next"}], tools=query_tools.TOOL_DECLARATIONS_V1[:1])
    assert "gem-key-123" not in gem_calls[0]["url"]
    assert gem_calls[0]["headers"]["x-goog-api-key"] == "gem-key-123"
    assert g_step.tool_calls[0].canonical_name == "knowledge.search"
    assert g_step.tool_calls[0].call_id != g_step2.tool_calls[0].call_id

    # OpenScience structured_action enforces 32 KiB cap
    oversized = provider_steps.OpenScienceStructuredAdapter(lambda _p: "A" * (query_tools.MAX_ACTION_MESSAGE_BYTES + 10))
    os_step = oversized.step([{"role": "user", "content": "hi"}], tools=[])
    assert os_step.protocol_error is not None and "32KiB" in os_step.protocol_error


def test_grounded_discussion_roundtrip_and_budget_enforcement(tmp_path, monkeypatch):
    corpus_dir, _ = _make_sample_corpus(tmp_path)
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(corpus_dir))
    monkeypatch.setenv("CAELAB_EXPERT_API_KEY", "do-not-save-me-in-json")
    provider_steps.clear_probe_cache()

    # Figure out real chunk id generated in corpus
    idx, _ = corpus.load_corpus_bundle(corpus_dir)
    real_cite = f"{idx.chunks[0].corpus_chunk.source_id}:{idx.chunks[0].corpus_chunk.chunk_id}"

    disc_path = tmp_path / "disc.json"
    doc = discussions.create_discussion(disc_path)

    # First ask: scripted 2-round tool call (assistant.content=None + tool_call -> final cited reply)
    provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "tc-1",
                    "type": "function",
                    "function": {"name": "knowledge_search", "arguments": '{"query": "penalty stiffness contact", "solver": "calculix"}'},
                }],
            },
            tool_calls=(query_tools.ToolCallV1("tc-1", "knowledge_search", {"query": "penalty stiffness contact", "solver": "calculix"}),),
        ),
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": f"접촉 강성 완화를 권장합니다 [근거: {real_cite}]."},
            final_text=f"접촉 강성 완화를 권장합니다 [근거: {real_cite}].",
        ),
    ])
    monkeypatch.setattr(experts, "get_provider", lambda _pid=None: provider)

    profile_ref = provider_steps.list_retrieval_profiles()[1]["ref"]
    doc = discussions.ask_discussion(
        disc_path,
        "CalculiX penalty contact convergence theory?",
        template_id="theory",
        question_scope="theory",
        retrieval_assessment_profile_ref=profile_ref,
        expected_revision=doc["revision"],
    )
    turn = doc["turns"][-1]
    assert turn["status"] == "completed"
    assert turn["budget_used"]["tool_calls"] == 1
    assert turn["budget_used"]["rounds"] == 2
    assert turn["citations"]["unverified"] == []
    assert real_cite in turn["citations"]["verified"]
    assert turn["retrieval_decisions"]
    assert all(dec["assessment_profile_id"] == profile_ref["profile_id"] for dec in turn["retrieval_decisions"])
    assert discussions.discussion_issues(disc_path) == []

    # Secret must never be persisted to discussion or trace files
    for p in (disc_path, *(tmp_path / "assets").rglob("*.json")):
        assert "do-not-save-me-in-json" not in p.read_text(encoding="utf-8")

    trace_doc = json.loads((tmp_path / "assets" / turn["tool_trace_ref"]["path"]).read_text(encoding="utf-8"))
    assert trace_doc["tool_call_count"] == 1
    assert len(trace_doc["events"]) >= 3

    # Second ask: batch exceeding MAX_TOOL_CALLS_PER_ROUND (4 calls in 1 round -> budget_exhausted, 0 executed!)
    too_many = tuple(
        query_tools.ToolCallV1(f"k-{i}", "knowledge_search", {"query": f"q{i}"})
        for i in range(4)
    )
    over_budget_provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": None, "tool_calls": []},
            tool_calls=too_many,
        ),
    ])
    monkeypatch.setattr(experts, "get_provider", lambda _pid=None: over_budget_provider)
    doc = discussions.ask_discussion(
        disc_path,
        "Too many parallel tool calls",
        template_id="theory",
        question_scope="theory",
        expected_revision=doc["revision"],
    )
    failed_turn = doc["turns"][-1]
    assert failed_turn["status"] == "failed"
    assert failed_turn["budget_used"]["tool_calls"] == 0
    assert "예산" in failed_turn["error"]
    assert discussions.discussion_issues(disc_path) == []


def test_retrieval_profile_never_fabricates_unrelated_citation_and_propagates_mid_tool_cancel(tmp_path, monkeypatch):
    from caelab.artifact_refs import ArtifactRefV1, ProducerIdentity
    from caelab.assist.query_language import prepare_query

    corpus_dir, _ = _make_sample_corpus(tmp_path)
    idx, _ = corpus.load_corpus_bundle(corpus_dir)
    specs = [chunk.corpus_chunk for chunk in idx.chunks if chunk.corpus_chunk is not None]
    assert specs

    review = ArtifactRefV1(
        id="rev-1",
        role="source_review",
        path="rev.json",
        sha256="f" * 64,
        size=10,
        format_id="cae-source-review-v1",
        producer=ProducerIdentity("pytest", "1"),
    )
    approved = {specs[0].document_sha256: review}
    profile_ref = provider_steps.list_retrieval_profiles()[1]["ref"]

    # Unrelated topic must never produce relevant check or fabricated citations even under approved review
    unrelated_plan = prepare_query("eigenvalue buckling critical load factor")
    decision = provider_steps.evaluate_retrieval_profile(
        profile_ref,
        unrelated_plan,
        specs,
        source_review_refs=[review],
        approved_source_reviews=approved,
        assessment_trace_root=tmp_path,
        assessment_rel_path="assess_unrelated.json",
    )
    assert decision is not None
    assert decision.status == "insufficient"
    assert "RETRIEVAL_REQUIREMENTS_UNVERIFIED" in decision.missing_evidence
    assert all(req.status != "verified" for req in decision.requirements)
    assert all(chk.relation != "relevant" and not chk.quoted_spans for chk in decision.candidate_checks)
    trace_payload = json.loads((tmp_path / "assess_unrelated.json").read_text(encoding="utf-8"))
    assert trace_payload["events"][0]["response"]["citations"] == []

    # Matched topic genuinely binds a relevant candidate check & quoted span (unlike unrelated topic above)
    matched_plan = prepare_query("penalty stiffness convergence")
    matched_dec = provider_steps.evaluate_retrieval_profile(
        profile_ref,
        matched_plan,
        specs,
        source_review_refs=[review],
        approved_source_reviews=approved,
        assessment_trace_root=tmp_path,
        assessment_rel_path="assess_matched.json",
    )
    assert matched_dec is not None
    assert any(chk.relation == "relevant" and chk.quoted_spans for chk in matched_dec.candidate_checks)

    # Mid-tool Cancelled inside search_corpus must abort cleanly with status == "cancelled" (never "failed")
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(corpus_dir))
    disc_path = tmp_path / "cancel_disc.json"
    doc = discussions.create_discussion(disc_path)
    cancel_flag = {"set": False}

    def check_cancelled():
        if cancel_flag["set"]:
            raise RuntimeError("cancelled during tool dispatch")

    orig_search = corpus.search_corpus

    def trigger_check_during_search(*args, **kwargs):
        cancel_flag["set"] = True
        return orig_search(*args, **kwargs)

    monkeypatch.setattr(corpus, "search_corpus", trigger_check_during_search)
    provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "tc-c1",
                    "type": "function",
                    "function": {"name": "knowledge_search", "arguments": '{"query": "penalty stiffness"}'},
                }],
            },
            tool_calls=(query_tools.ToolCallV1("tc-c1", "knowledge_search", {"query": "penalty stiffness"}),),
        ),
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "Late"},
            final_text="Late",
        ),
    ])
    monkeypatch.setattr(experts, "get_provider", lambda _pid=None: provider)
    doc = discussions.ask_discussion(
        disc_path,
        "Cancel mid tool call",
        template_id="theory",
        question_scope="theory",
        expected_revision=doc["revision"],
        check_cancelled=check_cancelled,
    )
    cancelled_turn = doc["turns"][-1]
    assert cancelled_turn["status"] == "cancelled"
    assert discussions.discussion_issues(disc_path) == []


# ------------------------------------------------------------------ ExpertWindow D20 GUI Controls
def _dispose_expert_window(app, win):
    from PySide6.QtCore import QEvent

    win.wait_for_asset_verification()
    win._cancel.set()
    win.close()
    win.deleteLater()
    app.sendPostedEvents(win, QEvent.Type.DeferredDelete)


def test_expert_window_d20_profile_provider_and_trace_dialog(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLabel, QLineEdit, QPlainTextEdit, QPushButton
    from apps.workbench_qt.expert_window import ExpertWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))

    provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "이론 응답입니다."},
            final_text="이론 응답입니다.",
        ),
    ])
    monkeypatch.setattr(experts, "get_provider", lambda _pid=None: provider)

    wb = Workbench()
    disc_path = tmp_path / "gui_d20.json"
    win = ExpertWindow(disc_path, workbench=wb, view_settings=QSettings(str(tmp_path / "v.ini"), QSettings.IniFormat))
    try:
        # 1) Configure provider dialog exposes OpenAI/Claude/Gemini/OpenRouter/Local LLM/OpenScience + probe button
        captured_probe_labels: list[str] = []

        def _fake_dialog_exec(dlg):
            if dlg.objectName() == "expert_trace_dialog":
                from trace_wait import wait_for_trace
                wait_for_trace(dlg)
                badge = dlg.findChild(QLabel, "trace_verification_badge")
                detail = dlg.findChild(QPlainTextEdit, "trace_detail_view")
                assert badge is not None and "contract-verified" in badge.text()
                assert detail is not None and "seq=" in detail.toPlainText()
                return QDialog.Accepted
            p_combo = dlg.findChild(QComboBox, "provider_choice")
            if p_combo is not None:
                ids = [p_combo.itemData(i) for i in range(p_combo.count())]
                for required in ("none", "openai", "anthropic", "gemini", "openrouter", "local_llm", "openscience"):
                    assert required in ids
                p_combo.setCurrentIndex(p_combo.findData("openai"))
                dlg.findChild(QLineEdit, "provider_api_key_edit").setText("sk-ephemeral-secret")
                dlg.findChild(QPushButton, "probe_provider_tools_button").click()
                captured_probe_labels.append(dlg.findChild(QLabel, "probe_status_label").text())
                return QDialog.Accepted
            return QDialog.Rejected

        monkeypatch.setattr(QDialog, "exec", _fake_dialog_exec)
        win.configure_provider()
        assert captured_probe_labels and "계약 검증" in captured_probe_labels[0]
        assert "sk-ephemeral-secret" not in disc_path.read_text(encoding="utf-8")

        # 2) Retrieval assessment profile combo is compact and passes into ask_expert_discussion
        assert win.minimumSizeHint().width() <= 860
        profile_combo = win.retrieval_profile_combo
        assert profile_combo.count() >= 3
        profile_combo.setCurrentIndex(1)
        expected_ref = profile_combo.currentData()
        assert win.document["draft_context"]["retrieval_assessment_profile_ref"] == expected_ref

        recorded_calls: list[dict] = []
        orig_ask = wb.ask_expert_discussion

        def spy_ask(path, question, **kw):
            recorded_calls.append(dict(kw))
            return orig_ask(path, question, **kw)

        monkeypatch.setattr(wb, "ask_expert_discussion", spy_ask)
        win.scope_combo.setCurrentIndex(win.scope_combo.findData("theory"))
        win.question.setPlainText("Hyperelastic convergence guideline?")
        win.ask()

        deadline = time.monotonic() + 5.0
        while win._operation and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)

        assert recorded_calls and recorded_calls[0].get("retrieval_assessment_profile_ref") == expected_ref
        win.show_trace_drawer()
    finally:
        _dispose_expert_window(app, win)
        wb.close()


def test_w2_codex_qa_regressions(tmp_path: Path, monkeypatch):
    import urllib.error

    def test_probe_and_grounded():
        dummy_key = "sk-test-secret-echo-98765"

        def _boom_urlopen(_req, timeout=30.0):
            body = io.BytesIO(f'{{"error": "invalid_api_key: {dummy_key}"}}'.encode("utf-8"))
            raise urllib.error.HTTPError("https://api.example.invalid/v1/chat/completions", 401, "Unauthorized", {}, body)

        class _ErrProvider(experts.ExpertProvider):
            id = "openai"
            name = "err"
            endpoint = "https://api.example.invalid/v1"
            model = "mock-gpt"
            api_key = dummy_key

            def availability(self):
                return True, "ok"

            def capabilities(self):
                return provider_steps.ProviderCapabilities(
                    provider_id=self.id,
                    model_id=self.model,
                    transport_mode="native_tools",
                    supported_tool_schema_version=provider_steps.TOOL_SCHEMA_VERSION,
                    max_context=None,
                    configured=True,
                    probe_status="not_run",
                    verification_level="contract-verified",
                )

            def _adapter(self):
                return provider_steps.ChatToolsAdapter(
                    endpoint=self.endpoint,
                    model=self.model,
                    api_key=self.api_key,
                    urlopen=_boom_urlopen,
                )

            def step(self, messages, *, tools, deadline=None, cancel=None):
                return self._adapter().step(messages, tools=tools, deadline=deadline, cancel=cancel)

        provider = _ErrProvider()
        caps = provider_steps.probe_provider_tools(provider)
        assert caps.probe_status == "failed"
        assert dummy_key not in (caps.probe_reason or "")
        assert "[REDACTED]" in (caps.probe_reason or "")

        policy = build_role_read_policy("interpretation", ("knowledge",), policy_id=ROLE_POLICY_V2_ID)
        disp = query_tools.QueryToolDispatcher(
            question_scope="theory",
            role_policy=policy,
            request_context_hash="a" * 64,
        )
        run_err = provider_steps.run_grounded_request(
            provider=provider,
            dispatcher=disp,
            system_prompt="sys",
            user_prompt="check",
        )
        assert run_err.status == "failed"
        assert dummy_key not in (run_err.error or "")
        assert "[REDACTED]" in (run_err.error or "")
        assert dummy_key not in json.dumps(run_err.events, ensure_ascii=False)

        # 1b. TimeoutError carrying API key is also redacted from probe, result, and events
        class _TimeoutProvider(_ErrProvider):
            def step(self, messages, *, tools, deadline=None, cancel=None):
                raise TimeoutError(f"timed out calling key={dummy_key} Bearer {dummy_key}")

        tp = _TimeoutProvider()
        t_res = provider_steps.run_grounded_request(provider=tp, dispatcher=disp, system_prompt="sys", user_prompt="check")
        assert t_res.status == "timed_out"
        assert dummy_key not in (t_res.error or "")
        assert dummy_key not in json.dumps(t_res.events, ensure_ascii=False)
        assert "[REDACTED]" in (t_res.error or "")

    test_probe_and_grounded()

    # 2. evidence.query_field must return POLICY_DENIED when allowed_result_projections is empty before store lookup
    from caelab.assist.contracts import RoleReadPolicyV1

    no_proj_policy = RoleReadPolicyV1.create(
        policy_id=ROLE_POLICY_V2_ID,
        template_id="interpretation",
        template_revision="1",
        allowed_evidence_sources=("result_summary",),
        allowed_query_tools=("knowledge.search", "evidence.describe", "evidence.query_field"),
        allowed_result_projections=(),
    )
    assert no_proj_policy.allowed_result_projections == ()
    resolver_calls: list[int] = []
    deny_disp = query_tools.QueryToolDispatcher(
        question_scope="case_analysis",
        role_policy=no_proj_policy,
        request_context_hash="b" * 64,
        evidence={"source_kind": "native_run", "run_id": "run-1"},
    )
    deny_disp._resolve_run_store = lambda: resolver_calls.append(1) or None  # type: ignore[method-assign]
    q_res = deny_disp.dispatch(
        query_tools.ToolCallV1("c-proj", "evidence.query_field", {"dataset_id": "VTU-1", "field_id": "DISP"})
    )
    assert q_res.status == "error"
    assert (q_res.error or {}).get("code") == "POLICY_DENIED"
    assert resolver_calls == []

    # 3. 60,000-character prompt budget holds on round 2+ follow-ups after tool output appended
    huge_user = "U" * 60_000
    follow_provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "evidence_describe", "arguments": "{}"}}
            ]},
            tool_calls=(query_tools.ToolCallV1("t1", "evidence.describe", {"section": "summary"}),),
        ),
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "요약 완료"},
            final_text="요약 완료",
        ),
    ])
    ev_disp = query_tools.QueryToolDispatcher(
        question_scope="case_analysis",
        role_policy=build_role_read_policy("interpretation", ("result_summary",), policy_id=ROLE_POLICY_V2_ID),
        request_context_hash="c" * 64,
        evidence={"source_kind": "file", "summary": "S" * 1500, "units": {}, "files": []},
    )
    budget_res = provider_steps.run_grounded_request(
        provider=follow_provider,
        dispatcher=ev_disp,
        system_prompt="SYS",
        user_prompt=huge_user,
    )
    assert budget_res.status == "completed"
    for call_msgs in follow_provider.seen_messages:
        total_chars = sum(len(str(m.get("content") or "")) for m in call_msgs)
        assert total_chars <= query_tools.MAX_PROMPT_CHARS
    # Second round tool JSON must stay intact & parseable (not erased to "")
    tool_msgs = [m for m in follow_provider.seen_messages[-1] if m.get("role") == "tool"]
    assert tool_msgs and json.loads(tool_msgs[-1]["content"])["status"] == "ok"

    # 3b. 2-tool batch with 59,999-char user + 1-char system keeps BOTH tool JSON outputs intact & parseable
    batch_provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "evidence_describe", "arguments": "{}"}},
                {"id": "t2", "type": "function", "function": {"name": "evidence_describe", "arguments": "{}"}},
            ]},
            tool_calls=(
                query_tools.ToolCallV1("t1", "evidence.describe", {"section": "summary"}),
                query_tools.ToolCallV1("t2", "evidence.describe", {"section": "overview"}),
            ),
        ),
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "이중 도구 완료"},
            final_text="이중 도구 완료",
        ),
    ])
    batch_res = provider_steps.run_grounded_request(
        provider=batch_provider,
        dispatcher=ev_disp,
        system_prompt="S",
        user_prompt="U" * 59_999,
    )
    assert batch_res.status == "completed"
    for call_msgs in batch_provider.seen_messages:
        assert sum(len(str(m.get("content") or "")) for m in call_msgs) <= query_tools.MAX_PROMPT_CHARS
    batch_tools = [m for m in batch_provider.seen_messages[-1] if m.get("role") == "tool"]
    assert len(batch_tools) == 2
    assert all(json.loads(m["content"])["status"] == "ok" for m in batch_tools)

    # 3c. Normal dispatch path with 24,000-char unexpected arg error keeps valid bounded JSON
    huge_arg = "A" * 24_000
    err_provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "", "tool_calls": [
                {"id": "e1", "type": "function", "function": {"name": "evidence_describe", "arguments": "{}"}},
                {"id": "e2", "type": "function", "function": {"name": "evidence_describe", "arguments": "{}"}},
                {"id": "e3", "type": "function", "function": {"name": "evidence_describe", "arguments": "{}"}},
            ]},
            tool_calls=(
                query_tools.ToolCallV1("e1", "evidence.describe", {huge_arg: 1}),
                query_tools.ToolCallV1("e2", "evidence.describe", {huge_arg: 1}),
                query_tools.ToolCallV1("e3", "evidence.describe", {huge_arg: 1}),
            ),
        ),
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "오류 처리 완료"},
            final_text="오류 처리 완료",
        ),
    ])
    err_res = provider_steps.run_grounded_request(
        provider=err_provider,
        dispatcher=ev_disp,
        system_prompt="SYS",
        user_prompt="검토",
    )
    assert err_res.status == "completed"
    err_tools = [m for m in err_provider.seen_messages[-1] if m.get("role") == "tool"]
    assert len(err_tools) == 3
    for m in err_tools:
        parsed = json.loads(m["content"])
        assert parsed["status"] == "error"
        assert parsed["error"]["code"] == "INVALID_ARGUMENTS"
        assert len(m["content"]) <= query_tools.MAX_RESULT_CHARS

    # 4a. knowledge_search without a built corpus handles check_cancelled cleanly without TypeError
    fb_disp = query_tools.QueryToolDispatcher(
        question_scope="theory",
        role_policy=build_role_read_policy("interpretation", ("knowledge",), policy_id=ROLE_POLICY_V2_ID),
        request_context_hash="d" * 64,
        corpus_root=tmp_path / "missing_corpus_dir",
    )
    fb_res = fb_disp.dispatch(
        query_tools.ToolCallV1("k-fb", "knowledge.search", {"query": "elasticity", "limit": 2}),
        check_cancelled=lambda: False,
    )
    assert fb_res.status == "ok"

    # 4b. Multi-search built-corpus discussion assesses each search against its OWN QueryPlan
    built_corpus, _ = _make_sample_corpus(tmp_path)
    multi_provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "", "tool_calls": [
                {"id": "k1", "type": "function", "function": {"name": "knowledge_search", "arguments": "{}"}},
                {"id": "k2", "type": "function", "function": {"name": "knowledge_search", "arguments": "{}"}},
            ]},
            tool_calls=(
                query_tools.ToolCallV1("k1", "knowledge.search", {"query": "penalty contact convergence", "solver": "calculix"}),
                query_tools.ToolCallV1("k2", "knowledge.search", {"query": "newton stabilization stiffness", "solver": "calculix"}),
            ),
        ),
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "두 검색 결과 종합 [근거: calculix-contact:c0001]"},
            final_text="두 검색 결과 종합 [근거: calculix-contact:c0001]",
        ),
    ])
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built_corpus))
    monkeypatch.setattr(experts, "get_provider", lambda _pid=None: multi_provider)
    disc_file = tmp_path / "multi_search_disc.json"
    doc_ms = discussions.create_discussion(disc_file)
    profile_ref = provider_steps.list_retrieval_profiles()[1]["ref"]
    doc_ms = discussions.ask_discussion(
        disc_file,
        "Explain contact chatter",
        template_id="theory",
        question_scope="theory",
        retrieval_assessment_profile_ref=profile_ref,
        expected_revision=doc_ms["revision"],
    )
    from caelab.artifact_refs import canonical_sha256
    from caelab.assist.query_language import prepare_query

    res_turn = doc_ms["turns"][-1]
    decisions = res_turn.get("retrieval_decisions") or []
    decision_shas = {d.get("query_plan_sha256") for d in decisions}
    q1_sha = canonical_sha256(prepare_query("penalty contact convergence", explicit_facets={"solver": "calculix"}).to_dict())
    q2_sha = canonical_sha256(prepare_query("newton stabilization stiffness", explicit_facets={"solver": "calculix"}).to_dict())
    assert q1_sha in decision_shas
    assert q2_sha in decision_shas

    # 4c. Mixed 1-hit CalculiX + 0-hit Radioss search retains BOTH decisions
    mixed_provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "", "tool_calls": [
                {"id": "m1", "type": "function", "function": {"name": "knowledge_search", "arguments": "{}"}},
                {"id": "m2", "type": "function", "function": {"name": "knowledge_search", "arguments": "{}"}},
            ]},
            tool_calls=(
                query_tools.ToolCallV1("m1", "knowledge.search", {"query": "penalty contact convergence", "solver": "calculix"}),
                query_tools.ToolCallV1("m2", "knowledge.search", {"query": "contact interface", "solver": "radioss"}),
            ),
        ),
        provider_steps.ProviderStep(
            assistant_message={"role": "assistant", "content": "CalculiX 근거만 존재 [근거: calculix-contact:c0001]"},
            final_text="CalculiX 근거만 존재 [근거: calculix-contact:c0001]",
        ),
    ])
    monkeypatch.setattr(experts, "get_provider", lambda _pid=None: mixed_provider)
    disc_mixed = tmp_path / "mixed_hit_zero.json"
    doc_mz = discussions.create_discussion(disc_mixed)
    doc_mz = discussions.ask_discussion(
        disc_mixed,
        "Compare CalculiX and Radioss contact",
        template_id="theory",
        question_scope="theory",
        retrieval_assessment_profile_ref=profile_ref,
        expected_revision=doc_mz["revision"],
    )
    mz_shas = {d.get("query_plan_sha256") for d in (doc_mz["turns"][-1].get("retrieval_decisions") or [])}
    rad_sha = canonical_sha256(prepare_query("contact interface", explicit_facets={"solver": "radioss"}).to_dict())
    assert q1_sha in mz_shas and rad_sha in mz_shas


def _assessment_reply(request):
    candidate = request["candidates"][0]
    start = candidate["text"].index("penalty stiffness")
    quote = {"candidate_id": candidate["candidate_id"], "start": start,
             "end": start + len("penalty stiffness")}
    return {
        "type": "retrieval_assessment",
        "checks": [{"requirement_id": req["requirement_id"], "candidate_ids": [candidate["candidate_id"]],
                    "relation": "satisfied", "quoted_spans": [quote.copy()], "reason": "Direct passage"}
                   for req in request["requirements"]],
        "out_of_scope": {"is_non_cae": False, "original_spans": [], "reason": "CAE"},
        "limitations": [],
    }


def _assessment_ref(version):
    return next(item["ref"] for item in provider_steps.list_retrieval_profiles()
                if (item["ref"] or {}).get("profile_id") == f"cae-provider-relevance-v{version}")


def _assessment_setup(tmp_path, monkeypatch, *, approved=True, version=1):
    directory, _ = _make_sample_corpus(tmp_path, approved=approved)
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(directory))
    path = tmp_path / "discussion.json"
    discussions.create_discussion(path)
    return path, _assessment_ref(version)


def _ask_theory(path, question="penalty contact", **kwargs):
    doc = discussions.load_discussion(path)
    return Workbench().ask_expert_discussion(
        path, question, template_id="theory", question_scope="theory",
        expected_revision=doc["revision"], **kwargs,
    )["turns"][-1]


@pytest.mark.parametrize("filters", [
    None,
    {"solver": "caelab-scipy"},
    {"edition": "CAELab SciPy 2D PDE API"},
    {"solver": "scipy", "edition": "04ab9be8126c"},
])
def test_d20_initial_citation_survives_a_supplemental_search(tmp_path, monkeypatch, filters):
    sample = Path(__file__).resolve().parents[1] / "docs/tutorials/assets/poisson"
    built = tmp_path / "corpus"
    corpus.build_corpus(sample / "manifest.json", output_root=built)
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built))
    path = tmp_path / "discussion.json"
    discussions.create_discussion(path)
    cid = "poisson:caelab-scipy-2d-pde-api-0000"
    answer = f"-div(k grad(u)) = f [근거: {cid}]"
    steps = []
    if filters is not None:
        call = query_tools.ToolCallV1("search", "knowledge_search", {"query": "Poisson", **filters})
        steps.append(provider_steps.ProviderStep(assistant_message={"role": "assistant"}, tool_calls=(call,)))
    steps.append(provider_steps.ProviderStep(assistant_message={}, final_text=answer))
    provider = _ScriptedToolProvider(steps)
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, "What is the Poisson equation?")
    assert turn["status"] == "completed" and turn["reply"] == answer
    prompt = provider.seen_messages[0][1]["content"]
    source, = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"citation":')]
    assert source["citation"] == cid and source["citation_tag"] == f"[근거: {cid}]"
    assert source["solver_scope"] == ["scipy"] and source["edition"] == "04ab9be8126c"
    assert "-div(k grad(u)) = f" in source["text"]
    search, = provider.seen_tools[0]
    params = search["function"]["parameters"]
    assert params["required"] == ["query"]
    assert "solver_scope" in params["properties"]["solver"]["description"]
    assert "title" in params["properties"]["edition"]["description"]
    if filters is not None:
        data = json.loads(provider.seen_messages[1][-1]["content"])["data"]
        assert data["solver"] == filters.get("solver") and data["edition"] == filters.get("edition")
        if filters.get("solver") == "scipy":
            hit, = data["hits"]
            for key in ("citation", "citation_tag", "solver_scope", "edition", "text"):
                assert hit[key] == source[key]
        else:
            assert data["hits"] == [] and data["hit_count"] == 0
            assert "initial" in data["citation_instruction"]
            assert "filters" in data["citation_instruction"]
    assert turn["budget_used"]["tool_calls"] == int(filters is not None)
    assert turn["budget_used"]["rounds"] == len(provider.seen_messages) == 1 + int(filters is not None)
    assert turn["citations"] == {"shown_ids": [cid], "verified": [cid], "unverified": []}
    assert not turn["capability_limits"]["semantic_relevance_assessed"]
    assert turn["claims"][0]["support"] == "not_assessed"
    material, = turn["provided_materials"]
    assert material["text_sha256"] == hashlib.sha256(source["text"].encode()).hexdigest()
    assert discussions.load_discussion(path)["turns"][-1] == turn
    assert not discussions.discussion_issues(path)


def test_d20_legacy_entries_cannot_satisfy_an_unknown_edition(monkeypatch):
    from caelab.assist import knowledge, rag

    monkeypatch.setattr(rag, "get_embedder", rag.HashingEmbedder)
    monkeypatch.setattr(rag, "get_reranker", rag.LexicalReranker)
    index = rag.HybridIndex.build([
        rag.Chunk("one", "notes", ("Contact",), "penalty contact", solver="calculix"),
        rag.Chunk("two", "notes", ("Contact",), "penalty contact"),
    ], rag.HashingEmbedder())
    dispatcher = query_tools.QueryToolDispatcher(
        question_scope="theory", request_context_hash="a" * 64,
        role_policy=build_role_read_policy("theory", ("knowledge",), policy_id=ROLE_POLICY_V2_ID),
        pinned_index=knowledge.PinnedKnowledgeIndex(index),
    )
    for filters in ({"edition": "2.22"}, {"solver": "radioss"}):
        result = dispatcher.dispatch(query_tools.ToolCallV1(
            "miss", "knowledge.search", {"query": "contact", **filters}))
        assert result.status == "ok" and result.data["hits"] == []
        assert not result.evidence_refs and not dispatcher.collected_knowledge_entries
    found = dispatcher.dispatch(query_tools.ToolCallV1(
        "match", "knowledge.search", {"query": "contact", "solver": "calculix"}))
    hit, = found.data["hits"]
    assert hit["solver_scope"] == ["calculix"] and hit["edition"] is None


@pytest.mark.parametrize("facet,other_solver,question,values", [
    ("solver", "radioss", "How does contact chatter differ between CalculiX and Radioss?",
     ("calculix", "radioss")),
    ("solver", "both", "Compare CalculiX 2.22 and Radioss 2.23 contact chatter.",
     ("calculix", "radioss")),
    ("edition", "calculix", "How does contact chatter differ between CalculiX 2.22 and CalculiX 2.23?",
     ("2.22", "2.23")),
])
def test_d20_comparison_preserves_both_sources_but_honours_each_tool_filter(
        tmp_path, monkeypatch, facet, other_solver, question, values):
    built, manifest = _make_sample_corpus(tmp_path, approved=True)
    data = json.loads(manifest.read_bytes())
    alternate = b"# Contact chatter\nContact chatter is absent in this test even with high penalty stiffness.\n"
    (manifest.parent / "alternate.md").write_bytes(alternate)
    if other_solver == "both":
        data["sources"][0]["solver_scope"] = ["calculix", "radioss"]
    alternate_scope = ["calculix", "radioss"] if other_solver == "both" else [other_solver]
    data["sources"].append({
        **data["sources"][0], "source_id": "other-contact", "title": "Alternate test",
        "edition": "2.23", "solver_scope": alternate_scope, "local_relative_path": "alternate.md",
        "sha256": hashlib.sha256(alternate).hexdigest(), "byte_length": len(alternate),
    })
    manifest.write_text(json.dumps(data), encoding="utf-8")
    corpus.build_corpus(manifest, output_root=built)
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built))
    path = tmp_path / "discussion.json"
    discussions.create_discussion(path)
    rewritten = "contact chatter" if other_solver == "both" else question
    calls = tuple(query_tools.ToolCallV1(f"c{i}", "knowledge_search",
                                        {"query": rewritten, facet: value, "limit": 1})
                  for i, value in enumerate(values))
    reply = "These reports differ [근거: unknown:invented]"
    provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(assistant_message={"role": "assistant"}, tool_calls=calls),
        provider_steps.ProviderStep(assistant_message={}, final_text=reply),
    ])
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, question)
    assert turn["status"] == "completed" and turn["reply"] == reply
    assert turn["budget_used"]["tool_calls"] == 2 and turn["budget_used"]["rounds"] == 2
    records = [json.loads(line) for line in provider.seen_messages[0][1]["content"].splitlines()
               if line.startswith('{"citation":')]
    assert {entry["edition"] for entry in records} == {"2.22", "2.23"}
    results = [json.loads(m["content"]) for m in provider.seen_messages[1] if m["role"] == "tool"]
    assert len(results) == 2
    for call, result, source in zip(calls, results, ("calculix-contact", "other-contact"), strict=True):
        assert result["call_id"] == call.call_id and result["data"]["query"] == rewritten
        hit, = result["data"]["hits"]
        assert hit["source_id"] == source
        assert hit["citation_tag"] in {entry["citation_tag"] for entry in records}
        assert [hit["citation"]] == [ref["citation"] for ref in result["evidence_refs"]]
    assert not turn["citations"]["verified"] and turn["citations"]["unverified"] == ["unknown:invented"]
    assert not turn["capability_limits"]["semantic_relevance_assessed"]
    assert not discussions.discussion_issues(path)


def _quote_reply(request, quote="penalty stiffness"):
    cid = request["candidates"][0]["candidate_id"]
    return {
        "type": "retrieval_assessment",
        "checks": [{"requirement_id": req["requirement_id"], "candidate_ids": [cid],
                    "relation": "satisfied", "quoted_spans": [{"candidate_id": cid, "quote": quote}],
                    "reason": "Direct passage"} for req in request["requirements"]],
        "out_of_scope": {"is_non_cae": False, "original_spans": [], "reason": "CAE"},
        "limitations": [],
    }


def test_d20_literal_quote_from_public_manual_maps_to_original_unicode_and_citation(tmp_path, monkeypatch):
    sample = Path(__file__).resolve().parents[1] / "docs/tutorials/assets/poisson"
    built = tmp_path / "corpus"
    corpus.build_corpus(sample / "manifest.json", output_root=built)
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built))
    path = tmp_path / "discussion.json"
    discussions.create_discussion(path)
    quote = "-div(k grad(u)) = f"
    question = "What is the Poisson equation?"
    ref = _assessment_ref(2)
    calls = []

    class Provider(_ScriptedToolProvider):
        def step(self, messages, *, tools, **kwargs):
            calls.append((messages, tools))
            if not tools:
                request = json.loads(messages[1]["content"])
                return provider_steps.ProviderStep(
                    assistant_message={}, final_text=json.dumps(_quote_reply(request, quote)))
            source, = [json.loads(line) for line in messages[1]["content"].splitlines()
                       if line.startswith('{"citation":')]
            return provider_steps.ProviderStep(
                assistant_message={}, final_text=f"{quote} {source['citation_tag']}")

    monkeypatch.setattr(experts, "get_provider", lambda _id: Provider([]))
    turn = _ask_theory(path, question, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and turn["budget_used"]["rounds"] == len(calls) == 2
    assert not calls[0][1] and calls[1][1]
    assert json.loads(calls[0][0][1]["content"])["question"] == question
    decision, = turn["retrieval_decisions"]
    assert decision["status"] == "supported" and decision["assessment_profile_id"] == ref["profile_id"]
    check, = decision["candidate_checks"]
    span, = check["quoted_spans"]
    material, = turn["provided_materials"]
    assert material["text"] == (sample / "manual.md").read_text(encoding="utf-8")
    assert material["text"][span["start"]:span["end"]] == quote
    assert turn["citations"]["verified"] == [material["citation_id"]] == [check["candidate_id"]]
    assert turn["claims"][0]["support"] == "not_assessed"
    assert discussions.load_discussion(path)["turns"][-1] == turn
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("text,quote", [
    ("unique statement", "Unique statement"),
    ("unique statement", "statement "),
    ("X", "X"),
    ("강\u200b", "강\u200b"),
    ("  \t", "  \t"),
    ("aaaa", "aaa"),
    ("alpha then alpha", "alpha"),
    ("# Manual heading\nDetails", "Manual heading"),
    ("Body\n## Other header\nDetails", "\n## Other header\n"),
    ("Manual heading\nDetails", "Manual heading"),
])
def test_d20_literal_quote_rejects_ambiguous_or_non_body_matches(text, quote):
    from caelab.assist import relevance

    spec = SimpleNamespace(text=text, section_path=("Manual heading",), page_start=None)
    request = {"candidates": [{"candidate_id": "a"}], "requirements": [{"requirement_id": "topic"}]}
    raw = json.dumps(_quote_reply(request, quote))
    with pytest.raises(ValueError):
        relevance._parse_result(raw, {"a": spec}, relevance.QUOTE_PROFILE_ID)


@pytest.mark.parametrize("invalid", ["missing", "wrong-id", "mismatched", "v1", "hybrid", "secret"])
def test_d20_invalid_literal_assessment_does_not_grant_support(tmp_path, monkeypatch, invalid):
    path, ref = _assessment_setup(tmp_path, monkeypatch, version=2)

    def assess(request):
        result = _quote_reply(request)
        span = result["checks"][0]["quoted_spans"][0]
        if invalid == "missing":
            span["quote"] = "penalty stiffness never observed"
        elif invalid == "wrong-id":
            span["candidate_id"] = "invented:source"
        elif invalid == "mismatched":
            result["checks"][0]["candidate_ids"] = []
        elif invalid == "v1":
            result = _assessment_reply(request)
        elif invalid == "hybrid":
            span.update(start=0, end=1)
        else:
            result["limitations"] = ["Bearer rejected-secret"]
        return json.dumps(result)

    provider = _PromptAssessor(assess)
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert len(provider.prompts) == turn["budget_used"]["rounds"] == 2
    decision, = turn["retrieval_decisions"]
    assert decision["status"] == "insufficient"
    assert "RETRIEVAL_ASSESSMENT_INVALID_RESPONSE" in decision["missing_evidence"]
    assert not turn["capability_limits"]["semantic_relevance_assessed"] and not turn["citations"]["verified"]
    assert not discussions.discussion_issues(path)
    for file in (path, *(tmp_path / "assets").rglob("*.json")):
        assert "rejected-secret" not in file.read_text(encoding="utf-8")


def test_d20_literal_quote_uses_named_candidate_and_host_page_breaks_only():
    from caelab.assist import relevance

    request = {"candidates": [{"candidate_id": "a"}], "requirements": [{"requirement_id": "topic"}]}
    text = "원문 Ω\nsecond page"
    specs = {
        "a": SimpleNamespace(text=text, section_path=("Manual",), page_start=3, page_breaks=(5,)),
        "b": SimpleNamespace(text="Other passage", section_path=("Other",), page_start=None),
    }
    raw = json.dumps(_quote_reply(request, "Other passage"))
    with pytest.raises(ValueError):
        relevance._parse_result(raw, specs, relevance.QUOTE_PROFILE_ID)
    raw = json.dumps(_quote_reply(request, text))
    result = relevance._parse_result(raw, specs, relevance.QUOTE_PROFILE_ID)
    assert result["checks"][0]["quoted_spans"] == [
        {"candidate_id": "a", "start": 0, "end": len(text), "text": text, "page_start": 3, "page_end": 4}]
    with pytest.raises(ValueError):
        relevance._parse_result(raw, specs, relevance.PROFILE_ID)


@pytest.mark.parametrize("quote", ["Poisson 문제", "= f", "grad(u)) = f"])
def test_d20_equation_question_cannot_be_supported_by_an_unmarked_label_or_fragment(
        tmp_path, monkeypatch, quote):
    sample = Path(__file__).resolve().parents[1] / "docs/tutorials/assets/poisson"
    built = tmp_path / "corpus"
    corpus.build_corpus(sample / "manifest.json", output_root=built)
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built))
    path = tmp_path / "discussion.json"
    discussions.create_discussion(path)
    provider = _PromptAssessor(lambda req: json.dumps(_quote_reply(req, quote)))
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, "What is the Poisson equation?", retrieval_assessment_profile_ref=_assessment_ref(2))
    assert turn["status"] == "completed" and turn["budget_used"]["rounds"] == len(provider.prompts) == 2
    decision, = turn["retrieval_decisions"]
    assert decision["status"] == "insufficient"
    assert "RETRIEVAL_ASSESSMENT_INVALID_RESPONSE" in decision["missing_evidence"]
    assert not turn["capability_limits"]["semantic_relevance_assessed"]
    assert not discussions.discussion_issues(path)


def test_d20_formula_on_first_line_and_distinct_solver_quote():
    from caelab.assist import relevance

    request = {"question": "솔버의 하중 수식은 무엇인가요?", "candidates": [{"candidate_id": "a"}],
               "requirements": [{"requirement_id": "topic", "facet": "topic"},
                                {"requirement_id": "solver", "facet": "solver"}]}
    spec = SimpleNamespace(text="F = ma\nFor CalculiX use SI units.", section_path=("Dynamics",), page_start=None)
    result = _quote_reply(request, "F = ma")
    result["checks"][1]["quoted_spans"][0]["quote"] = "CalculiX"
    parsed = relevance._parse_result(json.dumps(result), {"a": spec}, relevance.QUOTE_PROFILE_ID, request=request)
    assert parsed["checks"][0]["quoted_spans"][0]["start"] == 0
    assert parsed["checks"][1]["quoted_spans"][0]["text"] == "CalculiX"
    result["checks"][0]["quoted_spans"][0]["quote"] = "For CalculiX use SI units."
    with pytest.raises(ValueError):
        relevance._parse_result(json.dumps(result), {"a": spec}, relevance.QUOTE_PROFILE_ID, request=request)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("approved", [True, False])
def test_explicit_provider_assessment_binds_sources_and_rounds(tmp_path, monkeypatch, approved, version):
    path, ref = _assessment_setup(tmp_path, monkeypatch, approved=approved, version=version)
    monkeypatch.setenv("CAELAB_EXPERT_ENDPOINT", "http://localhost.invalid/v1")
    monkeypatch.setenv("CAELAB_EXPERT_API_KEY", "secret-for-assessment")
    monkeypatch.setenv("CAELAB_EXPERT_MODEL", "test-model")
    calls = []

    def respond(req, timeout):
        body = json.loads(req.data)
        calls.append((body, timeout))
        if len(calls) == 1:
            data = json.loads(body["messages"][1]["content"])
            content = json.dumps(_quote_reply(data) if version == 2 else _assessment_reply(data))
        else:
            content = "Answer"
        return _FakeHTTPResp({"choices": [{"message": {"role": "assistant", "content": content},
                                            "finish_reason": "stop"}], "usage": {"total_tokens": 42}})

    monkeypatch.setattr(provider_steps.urllib.request, "urlopen", respond)
    monkeypatch.setattr(experts, "get_provider", lambda _id: experts.OpenAICompatibleProvider())
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and turn["reply"] == "Answer"
    assert len(calls) == turn["budget_used"]["rounds"] == 2
    assert turn["budget_used"]["assessment_calls"] == 1
    first, second = calls
    assert "tools" not in first[0] and "tools" in second[0]
    assert all("response_format" not in body for body, _ in calls)
    assert 0 < second[1] <= first[1] <= 60
    assert turn["capability_limits"]["semantic_relevance_assessed"] is True
    decision, = turn["retrieval_decisions"]
    assert decision["status"] == ("supported" if approved else "insufficient"), decision
    if approved:
        assert decision["source_review_refs"]
        quote = decision["candidate_checks"][0]["quoted_spans"][0]
        assert turn["provided_materials"][0]["text"][quote["start"]:quote["end"]] == "penalty stiffness"
    else:
        assert "SOURCE_REVIEW_UNVERIFIED" in decision["missing_evidence"]
    assets = tmp_path / "assets"
    trace = json.loads((assets / turn["tool_trace_ref"]["path"]).read_text(encoding="utf-8"))
    recorded = [json.loads((assets / ev["path"]).read_text(encoding="utf-8")) for ev in trace["events"]]
    ev = next(e for e in recorded if e["stage"] == "retrieval_assessment")
    assert ev["round"] == 1 and ev["usage"]["total_tokens"] == 42
    assert ev["assessment_trace_ref"] == decision["assessment_trace_ref"]
    assessment = json.loads((assets / decision["assessment_trace_ref"]["path"]).read_bytes())
    assert assessment["profile_ref"] == ref and assessment["profile"]["profile_id"] == ref["profile_id"]
    assert assessment["profile"]["prompt_sha256"] == hashlib.sha256(first[0]["messages"][0]["content"].encode()).hexdigest()
    assert decision["assessment_profile_sha256"] == ref["content_sha256"]
    if version == 2:
        quote = assessment["events"][0]["response"]["checks"][0]["quoted_spans"][0]
        assert quote["text"] == "penalty stiffness"
        assert turn["provided_materials"][0]["text"][quote["start"]:quote["end"]] == quote["text"]
    else:
        assert ref["content_sha256"] == "ebe0ed5fa0a993f9ca7ed269265d3f6f18995d14b33059bd6d63917a0db9a6d8"
    for file in (path, *assets.rglob("*.json")):
        written = file.read_text(encoding="utf-8")
        assert "localhost.invalid" not in written and "secret-for-assessment" not in written
    assert discussions.load_discussion(path)["turns"][-1] == turn
    assert not discussions.discussion_issues(path)
    assert len(calls) == 2
    (assets / decision["assessment_trace_ref"]["path"]).write_bytes(b"{}")
    assert discussions.discussion_issues(path)


@pytest.mark.parametrize("mode", ["ok", "ignored", "wrong-quote", "missing", "uncertain", "out-of-scope",
                                  "length", 400, 422])
def test_d20_local_v2_schema_applies_to_assessment_only(tmp_path, monkeypatch, mode):
    from urllib.error import HTTPError
    from caelab.artifact_refs import canonical_sha256

    path, ref = _assessment_setup(tmp_path, monkeypatch, version=2)
    calls = []

    def respond(req, timeout):
        body = json.loads(req.data)
        calls.append((body, timeout))
        finish = "stop"
        if len(calls) == 1:
            if mode in (400, 422):
                raise HTTPError(req.full_url, mode, "Rejected", {}, io.BytesIO(b"private-provider-error"))
            data = json.loads(body["messages"][1]["content"])
            result = _quote_reply(data, "never supplied" if mode == "wrong-quote" else "penalty stiffness")
            if mode in ("missing", "uncertain", "out-of-scope"):
                result["checks"][0].update(relation="missing" if mode == "out-of-scope" else mode,
                                           candidate_ids=[], quoted_spans=[])
            if mode == "out-of-scope":
                result["out_of_scope"].update(is_non_cae=True, original_spans=[{"start": 0, "end": 7}])
            if mode == "length":
                finish = "length"
            content = "No JSON was generated." if mode == "ignored" else json.dumps(result)
        else:
            content = "Answer without a citation"
        return _FakeHTTPResp({"choices": [{"message": {"role": "assistant", "content": content},
                                           "finish_reason": finish}]})

    monkeypatch.setattr(provider_steps.urllib.request, "urlopen", respond)
    monkeypatch.setattr(experts, "get_provider", lambda _: experts.LocalLLMProvider())
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and turn["reply"] == "Answer without a citation"
    assert not turn["citations"]["verified"]
    assert len(calls) == turn["budget_used"]["rounds"] == 2 and turn["budget_used"]["assessment_calls"] == 1
    assert 0 < calls[1][1] <= calls[0][1] <= 60
    first, second = (body for body, _ in calls)
    assert "tools" not in first and "response_format" not in second and "tools" in second
    fmt = first["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    root = fmt["json_schema"]["schema"]
    check = root["properties"]["checks"]["items"]
    span = check["properties"]["quoted_spans"]["items"]
    scope = root["properties"]["out_of_scope"]
    for obj in (root, check, span, scope, scope["properties"]["original_spans"]["items"]):
        assert obj["additionalProperties"] is False and set(obj["properties"]) == set(obj["required"])
    request = json.loads(first["messages"][1]["content"])
    assert check["properties"]["requirement_id"]["enum"] == [r["requirement_id"] for r in request["requirements"]]
    assert check["properties"]["relation"]["enum"] == ["satisfied", "missing", "uncertain"]
    assert check["properties"]["candidate_ids"]["items"] == span["properties"]["candidate_id"]
    assert span["properties"]["candidate_id"]["enum"] == turn["citations"]["shown_ids"]
    assert span["properties"]["quote"] == {"type": "string"}
    assert scope["properties"]["is_non_cae"] == {"type": "boolean"}
    decision, = turn["retrieval_decisions"]
    assert decision["status"] == ("supported" if mode == "ok" else "insufficient")
    assets = tmp_path / "assets"
    trace = json.loads((assets / turn["tool_trace_ref"]["path"]).read_bytes())
    event = json.loads((assets / trace["events"][1]["path"]).read_bytes())
    assert event["stage"] == "retrieval_assessment"
    assert event["response_format_sha256"] == canonical_sha256(fmt)
    if mode in (400, 422):
        assert "RETRIEVAL_ASSESSMENT_SCHEMA_REQUEST_REJECTED" in decision["missing_evidence"]
        assert event["http_status"] == mode
        assert all(b"private-provider-error" not in p.read_bytes() for p in [path, *assets.rglob("*.json")])
    elif mode in ("ignored", "wrong-quote"):
        assert "RETRIEVAL_ASSESSMENT_INVALID_RESPONSE" in decision["missing_evidence"]
    elif mode == "length":
        assert "RETRIEVAL_ASSESSMENT_TRUNCATED" in decision["missing_evidence"]
    else:
        assert "RETRIEVAL_ASSESSMENT_INVALID_RESPONSE" not in decision["missing_evidence"]
    assert discussions.load_discussion(path)["turns"][-1] == turn and not discussions.discussion_issues(path)


@pytest.mark.parametrize("version", [None, 1, "stale-v2"])
def test_d20_local_non_schema_profiles_keep_original_wire_contract(tmp_path, monkeypatch, version):
    path, v1 = _assessment_setup(tmp_path, monkeypatch)
    ref = v1 if version == 1 else None
    if version == "stale-v2":
        ref = dict(_assessment_ref(2), content_sha256="71d8730203f1f82595213b96ace25e414315b5c154c4a2217a99c72dc864e574")
    calls = []

    def respond(req, timeout):
        body = json.loads(req.data)
        calls.append(body)
        content = "General answer" if "tools" in body else json.dumps(
            _assessment_reply(json.loads(body["messages"][1]["content"])))
        return _FakeHTTPResp({"choices": [{"message": {"role": "assistant", "content": content},
                                           "finish_reason": "stop"}]})

    monkeypatch.setattr(provider_steps.urllib.request, "urlopen", respond)
    monkeypatch.setattr(experts, "get_provider", lambda _: experts.LocalLLMProvider())
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and len(calls) == (2 if version == 1 else 1)
    assert not any("response_format" in call for call in calls)
    if version == "stale-v2":
        assert "RETRIEVAL_PROFILE_UNAVAILABLE" in turn["retrieval_decisions"][0]["missing_evidence"]


def test_d20_cancel_local_schema_post_never_retries_or_settles_late(tmp_path, monkeypatch):
    import threading

    path, ref = _assessment_setup(tmp_path, monkeypatch, version=2)
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def respond(req, timeout):
        body = json.loads(req.data)
        calls.append(body)
        entered.set()
        release.wait(5)
        content = json.dumps(_quote_reply(json.loads(body["messages"][1]["content"])))
        exited.set()
        return _FakeHTTPResp({"choices": [{"message": {"role": "assistant", "content": content},
                                           "finish_reason": "stop"}]})

    def cancel():
        if entered.is_set():
            raise RuntimeError("cancelled")

    monkeypatch.setattr(provider_steps.urllib.request, "urlopen", respond)
    monkeypatch.setattr(experts, "get_provider", lambda _: experts.LocalLLMProvider())
    try:
        turn = _ask_theory(path, retrieval_assessment_profile_ref=ref, check_cancelled=cancel)
        assert entered.is_set() and turn["status"] == "cancelled"
        assert turn["budget_used"]["rounds"] == turn["budget_used"]["assessment_calls"] == 1
        assert not turn["citations"]["verified"] and not turn["capability_limits"]["semantic_relevance_assessed"]
    finally:
        release.set()
    assert exited.wait(1) and len(calls) == 1 and "response_format" in calls[0] and "tools" not in calls[0]
    assert not list((tmp_path / "assets").rglob("retrieval_trace_*.json"))
    assert discussions.load_discussion(path)["turns"][-1] == turn and not discussions.discussion_issues(path)


@pytest.mark.parametrize("adapter, response, finish", [
    (provider_steps.ChatToolsAdapter,
     {"choices": [{"finish_reason": "length", "message": {"tool_calls": [{"function": {}}]}}]}, "length"),
    (provider_steps.AnthropicMessagesAdapter,
     {"stop_reason": "max_tokens", "content": [{"type": "tool_use"}]}, "max_tokens"),
    (provider_steps.GeminiGenerateContentAdapter,
     {"candidates": [{"finishReason": "MAX_TOKENS"}]}, "MAX_TOKENS"),
])
def test_d20_token_limit_is_recorded_before_decoding_partial_wire_data(adapter, response, finish):
    provider = adapter(model="test", api_key="test", endpoint="https://example.invalid",
                       urlopen=lambda *_args, **_kwargs: _FakeHTTPResp(response))
    step = provider.step([{"role": "user", "content": "question"}], tools=[])
    assert step.finish_reason == finish and "토큰" in step.protocol_error
    assert not step.tool_calls and not step.final_text


@pytest.mark.parametrize("finish", ["length", "max_tokens", "MAX_TOKENS"])
@pytest.mark.parametrize("tool_call", [False, True])
def test_d20_token_limit_never_accepts_an_answer_or_runs_a_tool(tmp_path, monkeypatch, finish, tool_call):
    path, _ = _assessment_setup(tmp_path, monkeypatch)
    call = query_tools.ToolCallV1("cut", "knowledge_search", {"query": "contact"})
    step = provider_steps.ProviderStep(
        assistant_message={}, final_text=None if tool_call else "partial [근거: invented:id]",
        tool_calls=(call,) if tool_call else (), finish_reason=finish, usage={"completion_tokens": 512},
    )
    provider = _ScriptedToolProvider([step])
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path)
    assert turn["status"] == "failed" and not turn["reply"] and not turn["claims"]
    assert not turn["citations"]["verified"] and "토큰" in turn["error"]
    assert turn["budget_used"]["tool_calls"] == 0
    assert len(provider.seen_messages) == turn["budget_used"]["rounds"] == 1
    assets = tmp_path / "assets"
    trace = json.loads((assets / turn["tool_trace_ref"]["path"]).read_bytes())
    error = json.loads((assets / trace["events"][1]["path"]).read_bytes())
    assert error["status"] == "failed" and error["finish_reason"] == finish
    assert error["usage"] == {"completion_tokens": 512}
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("version", [1, 2])
def test_d20_token_limit_rejects_even_valid_assessment_and_preserves_answer_round(tmp_path, monkeypatch, version):
    path, ref = _assessment_setup(tmp_path, monkeypatch, version=version)

    class Provider(_ScriptedToolProvider):
        def step(self, messages, *, tools, **kwargs):
            if not tools:
                reply = _quote_reply if version == 2 else _assessment_reply
                valid = reply(json.loads(messages[1]["content"]))
                return provider_steps.ProviderStep(assistant_message={}, final_text=json.dumps(valid),
                                                   finish_reason="MAX_TOKENS", usage={"candidatesTokenCount": 512})
            return provider_steps.ProviderStep(assistant_message={}, final_text="General guidance", finish_reason="stop")

    monkeypatch.setattr(experts, "get_provider", lambda _id: Provider([]))
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and turn["reply"] == "General guidance"
    assert turn["budget_used"]["rounds"] == 2 and turn["budget_used"]["assessment_calls"] == 1
    assert not turn["capability_limits"]["semantic_relevance_assessed"]
    decision, = turn["retrieval_decisions"]
    assert decision["status"] == "insufficient"
    assert "RETRIEVAL_ASSESSMENT_TRUNCATED" in decision["missing_evidence"]
    assets = tmp_path / "assets"
    trace = json.loads((assets / turn["tool_trace_ref"]["path"]).read_bytes())
    event = json.loads((assets / trace["events"][1]["path"]).read_bytes())
    assert event["status"] == "failed" and event["finish_reason"] == "MAX_TOKENS"
    assert event["usage"] == {"candidatesTokenCount": 512}
    assert not discussions.discussion_issues(path)


class _PromptAssessor(experts.ExpertProvider):
    id = "prompt-test"
    name = "Prompt test"
    model = "prompt-test-model"

    def __init__(self, assess):
        self.prompts = []
        self.assess = assess

    def availability(self):
        return True, "ready"

    def discuss(self, prompt):
        self.prompts.append(prompt)
        if prompt.startswith("Assess whether"):
            return self.assess(json.loads(prompt.split("\n\n", 1)[1]))
        return "General answer"


@pytest.mark.parametrize("version", [1, 2])
def test_d20_no_implicit_calls_for_stale_deselected_or_missing_sources(tmp_path, monkeypatch, version):
    path, ref = _assessment_setup(tmp_path, monkeypatch, version=version)
    reply = _quote_reply if version == 2 else _assessment_reply
    provider = _PromptAssessor(lambda request: json.dumps(reply(request)))
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    first = _ask_theory(path, question="What is penalty stiffness?", retrieval_assessment_profile_ref=ref)
    assert first["budget_used"]["rounds"] == 2
    assert first["retrieval_decisions"][0]["status"] == "insufficient"
    assert "LANGUAGE_COVERAGE_UNVERIFIED" in first["retrieval_decisions"][0]["missing_evidence"]
    assert _ask_theory(path)["budget_used"]["rounds"] == 1
    assert _ask_theory(path, retrieval_assessment_profile_ref=None)["budget_used"]["rounds"] == 1
    assert discussions.load_discussion(path)["draft_context"]["retrieval_assessment_profile_ref"] is None
    bad_ref = dict(ref, content_sha256="a" * 64)
    stale = _ask_theory(path, retrieval_assessment_profile_ref=bad_ref)
    assert "RETRIEVAL_PROFILE_UNAVAILABLE" in stale["retrieval_decisions"][0]["missing_evidence"]
    none = _ask_theory(path, question="Radioss TYPE7", retrieval_assessment_profile_ref=ref)
    assert "RETRIEVAL_SOURCE_UNAVAILABLE" in none["retrieval_decisions"][0]["missing_evidence"]
    assert len(provider.prompts) == 6
    assert discussions.load_discussion(path)["turns"][0] == first
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("first_choice", [None, True, False], ids=["existing", "first-send", "first-deselect"])
def test_d20_expert_selector_roundtrip_and_explicit_deselection(tmp_path, monkeypatch, first_choice, version):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QFileDialog
    from apps.workbench_qt.expert_window import ExpertWindow

    app = QApplication.instance() or QApplication([])
    path, ref = _assessment_setup(tmp_path, monkeypatch, version=version)
    first_save = first_choice is not None
    if first_save:
        path = tmp_path / "first-question.json"
        choices = iter(["", str(path)])
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (next(choices), ""))
    reply = _quote_reply if version == 2 else _assessment_reply
    provider = _PromptAssessor(lambda request: json.dumps(reply(request)))
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    monkeypatch.setenv("CAELAB_UI_SETTINGS_PATH", str(tmp_path / "ui.ini"))
    settings = QSettings(str(tmp_path / "view.ini"), QSettings.IniFormat)
    enabled = first_choice is not False
    for first, select in [(True, enabled), (False, False)]:
        win = ExpertWindow(None if first_save and first else path, view_settings=settings)
        try:
            selector = win.retrieval_profile_combo
            if first:
                win.scope_combo.setCurrentIndex(win.scope_combo.findData("theory"))
                selector.setCurrentIndex(next(i for i in range(selector.count()) if selector.itemData(i) == ref))
            else:
                assert selector.currentData() == (ref if enabled else None)
                assert len(provider.prompts) == (2 if enabled else 1)
            if not select:
                selector.setCurrentIndex(0)
            win.question.setPlainText("penalty contact")
            if first_save and first:
                win.ask()  # Cancel the file dialog before retrying the same question.
                assert not win._operation and not provider.prompts and not path.exists()
                assert win.question.toPlainText() == "penalty contact"
                assert selector.currentData() == (ref if select else None)
            win.ask()
            deadline = time.monotonic() + 5.0
            while win._operation and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
            assert not win._operation
            saved = discussions.load_discussion(path)
            turn = saved["turns"][-1]
            assert turn["question"] == "penalty contact"
            assert turn["budget_used"]["rounds"] == (2 if select else 1)
            assert turn["budget_used"].get("assessment_calls", 0) == int(select)
            assert saved["draft_context"]["question_scope"] == "theory"
            assert saved["draft_context"]["template_id"] == "theory"
            assert saved["draft_context"]["retrieval_assessment_profile_ref"] == (ref if select else None)
        finally:
            _dispose_expert_window(app, win)
    assert len(provider.prompts) == (3 if enabled else 2) and not discussions.discussion_issues(path)


@pytest.mark.parametrize("mode", ["unknown", "outside", "duplicate", "extra", "secret", "failed"])
def test_d20_failed_or_invalid_assessment_counts_without_granting_support(tmp_path, monkeypatch, mode):
    path, ref = _assessment_setup(tmp_path, monkeypatch)
    def invalid(request):
        result = _assessment_reply(request)
        if mode == "failed":
            raise RuntimeError("Bearer failure-secret")
        if mode == "secret":
            result["limitations"] = ["Bearer failure-secret"]
        elif mode == "unknown":
            result["checks"][0]["requirement_id"] = "unknown"
        elif mode == "outside":
            result["checks"][0]["quoted_spans"][0]["end"] = 1000000
        elif mode == "duplicate":
            return '{"type":"bad",' + json.dumps(result)[1:]
        elif mode == "extra":
            result["decision"] = "supported"
        return json.dumps(result)
    provider = _PromptAssessor(invalid)
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and turn["reply"] == "General answer"
    assert len(provider.prompts) == turn["budget_used"]["rounds"] == 2
    assert turn["capability_limits"]["semantic_relevance_assessed"] is False
    decision, = turn["retrieval_decisions"]
    code = "RETRIEVAL_ASSESSMENT_FAILED" if mode == "failed" else "RETRIEVAL_ASSESSMENT_INVALID_RESPONSE"
    assert decision["status"] == "insufficient" and code in decision["missing_evidence"]
    assert not discussions.discussion_issues(path)
    for file in (path, *(tmp_path / "assets").rglob("*.json")):
        assert "failure-secret" not in file.read_text(encoding="utf-8")


@pytest.mark.parametrize("version", [1, 2])
def test_d20_assessment_and_answer_share_round_limit(tmp_path, monkeypatch, version):
    path, ref = _assessment_setup(tmp_path, monkeypatch, version=version)
    search = provider_steps.ProviderStep(
        assistant_message={"role": "assistant", "content": ""},
        tool_calls=(query_tools.ToolCallV1("search", "knowledge.search", {"query": "contact"}),),
    )
    provider = _ScriptedToolProvider([provider_steps.ProviderStep(assistant_message={}, final_text="invalid"),
                                     search, search, search, search])
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "failed"
    assert len(provider.seen_messages) == turn["budget_used"]["rounds"] == 4
    assert turn["budget_used"]["tool_calls"] == 3 and turn["budget_used"]["assessment_calls"] == 1
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("original,filters,missing", [
    ("Radioss TYPE7 contact", {"solver": "calculix"}, "SOLVER_MISMATCH"),
    ("Radioss TYPE7 contact", {}, "SOLVER_MISMATCH"),
    ("CalculiX 2.23 penalty contact", {"solver": "calculix"}, "EDITION_COVERAGE_INSUFFICIENT"),
    ("CalculiX 2.23 penalty contact", {"edition": "2.22"}, "EDITION_COVERAGE_INSUFFICIENT"),
    ("Compare CalculiX 2.23 and Radioss 2.22 contact", {"solver": "calculix", "edition": "2.22"},
     "EDITION_COVERAGE_INSUFFICIENT"),
])
def test_d20_supplemental_search_cannot_expand_original_solver_edition_pairs(
        tmp_path, monkeypatch, original, filters, missing):
    path, ref = _assessment_setup(tmp_path, monkeypatch, version=2)
    index, _ = corpus.load_corpus_bundle(tmp_path / "corpus_idx")
    hidden = index.chunks[0].corpus_chunk
    call = query_tools.ToolCallV1("cross", "knowledge.search", {"query": "penalty contact", **filters})
    provider = _ScriptedToolProvider([
        provider_steps.ProviderStep(assistant_message={"role": "assistant"}, tool_calls=(call,)),
        provider_steps.ProviderStep(assistant_message={}, final_text=f"Claim [근거: {hidden.citation}]"),
    ])
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, original, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and turn["budget_used"]["rounds"] == 2
    assert turn["budget_used"]["assessment_calls"] == 0 and turn["budget_used"]["tool_calls"] == 1
    assert not turn["provided_materials"]
    assert turn["citations"] == {"shown_ids": [], "unverified": [hidden.citation], "verified": []}
    assert missing in turn["retrieval_decisions"][0]["missing_evidence"]
    tool = json.loads(provider.seen_messages[1][-1]["content"])
    assert not tool["evidence_refs"] and not tool["data"]["hits"]
    assert all(hidden.text not in (msg.get("content") or "") for batch in provider.seen_messages for msg in batch)
    assert discussions.load_discussion(path)["turns"][-1] == turn
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("source_id", ["solver.manual", "해석기.매뉴얼", "legacy-source"])
def test_d20_citation_tags_round_trip_exact_unicode_and_punctuation(tmp_path, monkeypatch, source_id):
    built, manifest = _make_sample_corpus(tmp_path, approved=True)
    data = json.loads(manifest.read_bytes())
    data["sources"][0]["source_id"] = source_id
    manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    corpus.build_corpus(manifest, output_root=built)
    index, _ = corpus.load_corpus_bundle(built)
    cid = index.chunks[0].corpus_chunk.citation
    unknown = f"{source_id}:missing.조각"
    reply = f"Claim [근거: {cid}] [근거: {unknown}]"
    provider = _ScriptedToolProvider([provider_steps.ProviderStep(assistant_message={}, final_text=reply)])
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(built))
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    path = tmp_path / "discussion.json"
    discussions.create_discussion(path)
    turn = _ask_theory(path)
    assert turn["status"] == "completed" and f"[근거: {cid}]" in provider.seen_messages[0][1]["content"]
    assert turn["citations"] == {"shown_ids": [cid], "verified": [cid], "unverified": [unknown]}
    assert turn["claims"][0]["citation_ids"] == [cid] and turn["claims"][0]["support"] == "not_assessed"
    assert not discussions.discussion_issues(path)


def _initial_search_miss(monkeypatch):
    # Isolate recovery from an empty initial ranking. The real tool still searches
    # the pinned corpus and must not rely on a cross-solver leak to obtain a hit.
    monkeypatch.setattr(experts, "search_knowledge_result",
                        lambda *a, **kw: experts.KnowledgeSearchResult("no_material", []))


@pytest.mark.parametrize("empty_searches", [0, 2])
def test_d20_judges_new_tool_results_against_original_question_and_reserves_answer(
        tmp_path, monkeypatch, empty_searches):
    path, ref = _assessment_setup(tmp_path, monkeypatch)
    _initial_search_miss(monkeypatch)
    original = "What is penalty stiffness?"
    requests = []

    class Provider(_ScriptedToolProvider):
        def step(self, messages, *, tools, **kwargs):
            # A different configured index must not replace the pinned input during tool use.
            monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(tmp_path / "nonexistent"))
            requests.append(messages)
            if len(requests) <= empty_searches + 1:
                solver = "radioss" if len(requests) <= empty_searches else "calculix"
                call = query_tools.ToolCallV1(str(len(requests)), "knowledge.search",
                                              {"query": "penalty contact", "solver": solver})
                return provider_steps.ProviderStep(assistant_message={"role": "assistant", "content": ""},
                                                   tool_calls=(call,))
            if not tools:
                payload = json.loads(messages[1]["content"])
                return provider_steps.ProviderStep(assistant_message={}, final_text=json.dumps(_assessment_reply(payload)))
            return provider_steps.ProviderStep(assistant_message={}, final_text="General answer")

    monkeypatch.setattr(experts, "get_provider", lambda _id: Provider([]))
    turn = _ask_theory(path, original, retrieval_assessment_profile_ref=ref)
    assert turn["status"] == "completed" and turn["reply"] == "General answer"
    assert len(requests) == turn["budget_used"]["rounds"] == (4 if empty_searches else 3)
    assert turn["budget_used"]["assessment_calls"] == (0 if empty_searches else 1)
    decision = turn["retrieval_decisions"][0]
    assert decision["status"] == "insufficient"
    if empty_searches:
        assert "RETRIEVAL_ASSESSMENT_BUDGET_EXHAUSTED" in decision["missing_evidence"]
    else:
        assert json.loads(requests[1][1]["content"])["question"] == original
        assert "LANGUAGE_COVERAGE_UNVERIFIED" in decision["missing_evidence"]
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("role", ["interpretation", "convergence"])
def test_d20_manual_input_never_reaches_literature_assessor(tmp_path, monkeypatch, role):
    path, ref = _assessment_setup(tmp_path, monkeypatch)
    model = tmp_path / "private.inp"
    model.write_text("** private-model-tag\n", encoding="utf-8")
    evidence = import_file_evidence(tmp_path / "assets", files={"input": model}, solver_id="calculix")
    doc = discussions.attach_evidence(path, evidence, expected_revision=0)
    provider = _PromptAssessor(lambda request: json.dumps(_assessment_reply(request)))
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = Workbench().ask_expert_discussion(
        path, "penalty contact", template_id=role, question_scope="case_analysis",
        evidence_id=evidence["id"], retrieval_assessment_profile_ref=ref, expected_revision=doc["revision"],
    )["turns"][-1]
    assert turn["status"] == "completed" and not turn.get("run_id")
    if role == "interpretation":
        assert len(provider.prompts) == 1 and not turn["retrieval_decisions"]
    else:
        assert len(provider.prompts) == 2
        assert "private-model-tag" not in provider.prompts[0] and "private-model-tag" in provider.prompts[1]
    assert not discussions.discussion_issues(path)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("stop", ["cancelled", "timed_out"])
def test_d20_interrupt_during_assessment_does_not_launch_answer_or_save_late_result(tmp_path, monkeypatch, stop, version):
    import threading
    path, ref = _assessment_setup(tmp_path, monkeypatch, version=version)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    def held(request):
        entered.set()
        release.wait(5)
        exited.set()
        return json.dumps(_quote_reply(request) if version == 2 else _assessment_reply(request))
    provider = _PromptAssessor(held)
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    def cancel():
        if stop == "cancelled" and entered.is_set():
            raise RuntimeError("cancelled")
    monkeypatch.setattr(discussions, "PROVIDER_TIMEOUT_SECONDS", 0.2)
    try:
        turn = _ask_theory(path, retrieval_assessment_profile_ref=ref, check_cancelled=cancel)
        assert entered.is_set() and turn["status"] == stop
        assert turn["budget_used"]["rounds"] == turn["budget_used"]["assessment_calls"] == 1
        assert turn["capability_limits"]["semantic_relevance_assessed"] is False
        assert turn["retrieval_decisions"][0]["status"] == "insufficient"
        assert not discussions.discussion_issues(path)
    finally:
        release.set()
    assert exited.wait(1) and len(provider.prompts) == 1
    assert not list((tmp_path / "assets").rglob("retrieval_trace_*.json"))
    assert discussions.load_discussion(path)["turns"][-1] == turn


@pytest.mark.parametrize("stop", ["cancelled", "timed_out"])
def test_d20_interrupt_after_tool_preserves_dispatch_and_never_commits_late_assessment(
        tmp_path, monkeypatch, stop):
    import threading

    path, ref = _assessment_setup(tmp_path, monkeypatch)
    _initial_search_miss(monkeypatch)
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    calls = []

    class Provider(_ScriptedToolProvider):
        def step(self, messages, *, tools, **kwargs):
            calls.append(bool(tools))
            if tools:
                search = query_tools.ToolCallV1("recovered", "knowledge.search",
                                                {"query": "penalty contact", "solver": "calculix"})
                return provider_steps.ProviderStep(assistant_message={"role": "assistant", "content": ""},
                                                   tool_calls=(search,))
            payload = json.loads(messages[1]["content"])
            entered.set()
            release.wait(5)
            exited.set()
            return provider_steps.ProviderStep(assistant_message={}, final_text=json.dumps(_assessment_reply(payload)))

    def cancel():
        if stop == "cancelled" and entered.is_set():
            raise RuntimeError("cancelled")

    monkeypatch.setattr(experts, "get_provider", lambda _id: Provider([]))
    monkeypatch.setattr(discussions, "PROVIDER_TIMEOUT_SECONDS", 0.5)
    assets = tmp_path / "assets"
    try:
        turn = _ask_theory(path, "CalculiX 2.22 contact", retrieval_assessment_profile_ref=ref, check_cancelled=cancel)
        assert entered.is_set() and turn["status"] == stop and not turn["reply"]
        assert turn["budget_used"]["tool_calls"] == turn["budget_used"]["assessment_calls"] == 1
        assert turn["budget_used"]["rounds"] == 2
        trace = json.loads((assets / turn["tool_trace_ref"]["path"]).read_text(encoding="utf-8"))
        assert trace["tool_call_count"] == 1 and trace["budget_used"] == turn["budget_used"]
        events = [json.loads((assets / item["path"]).read_text(encoding="utf-8")) for item in trace["events"]]
        tool, assessment = events[1:-1]
        assert tool["round"] == 1 and tool["stage"] == "tool_dispatch"
        assert tool["status"] == "completed" and tool["call"]["call_id"] == "recovered"
        assert tool["provenance"]["source_hashes"]
        assert tool["evidence_refs"] == [] and tool["answer_rounds"] == []
        hit, = tool["collected_refs"]
        verified = discussions.verified_turn_trace(discussions.load_discussion(path), turn, assets)
        material, = verified["collected_literature"]
        assert material["citation_id"] == hit["citation"]
        assert material["document_sha256"] == hit["document_sha256"]
        assert material["text_sha256"] == hit["text_sha256"] == hashlib.sha256(material["text"].encode()).hexdigest()
        assert "penalty stiffness" in material["text"]
        assert material["edition"] == "2.22" and material["line_start"] <= material["line_end"]
        assert turn["evidence_sources"] == [] and turn["provided_materials"] == []
        assert turn["citations"] == {"shown_ids": [], "verified": [], "unverified": []}
        assert not turn["claims"] and not turn["capability_limits"]["semantic_relevance_assessed"]
        assert turn["retrieval_decisions"][-1]["status"] == "insufficient"
        assert trace["chunks"] == verified["chunks"] == []
        assert verified["literature_delivery"]["deliveries"] == []
        chunk_ref = turn["literature_delivery_ref"]
        assert trace["literature_delivery_ref"] == chunk_ref
        chunk_path = assets / chunk_ref["path"]
        assert json.loads(chunk_path.read_bytes())["collection"] == [material]
        assert hashlib.sha256(chunk_path.read_bytes()).hexdigest() == chunk_ref["sha256"]
        assert assessment["round"] == 2 and assessment["stage"] == "retrieval_assessment"
        assert assessment["status"] == stop and "assessment_trace_ref" not in assessment
        assert "RETRIEVAL_ASSESSMENT_INTERRUPTED" in turn["retrieval_decisions"][-1]["missing_evidence"]
        assert not discussions.discussion_issues(path)
    finally:
        release.set()
    assert exited.wait(1) and calls == [True, False]
    assert not list(assets.rglob("retrieval_trace_*.json"))
    monkeypatch.delenv("CAELAB_CORPUS_INDEX_DIR")
    assert discussions.load_discussion(path)["turns"][-1] == turn
    assert not discussions.discussion_issues(path)
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPlainTextEdit
    from apps.workbench_qt.expert_window import ExpertWindow

    app = QApplication.instance() or QApplication([])
    wb = Workbench()
    monkeypatch.setenv("CAELAB_EXPERT_SETTINGS_PATH", str(tmp_path / "expert.ini"))
    win = ExpertWindow(path, workbench=wb, view_settings=QSettings(str(tmp_path / "v.ini"), QSettings.IniFormat))
    views = []

    def inspect(dialog):
        from trace_wait import wait_for_trace
        wait_for_trace(dialog)
        views.append((dialog.findChild(QLabel, "trace_verification_badge").text(),
                      dialog.findChild(QPlainTextEdit, "trace_detail_view").toPlainText()))
        return QDialog.Accepted

    monkeypatch.setattr(QDialog, "exec", inspect)
    try:
        win.wait_for_asset_verification()
        win.show_trace_drawer()
        detail = views[-1][1]
        quoted = [line.removeprefix("│ ") for line in detail.splitlines() if line.startswith("│ ")]
        assert quoted == material["text"].splitlines() and material["citation_id"] in detail
        assert material["text_sha256"] in detail and "제공된 ID: []" in detail
        assert material["edition"] in detail and f"{material['line_end']}행" in detail
        assert "insufficient" in detail
        chunk_path.write_bytes(chunk_path.read_bytes().replace(b"penalty stiffness", b"altered stiffness"))
        assert discussions.discussion_issues(path)
        win.show_trace_drawer()
        badge, detail = views[-1]
        assert "무결성 확인 실패" in badge
        assert "penalty stiffness" not in detail and "altered stiffness" not in detail
        assert calls == [True, False]
    finally:
        _dispose_expert_window(app, win)
        wb.close()


def test_d20_unapproved_alias_cannot_borrow_a_review_by_hash(tmp_path, monkeypatch):
    path, ref = _assessment_setup(tmp_path, monkeypatch)
    manifest_path = tmp_path / "corpus_src" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sources"].append(dict(manifest["sources"][0], source_id="alias", review_status="unreviewed",
                                    local_relative_path="alias.md"))
    (manifest_path.parent / "alias.md").write_bytes((manifest_path.parent / "calculix_contact.md").read_bytes())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    corpus.build_corpus(manifest_path, output_root=tmp_path / "aliases")
    monkeypatch.setenv("CAELAB_CORPUS_INDEX_DIR", str(tmp_path / "aliases"))

    def assess(request):
        request["candidates"].sort(key=lambda c: c["candidate_id"])
        assert request["candidates"][0]["candidate_id"].startswith("alias:")
        return json.dumps(_assessment_reply(request))

    provider = _PromptAssessor(assess)
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref)
    decision, = turn["retrieval_decisions"]
    assert turn["capability_limits"]["semantic_relevance_assessed"]
    assert {m["review_status"] for m in turn["provided_materials"]} == {"approved", "unreviewed"}
    assert decision["status"] == "insufficient" and not decision["source_review_refs"]
    assert not discussions.discussion_issues(path)


def test_d20_cancellation_while_settling_cannot_commit_assessment_or_answer(tmp_path, monkeypatch):
    path, ref = _assessment_setup(tmp_path, monkeypatch)
    provider = _PromptAssessor(lambda request: json.dumps(_assessment_reply(request)))
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    write = discussions._write_immutable_request_json
    cancelled = False

    def intercept(*args):
        nonlocal cancelled
        artifact = write(*args)
        if artifact["role"] == "source_review":
            cancelled = True
        return artifact

    def cancel():
        if cancelled:
            raise RuntimeError("cancelled during settlement")

    monkeypatch.setattr(discussions, "_write_immutable_request_json", intercept)
    turn = _ask_theory(path, retrieval_assessment_profile_ref=ref, check_cancelled=cancel)
    assert turn["status"] == "cancelled" and len(provider.prompts) == 1
    assert turn["retrieval_decisions"][0]["status"] == "insufficient"
    assert not turn["capability_limits"]["semantic_relevance_assessed"]
    assert not list((tmp_path / "assets").rglob("retrieval_trace_*.json"))
    assert not discussions.discussion_issues(path)


def test_d20_changed_document_rejects_settlement_before_writing(tmp_path, monkeypatch):
    path, ref = _assessment_setup(tmp_path, monkeypatch)

    def stale_response(request):
        changed = json.loads(path.read_text(encoding="utf-8"))
        changed["revision"] += 1
        changed["title"] = "externally edited"
        path.write_text(json.dumps(changed), encoding="utf-8")
        return json.dumps(_assessment_reply(request))

    provider = _PromptAssessor(stale_response)
    monkeypatch.setattr(experts, "get_provider", lambda _id: provider)
    with pytest.raises(discussions.DiscussionConflict):
        _ask_theory(path, retrieval_assessment_profile_ref=ref)
    assert len(provider.prompts) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["title"] == "externally edited"
    assert not list((tmp_path / "assets").rglob("retrieval_trace_*.json"))
    assert not list((tmp_path / "assets").rglob("source_review_*.json"))
