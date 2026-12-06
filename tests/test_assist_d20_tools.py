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
def _make_sample_corpus(tmp_path: Path) -> tuple[Path, Path]:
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
    store = RunStore(tmp_path / "store")
    run_id = "1" * 32
    workdir = store.root / run_id
    (workdir / "results").mkdir(parents=True)
    vtu_data = _vtu_bytes()
    (workdir / "results/selected.vtu").write_bytes(vtu_data)
    (workdir / "model.inp").write_text("** test", encoding="utf-8")
    run = NativeRun(
        id=run_id,
        node_id="node-1",
        workdir=workdir,
        solver_id="calculix",
        state="completed",
        parse_state="readable",
        input_path=str(workdir / "model.inp"),
        input_revision="a" * 64,
        units={"length": "mm", "force": "N"},
        unit_source="declared",
        snapshot={"artifacts": {"results/selected.vtu": hashlib.sha256(vtu_data).hexdigest()}},
        result={"frames": []},
        finished_at=utc_now(),
        returncode=0,
    )
    store.write(run)

    mgr = JobManager()
    try:
        plan = operations.plan_conversion(store, run_id, "VTU-1", frame_ids=["results/selected.vtu"])
        submitted = operations.submit_conversion(mgr, store, plan)
        deadline = time.monotonic() + 10.0
        receipt = submitted
        while receipt["state"] not in operations.TERMINAL_OPERATIONS and time.monotonic() < deadline:
            receipt = operations.operation_snapshot(mgr, store, run_id, receipt["id"])
            time.sleep(0.02)
        assert receipt["state"] == "completed", receipt.get("error")
    finally:
        assert mgr.close(timeout=10)

    ev = capture_run_evidence(run, store.root / "discussions/t1/assets")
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
        win._cancel.set()
        win.close()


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
