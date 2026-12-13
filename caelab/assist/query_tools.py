"""Bounded read-only CAE query tools (cae-read-v1) for grounded expert tool-calling."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any

from ..artifact_refs import NumericResultV1, ResultRefV1, canonical_json_bytes, canonical_sha256
from ..native import operations, result_adapters
from ..native.operations import ResultError
from ..native.run_store import RunStore
from . import corpus as corpus_mod
from . import knowledge
from .contracts import (
    CorpusChunkSpec,
    QueryPlan,
    RetrievalDecisionV1,
    RoleReadPolicyV1,
)
from .query_language import normalize_solver

TOOL_SCHEMA_VERSION = "cae-read-v1"
CAE_READ_POLICY_V1_ID = TOOL_SCHEMA_VERSION

PREP_BUDGET_SECONDS = 20.0
PROVIDER_BUDGET_SECONDS = 60.0
OVERALL_BUDGET_SECONDS = 85.0

AUTO_REVIEW_OVERALL_SECONDS = 170.0
AUTO_REVIEW_PROVIDER_SECONDS = 120.0
AUTO_REVIEW_MAX_CALLS = 12

MAX_TOOL_ROUNDS = 4
MAX_TOOL_CALLS_TOTAL = 6
MAX_TOOL_CALLS_PER_ROUND = 3

MAX_PROMPT_CHARS = 60_000
MAX_RESULT_CHARS = 20_000
MAX_VALUES_LIMIT = 1000
_FILE_SOURCES = {
    "input": "model_summary", "include": "model_summary",
    "execution_input": "model_summary", "execution_include": "model_summary",
    "dat": "result_summary", "frd": "result_summary", "exchange": "result_summary",
    "log": "solver_log",
}
MAX_ACTION_MESSAGE_BYTES = 32 * 1024

CANONICAL_TOOL_NAMES = (
    "knowledge.search",
    "evidence.describe",
    "evidence.query_field",
)

TOOL_ALIASES: dict[str, str] = {
    "knowledge.search": "knowledge.search",
    "knowledge_search": "knowledge.search",
    "evidence.describe": "evidence.describe",
    "evidence_describe": "evidence.describe",
    "evidence.query_field": "evidence.query_field",
    "evidence_query_field": "evidence.query_field",
}

WIRE_TOOL_NAMES: dict[str, str] = {
    "knowledge.search": "knowledge_search",
    "evidence.describe": "evidence_describe",
    "evidence.query_field": "evidence_query_field",
}

_DECLARED_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "knowledge_search",
            "description": (
                "Search offline CAE literature when the initial passages need supplementing. "
                "Use query alone unless the question specifies a solver or edition. "
                "Keep all user constraints. Never guess filter values."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Technical search query in Korean or English.",
                    },
                    "solver": {
                        "type": "string",
                        "description": "Optional exact solver ID from solver_scope, never a source ID or title.",
                    },
                    "edition": {
                        "type": "string",
                        "description": "Optional exact edition value, never a manual title or section.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "description": "Maximum chunks to return (1-10, default 5).",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "evidence_describe",
            "description": (
                "Describe attached analysis evidence metadata, units, files, "
                "role-allowed excerpts, native_dataset and derived RunStore datasets. "
                "For CalculiX set total_force use section=summary and read dat_totals.sets by x/y/z. "
                "These are the last DAT frame's raw global force totals, independent of the selected FRD frame."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "section": {
                        "type": "string",
                        "enum": ["overview", "summary", "model", "log", "datasets", "files"],
                        "description": "Section of attached evidence to inspect.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "evidence_query_field",
            "description": (
                "Read nodal values on the exact attached CalculiX frame. Check evidence_describe "
                "for native-vtu or a matching VTU-1 operation. Unknown units are diagnostic only. "
                "This tool cannot read DAT set totals. Use evidence_describe(section=summary) for total_force."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "dataset_id": {
                        "type": "string",
                        "description": "native-vtu or a queryable operation or dataset ID from evidence_describe.",
                    },
                    "field_id": {
                        "type": "string",
                        "description": "Physical field identifier present in the dataset.",
                    },
                    "component": {
                        "type": "string",
                        "description": "DISP axis x/y/z or D1/D2/D3. Use vector for norm. Omit for scalars.",
                    },
                    "operator": {
                        "type": "string",
                        "enum": ["values", "identity", "norm", "max", "min", "mean"],
                        "description": "Default values. Mean is the arithmetic mean of finite nodal values.",
                    },
                    "selection": {
                        "type": "object",
                        "properties": {
                            "ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1},
                            "kind": {"type": "string", "enum": ["node_ids"]},
                        },
                        "required": ["ids"],
                        "additionalProperties": False,
                        "description": "Optional original node IDs. Omit to use all nodes.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 1000,
                        "description": "Maximum numeric values to serialize (1-1000).",
                    },
                },
                "required": ["dataset_id", "field_id"],
                "additionalProperties": False,
            },
        },
    },
)

TOOL_DECLARATIONS_V1: list[dict[str, Any]] = [dict(item) for item in _DECLARED_TOOLS]
TOOL_SCHEMA_SHA256: str = canonical_sha256(
    {"schema_version": TOOL_SCHEMA_VERSION, "tools": TOOL_DECLARATIONS_V1},
    exclude_keys=(),
)


def normalize_tool_name(name: Any) -> str | None:
    """Resolve canonical dotted tool name from dotted or wire underscore aliases."""
    if not isinstance(name, str):
        return None
    return TOOL_ALIASES.get(name.strip())


def _is_plain_int(value: Any) -> bool:
    return type(value) is int


def _sanitize_json_value(value: Any, *, context: str = "value") -> Any:
    """Reject NaN/Inf floats and normalize mappings/sequences cleanly."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float rejected in {context}")
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"Mapping key must be str in {context}")
            out[k] = _sanitize_json_value(v, context=f"{context}.{k}")
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item, context=f"{context}[]") for item in value]
    raise ValueError(f"Unsupported JSON type {type(value).__name__} in {context}")


def _truncate_text(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    suffix = "\n... [절단됨]"
    keep = max(0, limit - len(suffix))
    return text[:keep] + suffix, True


def _check_deadline(
    *,
    deadline: float | None = None,
    check_cancelled: Callable[[], Any] | None = None,
) -> None:
    if check_cancelled is not None:
        if check_cancelled() is True:
            raise RuntimeError("cancelled")
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("deadline elapsed")


@dataclass(frozen=True)
class ToolCallV1:
    """Normalized bounded tool invocation matching ToolCallV1."""

    call_id: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.call_id, str) or not self.call_id.strip():
            raise ValueError("ToolCallV1.call_id must be a nonempty string")
        if not isinstance(self.tool_name, str) or not self.tool_name.strip():
            raise ValueError("ToolCallV1.tool_name must be a nonempty string")
        if not isinstance(self.arguments, Mapping):
            raise ValueError("ToolCallV1.arguments must be a mapping")
        sanitized = _sanitize_json_value(dict(self.arguments), context="ToolCallV1.arguments")
        object.__setattr__(self, "arguments", sanitized)

    @property
    def canonical_name(self) -> str | None:
        return normalize_tool_name(self.tool_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "arguments": dict(self.arguments),
        }

    @classmethod
    def from_wire(
        cls,
        *,
        call_id: str,
        name: str,
        raw_arguments: str | Mapping[str, Any] | None,
    ) -> ToolCallV1:
        """Parse OpenAI/structured tool call payload safely without trusting JSON blindly."""
        if isinstance(raw_arguments, Mapping):
            args = dict(raw_arguments)
        elif raw_arguments is None or (isinstance(raw_arguments, str) and not raw_arguments.strip()):
            args = {}
        elif isinstance(raw_arguments, str):
            def _reject_const(c: str) -> Any:
                raise ValueError(f"Non-finite constant in tool arguments: {c!r}")
            def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                out: dict[str, Any] = {}
                for k, v in pairs:
                    if k in out:
                        raise ValueError(f"Duplicate JSON key in tool arguments: {k!r}")
                    out[k] = v
                return out
            parsed = json.loads(raw_arguments, object_pairs_hook=_no_dups, parse_constant=_reject_const)
            if not isinstance(parsed, dict):
                raise ValueError("Tool arguments JSON must decode to an object")
            args = parsed
        else:
            raise ValueError("Tool arguments must be string or mapping")
        return cls(call_id=call_id, tool_name=name, arguments=args)


@dataclass(frozen=True)
class ToolResultV1:
    """Host-executed tool output bound to provenance, error envelope, and size limits."""

    call_id: str
    status: str
    data: Any
    error: dict[str, Any] | None
    evidence_refs: list[dict[str, Any]]
    provenance: dict[str, Any]
    limits: dict[str, Any]
    elapsed_ms: float

    def __post_init__(self) -> None:
        if self.status not in {"ok", "partial", "error"}:
            raise ValueError(f"Invalid ToolResultV1.status: {self.status!r}")
        if self.error is not None:
            if not isinstance(self.error, Mapping):
                raise ValueError("ToolResultV1.error must be mapping or None")
            code = self.error.get("code")
            msg = self.error.get("message")
            retryable = self.error.get("retryable")
            if not isinstance(code, str) or not code:
                raise ValueError("ToolResultV1.error.code must be nonempty str")
            if not isinstance(msg, str):
                raise ValueError("ToolResultV1.error.message must be str")
            if type(retryable) is not bool:
                raise ValueError("ToolResultV1.error.retryable must be bool")
        _sanitize_json_value(self.data, context="ToolResultV1.data")
        _sanitize_json_value(self.provenance, context="ToolResultV1.provenance")
        _sanitize_json_value(self.limits, context="ToolResultV1.limits")

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "status": self.status,
            "data": self.data,
            "error": dict(self.error) if self.error is not None else None,
            "evidence_refs": list(self.evidence_refs),
            "provenance": dict(self.provenance),
            "limits": dict(self.limits),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
        }

    def to_bounded_json(self, max_chars: int = MAX_RESULT_CHARS) -> tuple[str, bool]:
        """Serialize strictly without NaN/Inf, bounding to max_chars as valid JSON."""
        payload = self.to_dict()
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if len(raw) <= max_chars:
            return raw, False
        # Shrink chunk texts / value arrays / error messages structurally before fallback.
        shrunk = dict(payload)
        limits = dict(shrunk["limits"])
        limits["truncated"] = True
        shrunk["limits"] = limits
        data = shrunk.get("data")
        if isinstance(data, dict):
            data = dict(data)
            if isinstance(data.get("values"), list) and len(data["values"]) > 50:
                data["values"] = data["values"][:50]
                for key in ("entity_ids", "validity"):
                    if isinstance(data.get(key), list):
                        data[key] = data[key][:50]
                if isinstance(data.get("sample_coordinates"), list):
                    data["sample_coordinates"] = data["sample_coordinates"][:50]
            if isinstance(data.get("hits"), list):
                trimmed_hits = []
                for hit in data["hits"]:
                    item = dict(hit)
                    if isinstance(item.get("text"), str) and len(item["text"]) > 400:
                        item["text"], _ = _truncate_text(item["text"], 400)
                    trimmed_hits.append(item)
                data["hits"] = trimmed_hits
            for text_key, cap in (("excerpt", 1000), ("summary_text", 2000), ("model_text", 2000), ("log_tail", 2000)):
                if isinstance(data.get(text_key), str) and len(data[text_key]) > cap:
                    data[text_key], _ = _truncate_text(data[text_key], cap)
            shrunk["data"] = data
        if isinstance(shrunk.get("error"), dict):
            err = dict(shrunk["error"])
            if isinstance(err.get("message"), str) and len(err["message"]) > 1000:
                err["message"], _ = _truncate_text(err["message"], 1000)
            shrunk["error"] = err
        raw = json.dumps(shrunk, ensure_ascii=False, allow_nan=False)
        if len(raw) <= max_chars:
            return raw, True

        bounded_error: dict[str, Any] | None = None
        if isinstance(self.error, Mapping):
            bounded_error = {}
            if "code" in self.error:
                bounded_error["code"] = self.error["code"]
            if isinstance(self.error.get("message"), str):
                bounded_error["message"], _ = _truncate_text(self.error["message"], 500)
        fallback: dict[str, Any] = {
            "call_id": self.call_id,
            "status": "partial" if self.status == "ok" else self.status,
            "data": {"notice": "도구 응답 크기가 cae-read-v1 상한(20000자)을 초과하여 요약만 반환합니다."},
            "error": bounded_error,
            "evidence_refs": list(self.evidence_refs)[:10],
            "provenance": dict(self.provenance),
            "limits": {**limits, "truncated": True},
            "elapsed_ms": round(float(self.elapsed_ms), 3),
        }
        fb_raw = json.dumps(fallback, ensure_ascii=False, allow_nan=False)
        if len(fb_raw) <= max_chars:
            return fb_raw, True
        for drop_key in ("evidence_refs", "provenance"):
            fallback.pop(drop_key, None)
            fb_raw = json.dumps(fallback, ensure_ascii=False, allow_nan=False)
            if len(fb_raw) <= max_chars:
                return fb_raw, True
        minimal = {
            "call_id": str(self.call_id)[:64],
            "status": "partial" if self.status == "ok" else self.status,
            "error": {"code": bounded_error.get("code")} if bounded_error and "code" in bounded_error else None,
            "limits": {"truncated": True},
        }
        fb_raw = json.dumps(minimal, ensure_ascii=False, allow_nan=False)
        if len(fb_raw) <= max_chars:
            return fb_raw, True
        tiny = json.dumps({"truncated": True}, ensure_ascii=False)
        return (tiny if len(tiny) <= max_chars else "{}"), True


def filter_tool_declarations(
    *,
    question_scope: str,
    role_policy: RoleReadPolicyV1,
    has_evidence: bool,
) -> list[dict[str, Any]]:
    """Return ONLY wire tool schemas authorized by question_scope and role_policy."""
    allowed_wire: set[str] = set()
    allowed_tools = set(role_policy.allowed_query_tools)
    allowed_sources = set(role_policy.allowed_evidence_sources)
    if "knowledge.search" in allowed_tools and "knowledge" in allowed_sources:
        allowed_wire.add(WIRE_TOOL_NAMES["knowledge.search"])
    if question_scope == "case_analysis" and has_evidence:
        if "evidence.describe" in allowed_tools and (
            {"model_summary", "result_summary", "solver_log"} & allowed_sources
        ):
            allowed_wire.add(WIRE_TOOL_NAMES["evidence.describe"])
        if ("evidence.query_field" in allowed_tools and "result_summary" in allowed_sources
                and role_policy.allowed_result_projections):
            allowed_wire.add(WIRE_TOOL_NAMES["evidence.query_field"])
    return [
        dict(decl)
        for decl in _DECLARED_TOOLS
        if decl["function"]["name"] in allowed_wire
    ]


def field_tool_result(numeric, projection_id, *, call_id, operator, op_id, cap, provenance, elapsed_ms):
    """Project the same verified samples for dispatch and for saved-source checks."""
    audit = numeric.operator_provenance
    values = list((numeric.values or ())[:cap])
    truncated = len(numeric.values or ()) > cap
    prov = dict(provenance)
    prov["units"] = dict(numeric.ref.units)
    prov["basis"] = dict(numeric.ref.basis)
    prov["measure"] = numeric.ref.measure

    trace = {
        "dataset_id": numeric.ref.dataset_id,
        "projection_id": projection_id,
        "operation_id": op_id,
        "frame_id": numeric.ref.frame_id,
        "field_id": numeric.ref.field_id,
        "result_ref_sha256": audit["requested_ref_sha256"],
        **{key: audit[key] for key in ("frame_index", "step", "increment", "native_value", "coordinate_kind",
                                       "analysis_type", "frd_sha256", "vtu_sha256", "job_sha256",
                                       "base_ref_sha256", "requested_ref_sha256")},
    }
    data = {
        **trace, "dataset_kind": "field",
        "component": numeric.ref.component,
        "operator": operator,
        "operator_version": audit["version"],
        "status": numeric.status,
        "reason_codes": list(numeric.reason_codes),
        "warnings": list(numeric.warnings),
        "units": dict(numeric.ref.units),
        "basis": dict(numeric.ref.basis),
        "measure": numeric.ref.measure,
        "fit": False,
        "counts": dict(numeric.counts),
        "values": values,
        "entity_ids": list(audit["entity_ids"][:cap]),
        "validity": [value is not None for value in values],
        "sample_coordinates": [],
    }
    return ToolResultV1(
        call_id=call_id,
        status="partial" if truncated else "ok",
        data=data,
        error=None,
        evidence_refs=[{"kind": "result_ref", **trace}],
        provenance=prov,
        limits={
            "truncated": truncated,
            "valid_count": numeric.counts["valid"],
            "total_count": numeric.counts["total"],
        },
        elapsed_ms=elapsed_ms,
    )


def attached_run_store(asset_root, run_id):
    """Find the store enclosing this discussion. Never use a path from an evidence record."""
    if asset_root is None or not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        return None
    return next((RunStore(parent) for parent in Path(asset_root).parents if (parent / run_id).is_dir()), None)


class QueryToolDispatcher:
    """Policy-enforcing, provenance-preserving host dispatcher for cae-read-v1 tools."""

    def __init__(
        self,
        *,
        question_scope: str,
        role_policy: RoleReadPolicyV1,
        request_context_hash: str,
        evidence: Mapping[str, Any] | None = None,
        asset_root: Path | None = None,
        corpus_root: Path | str | None = None,
        run_store: RunStore | None = None,
        corpus_revision: str | None = None,
        pinned_index: knowledge.PinnedKnowledgeIndex | None = None,
        original_scope=None,
    ) -> None:
        self.question_scope = question_scope
        self.role_policy = role_policy
        self.request_context_hash = request_context_hash
        self.evidence = dict(evidence) if evidence is not None else None
        self.asset_root = Path(asset_root) if asset_root is not None else None
        self.corpus_root = Path(corpus_root) if corpus_root is not None else None
        self.run_store = run_store
        self.corpus_revision = corpus_revision
        self.pinned_index = pinned_index
        self.original_scope = original_scope

        # Collected artifacts from actual host executions during this request
        self.collected_knowledge_entries: dict[str, knowledge.KnowledgeEntry] = {}
        self.collected_corpus_specs: dict[str, CorpusChunkSpec] = {}
        self.collected_query_plans: list[QueryPlan] = []
        self.collected_decisions: list[RetrievalDecisionV1] = []
        self.collected_search_batches: list[tuple[QueryPlan, list[CorpusChunkSpec]]] = []
        self.collected_material_labels: list[str] = []
        self.collected_tool_chunks: list[dict[str, Any]] = []
        self._numeric_projection = None

    def take_numeric_projection(self, result: ToolResultV1) -> tuple[NumericResultV1, ResultRefV1, str] | None:
        """Consume a host-only candidate for this result before the next dispatch.

        A later answer request must independently establish what was delivered.
        Tool IDs come from the model and cannot identify the host's result object.
        """
        pending = self._numeric_projection
        if pending is None:
            return None
        owner, wire, projection = pending
        if owner is not result:
            return None
        self._numeric_projection = None
        try:
            if result.to_bounded_json() == (wire, False):
                return projection
        except (TypeError, ValueError):
            pass
        return None

    def available_tool_declarations(self) -> list[dict[str, Any]]:
        """Return OpenAI tool schema entries allowed before calling provider."""
        return filter_tool_declarations(
            question_scope=self.question_scope,
            role_policy=self.role_policy,
            has_evidence=self.evidence is not None,
        )

    def _allowed_files(self):
        if self.question_scope != "case_analysis" or "evidence.describe" not in self.role_policy.allowed_query_tools:
            return
        allowed = self.role_policy.allowed_evidence_sources
        for item in (self.evidence or {}).get("files", ()):
            if (isinstance(item, Mapping) and isinstance(item.get("role"), str)
                    and _FILE_SOURCES.get(item["role"]) in allowed):
                yield item

    def dat_totals(self, *, check: Callable[[], None]) -> dict:
        """Verified final DAT set totals for the initial prompt and evidence.describe."""
        ev = self.evidence or {}
        if (self.question_scope != "case_analysis" or "evidence.describe" not in self.role_policy.allowed_query_tools
                or "result_summary" not in self.role_policy.allowed_evidence_sources
                or ev.get("source_kind") not in {"native_run", "run"} or ev.get("solver_id") != "calculix"
                or not any(item.get("role") == "dat" for item in self._allowed_files())):
            return {}
        check()
        return result_adapters.pin_evidence_dat_totals(self._resolve_run_store(), ev, self.asset_root, check=check)

    def _base_provenance(self) -> dict[str, Any]:
        ev = (self.evidence or {}) if (self.question_scope == "case_analysis"
                                       and "evidence.describe" in self.role_policy.allowed_query_tools) else {}
        source_hashes: dict[str, str] = {}
        for item in self._allowed_files():
            if item.get("stored_path") and item.get("sha256"):
                source_hashes[str(item["stored_path"])] = str(item["sha256"])
        return {
            "request_context_hash": self.request_context_hash,
            "corpus_revision": self.corpus_revision,
            "source_hashes": source_hashes,
            "run_id": ev.get("run_id"),
            "frame_index": ev.get("frame_index") if "result_summary" in self.role_policy.allowed_evidence_sources else None,
            "units": (dict(ev["units"]) if "result_summary" in self.role_policy.allowed_evidence_sources
                      and isinstance(ev.get("units"), Mapping) else {}),
            "basis": None,
            "measure": None,
        }

    def _deny(
        self,
        call_id: str,
        message: str,
        started: float,
    ) -> ToolResultV1:
        # Zero reads and zero provider calls happen when returning POLICY_DENIED.
        return ToolResultV1(
            call_id=call_id,
            status="error",
            data=None,
            error={"code": "POLICY_DENIED", "message": message, "retryable": False},
            evidence_refs=[],
            provenance=self._base_provenance(),
            limits={"truncated": False, "valid_count": None, "total_count": None},
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )

    def _error(
        self,
        call_id: str,
        code: str,
        message: str,
        started: float,
        *,
        retryable: bool = False,
        provenance: dict[str, Any] | None = None,
    ) -> ToolResultV1:
        return ToolResultV1(
            call_id=call_id,
            status="error",
            data=None,
            error={"code": code, "message": message, "retryable": retryable},
            evidence_refs=[],
            provenance=provenance or self._base_provenance(),
            limits={"truncated": False, "valid_count": None, "total_count": None},
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )

    def dispatch(
        self,
        call: ToolCallV1,
        *,
        deadline: float | None = None,
        check_cancelled: Callable[[], Any] | None = None,
    ) -> ToolResultV1:
        """Validate permissions, args, and budgets before reading any source."""
        self._numeric_projection = None
        started = time.monotonic()
        canonical = call.canonical_name
        if canonical is None:
            return self._error(
                call.call_id,
                "UNKNOWN_TOOL",
                f"등록되지 않은 읽기 도구입니다: {call.tool_name}",
                started,
            )

        # Gate 1: Role / Scope policy check BEFORE any IO or provider interaction
        if canonical not in self.role_policy.allowed_query_tools:
            return self._deny(
                call.call_id,
                f"현재 역할 정책({self.role_policy.policy_id})은 도구({canonical})를 허용하지 않습니다.",
                started,
            )
        if canonical == "knowledge.search":
            if "knowledge" not in self.role_policy.allowed_evidence_sources:
                return self._deny(
                    call.call_id,
                    f"현재 역할 정책({self.role_policy.policy_id})은 매뉴얼 검색을 허용하지 않습니다.",
                    started,
                )
        elif canonical == "evidence.describe":
            if self.question_scope != "case_analysis" or self.evidence is None:
                return self._deny(
                    call.call_id,
                    "현재 질문 범위에는 첨부된 실행·파일 근거가 없어 조회할 수 없습니다.",
                    started,
                )
            section = call.arguments.get("section", "overview")
            if section == "model" and "model_summary" not in self.role_policy.allowed_evidence_sources:
                return self._deny(
                    call.call_id,
                    "현재 역할 정책에서는 입력 파일 원문(model) 열람이 금지되어 있습니다.",
                    started,
                )
            if section == "log" and "solver_log" not in self.role_policy.allowed_evidence_sources:
                return self._deny(
                    call.call_id,
                    "현재 역할 정책에서는 해석 로그(log) 열람이 금지되어 있습니다.",
                    started,
                )
            if section in ("summary", "datasets") and "result_summary" not in self.role_policy.allowed_evidence_sources:
                return self._deny(
                    call.call_id,
                    "현재 역할 정책에서는 요약 정보 열람이 금지되어 있습니다.",
                    started,
                )
        elif canonical == "evidence.query_field":
            if (
                self.question_scope != "case_analysis"
                or self.evidence is None
                or "result_summary" not in self.role_policy.allowed_evidence_sources
                or not self.role_policy.allowed_result_projections
            ):
                return self._deny(
                    call.call_id,
                    "현재 역할 또는 질문 범위에서는 정밀 수치 필드 조회가 허용되지 않습니다.",
                    started,
                )

        # Gate 2: Check budget/cancellation before executing host I/O
        _check_deadline(deadline=deadline, check_cancelled=check_cancelled)

        try:
            if canonical == "knowledge.search":
                return self._exec_knowledge_search(
                    call, started, deadline=deadline, check_cancelled=check_cancelled
                )
            if canonical == "evidence.describe":
                return self._exec_evidence_describe(
                    call, started, check=lambda: _check_deadline(deadline=deadline, check_cancelled=check_cancelled)
                )
            return self._exec_evidence_query_field(
                call, started, deadline=deadline, check_cancelled=check_cancelled
            )
        except (TimeoutError, RuntimeError):
            raise
        except ResultError as exc:
            return self._error(call.call_id, exc.code, str(exc), started)
        except ValueError as exc:
            return self._error(call.call_id, "INVALID_ARGUMENTS", str(exc), started)
        except Exception as exc:
            if type(exc).__name__ == "Cancelled" or "cancel" in type(exc).__name__.lower():
                raise
            return self._error(
                call.call_id,
                "TOOL_EXECUTION_FAILED",
                f"도구 실행 중 오류({type(exc).__name__}): {exc}",
                started,
            )

    def _exec_knowledge_search(
        self,
        call: ToolCallV1,
        started: float,
        *,
        deadline: float | None,
        check_cancelled: Callable[[], Any] | None,
    ) -> ToolResultV1:
        args = call.arguments
        allowed_keys = {"query", "solver", "edition", "limit"}
        extra = set(args) - allowed_keys
        if extra:
            return self._error(
                call.call_id,
                "INVALID_ARGUMENTS",
                f"허용되지 않은 인자입니다: {sorted(extra)}",
                started,
            )
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            return self._error(
                call.call_id,
                "INVALID_ARGUMENTS",
                "query는 1~500자의 비어 있지 않은 문자열이어야 합니다.",
                started,
            )
        raw_limit = args.get("limit", 5)
        if not _is_plain_int(raw_limit) or raw_limit < 1:
            return self._error(
                call.call_id,
                "INVALID_ARGUMENTS",
                "limit은 1 이상의 정수여야 합니다.",
                started,
            )
        limit = min(raw_limit, 10)
        truncated = raw_limit > 10

        solver = args.get("solver")
        if solver is not None and (not isinstance(solver, str) or not solver.strip()):
            return self._error(call.call_id, "INVALID_ARGUMENTS", "solver는 비어 있지 않은 문자열이어야 합니다.", started)
        edition = args.get("edition")
        if edition is not None and (not isinstance(edition, str) or not edition.strip()):
            return self._error(call.call_id, "INVALID_ARGUMENTS", "edition은 비어 있지 않은 문자열이어야 합니다.", started)

        if solver is None and self.evidence is not None:
            ev_solver = self.evidence.get("solver_id")
            if isinstance(ev_solver, str) and ev_solver.strip():
                solver = ev_solver

        # A user may switch the index while an answer is in flight. Continue with
        # the exact index whose digest and source reviews the request already froze.
        index = self.pinned_index.index if self.pinned_index is not None else None
        if self.pinned_index is None:
            corpus_dir = self._resolve_corpus_dir()
            if corpus_dir is not None:
                index, _ = corpus_mod.load_corpus_bundle(corpus_dir, check_cancelled=check_cancelled)
        hits_payload: list[dict[str, Any]] = []
        evidence_refs: list[dict[str, Any]] = []
        source_hashes: dict[str, str] = {}
        prov = self._base_provenance()

        if index is not None and index.corpus_revision is not None:
            _check_deadline(deadline=deadline, check_cancelled=check_cancelled)
            plan, specs, decision = corpus_mod.search_corpus(
                index,
                query.strip(),
                limit=limit,
                solver=solver,
                edition=edition,
                strict_filters=True,
                original_scope=self.original_scope,
                check_cancelled=check_cancelled,
                deadline=deadline,
            )
            revision = index.corpus_revision
            if revision:
                self.corpus_revision = str(revision)
                prov["corpus_revision"] = self.corpus_revision
            self.collected_query_plans.append(plan)
            self.collected_decisions.append(decision)
            self.collected_search_batches.append((plan, list(specs)))
            for spec in specs:
                self.collected_corpus_specs[spec.citation] = spec
                source_hashes[spec.source_id] = spec.document_sha256
                entry = knowledge.KnowledgeEntry(
                    id=spec.chunk_id,
                    topic=" / ".join(spec.section_path),
                    keywords=tuple(spec.coverage_facets.get("topics", ())),
                    text=spec.text,
                    source_id=spec.source_id,
                    solver=normalize_solver(solver) or "",
                    corpus_chunk=spec,
                    source_kind=spec.source_kind or "solver_manual",
                    review_status=spec.review_status or "unreviewed",
                )
                cite_id = knowledge.citation_id(entry)
                self.collected_knowledge_entries[cite_id] = entry
                text_excerpt, text_cut = _truncate_text(spec.text, 2500)
                truncated = truncated or text_cut
                hits_payload.append({
                    **knowledge.citation_fields(entry),
                    "source_id": spec.source_id,
                    "chunk_id": spec.chunk_id,
                    "section_path": list(spec.section_path),
                    "line_start": spec.line_start,
                    "line_end": spec.line_end,
                    "page_start": spec.page_start,
                    "page_end": spec.page_end,
                    "document_sha256": spec.document_sha256,
                    "text_sha256": spec.text_sha256,
                    "review_status": spec.review_status,
                    "text": text_excerpt,
                })
                evidence_refs.append({
                    "kind": "corpus_chunk",
                    "citation": cite_id,
                    "document_sha256": spec.document_sha256,
                    "text_sha256": spec.text_sha256,
                })
                self.collected_tool_chunks.append({
                    "citation": cite_id,
                    "source_id": spec.source_id,
                    "chunk_id": spec.chunk_id,
                    "text_sha256": spec.text_sha256,
                    "document_sha256": spec.document_sha256,
                    "line_start": spec.line_start,
                    "line_end": spec.line_end,
                    "page_start": spec.page_start,
                    "page_end": spec.page_end,
                    "retrieval_mode": "tool_knowledge_search",
                })
        else:
            _check_deadline(deadline=deadline, check_cancelled=check_cancelled)

            class _CancelEventProxy:
                @staticmethod
                def is_set() -> bool:
                    return check_cancelled is not None and bool(check_cancelled())

            res = knowledge.search_knowledge_result(
                query.strip(),
                solver=solver or "",
                edition=edition,
                strict_filters=bool(solver or edition),
                original_scope=self.original_scope,
                limit=limit,
                pinned_index=self.pinned_index,
                cancel_event=_CancelEventProxy() if check_cancelled is not None else None,
                deadline=deadline,
            )
            if res.status == "error":
                _check_deadline(deadline=deadline, check_cancelled=check_cancelled)
                if res.error and "cancel" in res.error.lower():
                    raise RuntimeError(res.error)
                if res.error and "timeout" in res.error.lower():
                    raise TimeoutError(res.error)
                return self._error(
                    call.call_id,
                    "KNOWLEDGE_SEARCH_FAILED",
                    res.error or "지식 색인 검색에 실패했습니다.",
                    started,
                )
            for entry in res.entries:
                cite_id = knowledge.citation_id(entry)
                chunk = entry.corpus_chunk
                self.collected_knowledge_entries[cite_id] = entry
                doc_sha = chunk.document_sha256 if chunk is not None else None
                txt_sha = chunk.text_sha256 if chunk is not None else hashlib.sha256(entry.text.encode("utf-8")).hexdigest()
                if doc_sha:
                    source_hashes[entry.source_id] = doc_sha
                text_excerpt, text_cut = _truncate_text(entry.text, 2500)
                truncated = truncated or text_cut
                hits_payload.append({
                    **knowledge.citation_fields(entry),
                    "source_id": entry.source_id,
                    "chunk_id": entry.id,
                    "title": entry.topic,
                    "section_path": list(chunk.section_path) if chunk is not None else [entry.topic],
                    "line_start": chunk.line_start if chunk is not None else None,
                    "line_end": chunk.line_end if chunk is not None else None,
                    "page_start": chunk.page_start if chunk is not None else None,
                    "page_end": chunk.page_end if chunk is not None else None,
                    "document_sha256": doc_sha,
                    "text_sha256": txt_sha,
                    "text": text_excerpt,
                })
                evidence_refs.append({
                    "kind": "knowledge_entry",
                    "citation": cite_id,
                    "document_sha256": doc_sha,
                    "text_sha256": txt_sha,
                })
                self.collected_tool_chunks.append({
                    "citation": cite_id,
                    "source_id": entry.source_id,
                    "chunk_id": entry.id,
                    "text_sha256": txt_sha,
                    "document_sha256": doc_sha,
                    "retrieval_mode": "tool_knowledge_search",
                })

        prov["source_hashes"] = {**prov["source_hashes"], **source_hashes}
        return ToolResultV1(
            call_id=call.call_id,
            status="ok",
            data={
                "query": query.strip(),
                "solver": solver,
                "edition": edition,
                "hit_count": len(hits_payload),
                "hits": hits_payload,
                "citation_instruction": (
                    "For each supported claim, copy the matching citation_tag from these hits "
                    "or other passages shown for this question. Respect the original solver and edition."
                    if hits_payload else
                    "No hits for this search only. Check the query and filters without dropping user constraints. "
                    "Any initial passages and earlier hits for this question remain available. "
                    "Copy their citation_tag only if they support the claim. Otherwise report missing evidence."
                ),
            },
            error=None,
            evidence_refs=evidence_refs,
            provenance=prov,
            limits={
                "truncated": truncated,
                "valid_count": len(hits_payload),
                "total_count": len(hits_payload),
            },
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )

    def _exec_evidence_describe(self, call: ToolCallV1, started: float, *, check) -> ToolResultV1:
        args = call.arguments
        extra = set(args) - {"section"}
        if extra:
            return self._error(
                call.call_id,
                "INVALID_ARGUMENTS",
                f"허용되지 않은 인자입니다: {sorted(extra)}",
                started,
            )
        section = args.get("section", "overview")
        if section not in {"overview", "summary", "model", "log", "datasets", "files"}:
            return self._error(
                call.call_id,
                "INVALID_ARGUMENTS",
                "section은 overview/summary/model/log/datasets/files 중 하나여야 합니다.",
                started,
            )
        ev = self.evidence or {}
        allowed_sources = set(self.role_policy.allowed_evidence_sources)
        prov = self._base_provenance()
        truncated = False
        data: dict[str, Any] = {
            "evidence_id": ev.get("id"),
            "source_kind": ev.get("source_kind", "run"),
            "solver_id": ev.get("solver_id"),
            "run_id": ev.get("run_id"),
            "frame_index": prov["frame_index"],
            "process_state": ev.get("process_state"),
            "parse_state": ev.get("parse_state"),
            "units": prov["units"],
            "unit_source": ev.get("unit_source") if "result_summary" in allowed_sources else None,
            "warnings": list(ev.get("warnings", ())) if "result_summary" in allowed_sources else [],
            "query_field_supported": False,
        }
        store = self._resolve_run_store() if "result_summary" in allowed_sources else None
        pinned = None
        if ("evidence.query_field" in self.role_policy.allowed_query_tools
                and self.role_policy.allowed_result_projections and store is not None):
            try:
                pinned = result_adapters.pin_evidence_vtu(store, ev, self.asset_root, check=check)
                fields = {key: value for key, value in pinned.fields.items()
                          if value["projection"] in self.role_policy.allowed_result_projections}
                if fields:
                    data["query_field_supported"] = True
                    data["native_dataset"] = {
                        "dataset_id": result_adapters.NATIVE_VTU_ID, "dataset_kind": "field",
                        "frame_id": pinned.vtu.path, "fields": fields, "selection_kind": "node_ids",
                        "operators": ["values", "min", "max", "mean"],
                        "frd_sha256": pinned.frd.sha256, "fit": False,
                        "vtu_sha256": pinned.vtu.sha256, "job_sha256": pinned.job_ref.sha256,
                        **pinned.coordinates,
                    }
                    if "DISP" in fields and pinned.supports_norm:
                        data["native_dataset"]["operators"].append("norm")
                        data["native_dataset"]["norm_component"] = "vector"
            except ResultError as exc:
                data["query_field_reason"] = exc.code
            except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration):
                data["query_field_reason"] = "INVALID_DATASET"
        if not data["query_field_supported"]:
            data.setdefault("query_field_reason", "UNSUPPORTED_CAPABILITY")

        if section in {"overview", "files"}:
            files_view = []
            for item in self._allowed_files():
                files_view.append({
                    "role": item.get("role"),
                    "source_path": item.get("source_path"),
                    "stored_path": item.get("stored_path"),
                    "sha256": item.get("sha256"),
                    "size": item.get("size"),
                    "verification": item.get("verification"),
                })
            data["files"] = files_view

        if section in {"overview", "summary"} and "result_summary" in allowed_sources:
            if totals := self.dat_totals(check=check):
                data["dat_totals"] = totals
                truncated = bool(totals.get("truncated"))
            excerpt, cut = _truncate_text(str(ev.get("summary_text", "")), 6000)
            truncated = truncated or cut
            data["summary_text"] = excerpt

        if section == "model" and "model_summary" in allowed_sources:
            excerpt, cut = _truncate_text(str(ev.get("model_text", "")), 12000)
            truncated = truncated or cut
            data["model_text"] = excerpt

        if section == "log" and "solver_log" in allowed_sources:
            excerpt, cut = _truncate_text(str(ev.get("log_text", "")), 10000)
            truncated = truncated or cut
            data["log_tail"] = excerpt

        if section in {"overview", "datasets"} and "result_summary" in allowed_sources:
            data["derived_datasets"] = self._list_derived_datasets(
                store, pinned if data["query_field_supported"] else None, check
            )

        evidence_refs = [
            {
                "kind": "evidence",
                "evidence_id": ev.get("id"),
                "source_kind": ev.get("source_kind", "run"),
                "run_id": ev.get("run_id"),
            }
        ]
        if data.get("dat_totals", {}).get("status") == "verified":
            totals = data["dat_totals"]
            evidence_refs[0]["dat_totals"] = {
                **{key: totals[key] for key in ("dat_sha256", "job_sha256", "frame", "units", "counts", "truncated")},
                "sha256": canonical_sha256(totals, exclude_keys=()),
            }
        return ToolResultV1(
            call_id=call.call_id,
            status="ok",
            data=data,
            error=None,
            evidence_refs=evidence_refs,
            provenance=prov,
            limits={"truncated": truncated, "valid_count": None, "total_count": None},
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )

    def _exec_evidence_query_field(
        self,
        call: ToolCallV1,
        started: float,
        *,
        deadline: float | None,
        check_cancelled: Callable[[], Any] | None,
    ) -> ToolResultV1:
        args = call.arguments
        allowed_keys = {"dataset_id", "field_id", "component", "operator", "selection", "limit"}
        extra = set(args) - allowed_keys
        if extra:
            return self._error(
                call.call_id,
                "INVALID_ARGUMENTS",
                f"허용되지 않은 인자입니다: {sorted(extra)}",
                started,
            )
        ev = self.evidence or {}
        if ev.get("source_kind") not in {"native_run", "run"} or not ev.get("run_id"):
            return self._error(
                call.call_id,
                "UNSUPPORTED_CAPABILITY",
                "수동 첨부 파일 또는 미연결 근거에서는 evidence.query_field를 사용할 수 없습니다.",
                started,
            )
        store = self._resolve_run_store()
        if store is None:
            return self._error(
                call.call_id,
                "UNSUPPORTED_CAPABILITY",
                "연결된 RunStore 저장소가 없어 정밀 필드 조회를 수행할 수 없습니다.",
                started,
            )

        dataset_id = args.get("dataset_id")
        field_id = args.get("field_id")
        if not isinstance(dataset_id, str) or not dataset_id.strip():
            return self._error(call.call_id, "INVALID_ARGUMENTS", "dataset_id가 필요합니다.", started)
        if not isinstance(field_id, str) or not field_id.strip():
            return self._error(call.call_id, "INVALID_ARGUMENTS", "field_id가 필요합니다.", started)
        if (field_id.strip().casefold() in ("total_force", "total force")
                or dataset_id.strip().casefold() in ("dat", "model.dat")):
            return self._error(
                call.call_id, "UNSUPPORTED_FIELD",
                "DAT 집합별 total_force는 evidence_describe(section=summary)의 dat_totals.sets에서 확인하세요.",
                started,
            )

        component = args.get("component")
        if component is not None and (not isinstance(component, str) or not component.strip()):
            return self._error(call.call_id, "INVALID_ARGUMENTS", "component는 비어 있지 않은 문자열이어야 합니다.", started)

        operator = args.get("operator", "values")
        if not isinstance(operator, str) or operator not in {
            "values", "identity", "norm", "max", "min", "mean",
        }:
            return self._error(call.call_id, "INVALID_ARGUMENTS", f"지원하지 않는 operator입니다: {operator!r}", started)

        selection = args.get("selection", {})
        if "selection" in args and (
            not isinstance(selection, Mapping) or set(selection) - {"kind", "ids"}
            or selection.get("kind", "node_ids") != "node_ids"
            or not isinstance(selection.get("ids"), list) or not selection["ids"]
            or any(type(node) is not int or node <= 0 for node in selection["ids"])
            or len(set(selection["ids"])) != len(selection["ids"])
        ):
            return self._error(call.call_id, "INVALID_ARGUMENTS", "selection.ids에는 중복 없는 절점 번호가 필요합니다.", started)
        cap = args.get("limit", 200)
        if not _is_plain_int(cap) or not 1 <= cap <= MAX_VALUES_LIMIT:
            return self._error(call.call_id, "INVALID_ARGUMENTS", "limit은 1~1000 사이 정수여야 합니다.", started)

        def check():
            _check_deadline(deadline=deadline, check_cancelled=check_cancelled)

        pinned = result_adapters.pin_evidence_vtu(store, ev, self.asset_root, check=check)
        op_id = None
        if dataset_id != result_adapters.NATIVE_VTU_ID:
            matches = [item for item in self._list_derived_datasets(store, pinned, check)
                       if dataset_id in (item["dataset_id"], item["operation_id"], item["adapter_id"])]
            if len(matches) != 1 or not matches[0]["query_field_supported"]:
                return self._error(call.call_id, "MISSING_DATASET", "선택 프레임과 일치하는 단일 데이터셋이 필요합니다.", started)
            op_id = matches[0]["operation_id"]
        projection = result_adapters.read_pinned_projection(
            store, pinned, field_id.strip(), component=component, operator=operator, selection=dict(selection),
            projections=self.role_policy.allowed_result_projections, operation_id=op_id, check=check,
        )
        numeric, base, projection_id = projection
        result = field_tool_result(
            numeric, projection_id, call_id=call.call_id, operator=operator, op_id=op_id, cap=cap,
            provenance=self._base_provenance(), elapsed_ms=(time.monotonic() - started) * 1000.0,
        )
        data = result.data
        audit = numeric.operator_provenance
        # A single returned value can also be an aggregate, a masked sample
        # or the first row of a longer selection. Keep only explicit node reads.
        ids = selection.get("ids", [])
        if (op_id is None and projection_id == "selected-node-vector-v1" and base.field_id == "DISP"
                and operator in ("values", "identity") and len(ids) == 1 and data["entity_ids"] == ids
                and not result.limits["truncated"] and data["validity"] == [True] and numeric.status == "available"
                and not numeric.reason_codes and pinned.consistent_displacement_unit
                and base == numeric.ref and audit["base_ref_sha256"] == audit["requested_ref_sha256"]):
            wire, shrunk = result.to_bounded_json()
            if not shrunk:
                self._numeric_projection = (result, wire, projection)
        return result

    def _resolve_corpus_dir(self) -> Path | None:
        if self.corpus_root is not None:
            candidate = Path(self.corpus_root).expanduser().resolve()
            if (candidate / "current.json").is_file() or (candidate / "chunks.json").is_file():
                return candidate
        for env_key in ("CAELAB_CORPUS_INDEX_DIR", "CAELAB_RAG_INDEX_DIR"):
            raw = os.environ.get(env_key, "").strip()
            if raw:
                candidate = Path(raw).expanduser().resolve()
                if (candidate / "current.json").is_file() or (candidate / "chunks.json").is_file():
                    return candidate
        return None

    def _resolve_run_store(self) -> RunStore | None:
        ev = self.evidence or {}
        run_id = ev.get("run_id")
        if (ev.get("source_kind") not in {"native_run", "run"}
                or not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id)):
            return None
        if self.run_store is not None:
            return self.run_store
        return attached_run_store(self.asset_root, run_id)

    def _list_derived_datasets(self, store, pinned, check) -> list[dict[str, Any]]:
        if store is None:
            return []
        run_id = self.evidence["run_id"]
        out = []
        for _, item in operations._operation_receipts(store, check=check):
            if item.get("source_run_id") != run_id or item.get("state") != "completed":
                continue
            try:
                _, receipt, manifest, _ = operations.load_completed_operation(store, run_id, item["id"], check=check)
                entry = {
                    "operation_id": receipt["id"],
                    "adapter_id": receipt["adapter"]["id"],
                    "dataset_id": manifest.dataset_id,
                    "dataset_kind": manifest.dataset_kind,
                    "frame_ids": [f["frame_id"] for f in manifest.frames],
                    "series": [{"series_id": s.series_id, "field_ids": list(s.field_ids), "row_count": s.row_count}
                               for s in manifest.series],
                    "query_field_supported": False,
                }
                out.append(entry)
                if pinned is not None:
                    entry["pinned_frame_id"] = result_adapters.matching_vtu_frame(
                        pinned, receipt, manifest, check=check
                    )
                    entry["query_field_supported"] = True
            except (ResultError, OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return out
