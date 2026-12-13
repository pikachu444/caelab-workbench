"""Bounded multi-step provider orchestration, adapters, probes, and retrieval assessment."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request

from ..artifact_refs import (
    ArtifactRefV1,
    ProducerIdentity,
    canonical_json_bytes,
    canonical_sha256,
    validate_relative_artifact_path,
)
from . import corpus as corpus_mod
from . import knowledge
from . import literature_delivery, numeric_delivery
from .contracts import (
    CorpusChunkSpec,
    QueryPlan,
    RetrievalDecisionV1,
)
from .query_language import (
    build_retrieval_decision,
    classify_non_cae_intent,
    normalize_solver,
)
from .query_tools import (
    MAX_ACTION_MESSAGE_BYTES,
    MAX_PROMPT_CHARS,
    MAX_TOOL_CALLS_PER_ROUND,
    MAX_TOOL_CALLS_TOTAL,
    MAX_TOOL_ROUNDS,
    OVERALL_BUDGET_SECONDS,
    PROVIDER_BUDGET_SECONDS,
    TOOL_DECLARATIONS_V1,
    TOOL_SCHEMA_SHA256,
    TOOL_SCHEMA_VERSION,
    QueryToolDispatcher,
    ToolCallV1,
    ToolResultV1,
)

_ASSESSMENT_PRODUCER = ProducerIdentity("caelab.assist.provider_steps", "1.0")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _check_cancelled(check_cancelled: Callable[[], Any] | None) -> None:
    if check_cancelled is not None and check_cancelled() is True:
        raise RuntimeError("cancelled")


def _strict_loads(raw: bytes | str) -> Any:
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if "\x00" in text:
        raise ValueError("NUL byte rejected in provider JSON payload")

    def _reject_const(const: str) -> Any:
        raise ValueError(f"Non-finite constant in provider JSON payload: {const!r}")

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate key in provider JSON payload: {k!r}")
            out[k] = v
        return out

    return json.loads(text, object_pairs_hook=_no_dups, parse_constant=_reject_const)


# ------------------------------------------------------------------ Capabilities & Probe
@dataclass(frozen=True)
class ProviderCapabilities:
    """Explicit provider capability & live-probe status record (no secrets)."""

    provider_id: str
    model_id: str
    transport_mode: str  # native_tools | structured_action | prompt_only
    supported_tool_schema_version: str | None
    max_context: int | None
    configured: bool
    probe_status: str  # not_run | passed | failed | unsupported
    last_probe_at: str | None = None
    verification_level: str = "contract-verified"  # live-provider-verified | contract-verified | unverified
    probe_fingerprint: str | None = None
    probe_reason: str | None = None

    def __post_init__(self) -> None:
        if self.transport_mode not in {"native_tools", "structured_action", "prompt_only"}:
            raise ValueError(f"Invalid transport_mode: {self.transport_mode!r}")
        if self.probe_status not in {"not_run", "passed", "failed", "unsupported"}:
            raise ValueError(f"Invalid probe_status: {self.probe_status!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "transport_mode": self.transport_mode,
            "supported_tool_schema_version": self.supported_tool_schema_version,
            "max_context": self.max_context,
            "configured": bool(self.configured),
            "probe_status": self.probe_status,
            "last_probe_at": self.last_probe_at,
            "verification_level": self.verification_level,
            "probe_fingerprint": self.probe_fingerprint,
            "probe_reason": self.probe_reason,
        }


def compute_probe_fingerprint(
    *,
    provider_id: str,
    endpoint: str,
    model_id: str,
    transport_mode: str,
    schema_sha256: str = TOOL_SCHEMA_SHA256,
) -> str:
    """Fingerprint invalidated whenever endpoint, model, transport, or tool schema changes."""
    return canonical_sha256(
        {
            "provider_id": provider_id,
            "endpoint": endpoint.rstrip("/"),
            "model_id": model_id,
            "transport_mode": transport_mode,
            "tool_schema_sha256": schema_sha256,
        },
        exclude_keys=(),
    )


# Runtime probe cache keyed by fingerprint in memory (no secrets stored).
_PROBE_CACHE: dict[str, dict[str, Any]] = {}


def get_cached_probe(fingerprint: str) -> dict[str, Any] | None:
    entry = _PROBE_CACHE.get(fingerprint)
    return dict(entry) if entry is not None else None


def clear_probe_cache() -> None:
    _PROBE_CACHE.clear()


# ------------------------------------------------------------------ Step envelope
def _token_limit(reason: str | None) -> bool:
    return isinstance(reason, str) and reason.strip().lower() in {
        "length", "max_tokens", "max_output_tokens", "max_completion_tokens", "max_new_tokens",
    }


@dataclass(frozen=True)
class ProviderStep:
    """Normalized single-round output from any provider adapter."""

    assistant_message: dict[str, Any]
    tool_calls: tuple[ToolCallV1, ...] = ()
    final_text: str | None = None
    structured_claims: list[dict[str, Any]] | None = None
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    protocol_error: str | None = None

    def __post_init__(self):
        if self.truncated:
            # Even syntactically valid text or a complete-looking tool call can
            # be just the first part of a response cut off by the provider.
            object.__setattr__(self, "protocol_error", "출력 토큰 한도에 도달해 공급자 응답이 중간에 끊겼습니다.")
            object.__setattr__(self, "assistant_message", {"role": "assistant", "content": ""})
            object.__setattr__(self, "tool_calls", ())
            object.__setattr__(self, "structured_claims", None)
            object.__setattr__(self, "final_text", None)

    @property
    def truncated(self) -> bool:
        return _token_limit(self.finish_reason)

    def token_usage(self) -> dict[str, int]:
        return {key: n for key, n in self.usage.items()
                if key in {"prompt_tokens", "completion_tokens", "total_tokens", "input_tokens",
                           "output_tokens", "promptTokenCount", "candidatesTokenCount", "totalTokenCount"}
                and type(n) is int}


def _redact_secret_text(text: str, *, secrets: Sequence[str] = ()) -> str:
    """Strip explicit API keys, Authorization tokens, and common key patterns before persistence/raising."""
    cleaned = str(text or "")
    for secret in secrets:
        s = str(secret or "").strip()
        if len(s) >= 4:
            cleaned = cleaned.replace(s, "[REDACTED]")
    cleaned = re.sub(r"(?i)(bearer\s+)([^\s\"',;})]+)", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(r"(?i)\b(?:sk|rk|pk)-[A-Za-z0-9_\-]{6,}", "[REDACTED]", cleaned)
    cleaned = re.sub(r"\bAIza[0-9A-Za-z_\-]{12,}", "[REDACTED]", cleaned)
    cleaned = re.sub(
        r"(?i)((?:api[_-]?key|x-api-key|x-goog-api-key|authorization|access[_-]?token|secret)\s*[:=]\s*[\"']?)([^\s\"',;})]+)",
        r"\1[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(r"([?&](?:key|api_key|token)=)([^&#\s]+)", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    return cleaned


def _extract_secrets(headers: Mapping[str, str] | None = None, url: str = "") -> list[str]:
    secrets: list[str] = []
    if headers:
        for k, v in headers.items():
            kl = str(k).lower()
            if any(tok in kl for tok in ("auth", "key", "token", "secret")):
                val = str(v or "").strip()
                if val:
                    secrets.append(val)
                    if val.lower().startswith("bearer "):
                        secrets.append(val[7:].strip())
    for m in re.finditer(r"[?&](?:key|api_key|token)=([^&#\s]+)", url or "", flags=re.IGNORECASE):
        secrets.append(m.group(1))
    return secrets


def sensitive_literature(provider, *texts):
    """A masked string cannot be represented as an exact source quotation."""
    secrets = [getattr(provider, key, "") for key in ("api_key", "endpoint")]
    return any(_redact_secret_text(text, secrets=secrets) != text for text in texts)


def _enforce_messages_char_budget(
    messages: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = MAX_PROMPT_CHARS,
) -> list[dict[str, Any]]:
    """Enforce total prompt character budget across every round including tool outputs."""
    out = [dict(m) for m in messages]

    def _total() -> int:
        return sum(len(str(m.get("content") or "")) for m in out)

    def _trim_at(idx: int, reduce_by: int) -> bool:
        raw = out[idx].get("content")
        if not isinstance(raw, str) or not raw:
            return False
        target_len = max(0, len(raw) - reduce_by)
        if target_len >= len(raw):
            return False
        marker = "...[절단]"
        if target_len > len(marker):
            out[idx]["content"] = raw[: target_len - len(marker)] + marker
        else:
            out[idx]["content"] = raw[:target_len]
        return True

    def _shrink_tool_json(idx: int, reduce_by: int) -> bool:
        raw = out[idx].get("content")
        if not isinstance(raw, str) or len(raw) <= 2:
            return False
        keep_budget = max(2, len(raw) - reduce_by)
        if keep_budget < 19:
            candidate = "{}"
        elif keep_budget < 34:
            candidate = json.dumps({"truncated": True}, ensure_ascii=False)
        else:
            take = max(0, keep_budget - 34)
            while True:
                candidate = json.dumps(
                    {"truncated": True, "excerpt": raw[:take]},
                    ensure_ascii=False,
                )
                if len(candidate) <= keep_budget or take == 0:
                    break
                take = max(0, take - max(1, len(candidate) - keep_budget))
            if len(candidate) > keep_budget:
                candidate = json.dumps({"truncated": True}, ensure_ascii=False)
                if len(candidate) > keep_budget:
                    candidate = "{}"
        if len(candidate) >= len(raw):
            return False
        out[idx]["content"] = candidate
        return True

    while _total() > max_chars:
        excess = _total() - max_chars
        progressed = False
        non_sys = [
            i for i in range(len(out) - 1, -1, -1)
            if out[i].get("role") in ("user", "assistant")
            and isinstance(out[i].get("content"), str)
            and out[i].get("content")
        ]
        for idx in non_sys:
            cur_len = len(str(out[idx]["content"]))
            min_keep = 64 if cur_len > 128 and cur_len - excess >= 64 else 0
            can_drop = min(excess, cur_len - min_keep)
            if can_drop > 0:
                progressed = _trim_at(idx, can_drop)
                if progressed:
                    break
        if progressed:
            continue
        trailing_tools: set[int] = set()
        for idx in range(len(out) - 1, -1, -1):
            if out[idx].get("role") == "tool":
                trailing_tools.add(idx)
            else:
                break
        tool_indices = [
            i for i, m in enumerate(out)
            if m.get("role") == "tool" and isinstance(m.get("content"), str) and m.get("content")
        ]
        older_tools = [i for i in tool_indices if i not in trailing_tools]
        active_tools = [i for i in tool_indices if i in trailing_tools]
        for idx in older_tools + active_tools:
            if _shrink_tool_json(idx, excess):
                progressed = True
                break
        if progressed:
            continue
        for idx in non_sys:
            cur_len = len(str(out[idx]["content"]))
            if cur_len > 0:
                progressed = _trim_at(idx, min(excess, cur_len))
                if progressed:
                    break
        if progressed:
            continue
        for idx in range(len(out)):
            if out[idx].get("role") != "tool" and isinstance(out[idx].get("content"), str) and out[idx].get("content"):
                cur_len = len(str(out[idx]["content"]))
                progressed = _trim_at(idx, min(excess, cur_len))
                if progressed:
                    break
        if not progressed:
            for idx in tool_indices:
                cur_len = len(str(out[idx]["content"]))
                if cur_len > 0:
                    progressed = _trim_at(idx, min(excess, cur_len))
                    if progressed:
                        break
        if not progressed:
            break
    return out


def _http_post_json(
    url: str,
    payload: Mapping[str, Any],
    *,
    headers: Mapping[str, str],
    deadline: float | None = None,
    check_cancelled: Callable[[], Any] | None = None,
    transport_urlopen=None,
) -> dict[str, Any]:
    """Bounded HTTP JSON POST helper enforcing monotonic remaining time and strict JSON decode."""
    _check_cancelled(check_cancelled)
    body = canonical_json_bytes(payload)
    req_headers = {"Content-Type": "application/json", **dict(headers)}
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    opener = transport_urlopen or urllib.request.urlopen
    remaining = 30.0
    if deadline is not None:
        # Subtracting the same clock tick after adding the budget can
        # round up. Never extend a short final request to a minimum timeout.
        remaining = min(deadline - time.monotonic(), PROVIDER_BUDGET_SECONDS)
        if remaining <= 0.0:
            raise TimeoutError("provider HTTP budget exhausted")
    try:
        literature_delivery.observe_http(payload)
        with opener(req, timeout=remaining) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        secrets = _extract_secrets(req_headers, url)
        safe_detail = _redact_secret_text(detail or str(exc.reason or ""), secrets=secrets)
        raise OSError(f"HTTP {exc.code}: {safe_detail}") from exc
    _check_cancelled(check_cancelled)
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("provider HTTP deadline exceeded after response")
    decoded = _strict_loads(raw)
    if not isinstance(decoded, dict):
        raise ValueError("Provider HTTP response must decode to a JSON object")
    return decoded


# ------------------------------------------------------------------ Provider Adapters
class ChatToolsAdapter:
    """OpenAI / OpenRouter / Ollama / OpenAI-compatible `/chat/completions` native tool adapter."""

    transport_mode = "native_tools"

    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        api_key: str = "",
        extra_headers: Mapping[str, str] | None = None,
        urlopen=None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.extra_headers = dict(extra_headers or {})
        self.urlopen = urlopen

    def step(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]],
        deadline: float | None = None,
        cancel: Callable[[], Any] | None = None,
        response_format: Mapping[str, Any] | None = None,
    ) -> ProviderStep:
        headers: dict[str, str] = {**self.extra_headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(m) for m in messages],
            "stream": False,
        }
        if response_format is not None:
            if tools:
                raise ValueError("Assessment response format cannot be combined with query tools")
            payload["response_format"] = dict(response_format)
        if tools:
            payload["tools"] = [dict(t) for t in tools]
            payload["tool_choice"] = "auto"

        data = _http_post_json(
            f"{self.endpoint}/chat/completions",
            payload,
            headers=headers,
            deadline=deadline,
            check_cancelled=cancel,
            transport_urlopen=self.urlopen,
        )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error="공급자 응답에 choices[0] 객체가 없습니다.",
            )
        choice = choices[0]
        if _token_limit(choice.get("finish_reason")):
            return ProviderStep(assistant_message={}, finish_reason=choice["finish_reason"],
                                usage=data["usage"] if isinstance(data.get("usage"), dict) else {})
        msg = choice.get("message")
        if not isinstance(msg, dict):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error="공급자 응답 choices[0].message가 객체가 아닙니다.",
            )

        raw_content = msg.get("content")
        # assistant.content=null + tool_calls is valid OpenAI protocol.
        if raw_content is not None and not isinstance(raw_content, str):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error="공급자 응답 assistant.content 형식이 올바르지 않습니다.",
            )

        raw_calls = msg.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": raw_content or ""},
                protocol_error="공급자 응답 tool_calls가 목록이 아닙니다.",
            )

        parsed_calls: list[ToolCallV1] = []
        for idx, rc in enumerate(raw_calls):
            if not isinstance(rc, dict):
                return ProviderStep(
                    assistant_message=dict(msg),
                    protocol_error=f"tool_calls[{idx}] 항목이 객체가 아닙니다.",
                )
            cid = rc.get("id")
            fn = rc.get("function")
            if not isinstance(cid, str) or not cid or not isinstance(fn, dict):
                return ProviderStep(
                    assistant_message=dict(msg),
                    protocol_error=f"tool_calls[{idx}]에 id/function이 없습니다.",
                )
            try:
                parsed_calls.append(
                    ToolCallV1.from_wire(
                        call_id=cid,
                        name=fn.get("name", ""),
                        raw_arguments=fn.get("arguments"),
                    )
                )
            except ValueError as exc:
                return ProviderStep(
                    assistant_message=dict(msg),
                    protocol_error=f"tool_calls[{idx}] 인자 파싱 실패: {exc}",
                )

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        finish_reason = choice.get("finish_reason") if isinstance(choice.get("finish_reason"), str) else None
        return ProviderStep(
            assistant_message=dict(msg),
            tool_calls=tuple(parsed_calls),
            final_text=None if parsed_calls else (raw_content or ""),
            finish_reason=finish_reason,
            usage=dict(usage),
        )


class AnthropicMessagesAdapter:
    """Anthropic `/v1/messages` adapter converting OpenAI-style messages/tools to Claude Messages API."""

    transport_mode = "native_tools"

    def __init__(
        self,
        *,
        endpoint: str = "https://api.anthropic.com",
        model: str,
        api_key: str,
        max_tokens: int = 2048,
        urlopen=None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.urlopen = urlopen

    def step(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]],
        deadline: float | None = None,
        cancel: Callable[[], Any] | None = None,
    ) -> ProviderStep:
        system_parts: list[str] = []
        anth_messages: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role")
            if role == "system":
                if isinstance(m.get("content"), str) and m["content"]:
                    system_parts.append(m["content"])
                continue
            if role == "user":
                anth_messages.append({"role": "user", "content": str(m.get("content", ""))})
                continue
            if role == "assistant":
                blocks: list[dict[str, Any]] = []
                if isinstance(m.get("content"), str) and m["content"]:
                    blocks.append({"type": "text", "text": m["content"]})
                for tc in m.get("tool_calls") or ():
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments")
                    parsed_input = _strict_loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    blocks.append({
                        "type": "tool_use",
                        "id": tc.get("id", ""),
                        "name": fn.get("name", ""),
                        "input": parsed_input if isinstance(parsed_input, dict) else {},
                    })
                anth_messages.append({"role": "assistant", "content": blocks or ""})
                continue
            if role == "tool":
                tool_block = {
                    "type": "tool_result",
                    "tool_use_id": str(m.get("tool_call_id", "")),
                    "content": str(m.get("content", "")),
                }
                if anth_messages and anth_messages[-1]["role"] == "user" and isinstance(anth_messages[-1]["content"], list):
                    anth_messages[-1]["content"].append(tool_block)
                else:
                    anth_messages.append({"role": "user", "content": [tool_block]})

        anth_tools = [
            {
                "name": t["function"]["name"],
                "description": t["function"].get("description", ""),
                "input_schema": t["function"].get("parameters", {"type": "object", "properties": {}}),
            }
            for t in tools
        ]
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": anth_messages,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if anth_tools:
            payload["tools"] = anth_tools

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }
        data = _http_post_json(
            f"{self.endpoint}/v1/messages",
            payload,
            headers=headers,
            deadline=deadline,
            check_cancelled=cancel,
            transport_urlopen=self.urlopen,
        )
        if _token_limit(data.get("stop_reason")):
            return ProviderStep(assistant_message={}, finish_reason=data["stop_reason"],
                                usage=data["usage"] if isinstance(data.get("usage"), dict) else {})
        blocks = data.get("content")
        if not isinstance(blocks, list):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error="Anthropic 응답에 content 블록 목록이 없습니다.",
            )
        texts: list[str] = []
        wire_calls: list[dict[str, Any]] = []
        parsed_calls: list[ToolCallV1] = []
        for idx, blk in enumerate(blocks):
            if not isinstance(blk, dict):
                return ProviderStep(
                    assistant_message={"role": "assistant", "content": ""},
                    protocol_error=f"Anthropic content[{idx}]가 객체가 아닙니다.",
                )
            btype = blk.get("type")
            if btype == "text":
                texts.append(str(blk.get("text", "")))
            elif btype == "tool_use":
                cid = blk.get("id")
                name = blk.get("name")
                inp = blk.get("input", {})
                if not isinstance(cid, str) or not cid or not isinstance(name, str) or not isinstance(inp, dict):
                    return ProviderStep(
                        assistant_message={"role": "assistant", "content": "\n".join(texts)},
                        protocol_error=f"Anthropic tool_use[{idx}] 형식이 올바르지 않습니다.",
                    )
                parsed_calls.append(ToolCallV1(call_id=cid, tool_name=name, arguments=inp))
                wire_calls.append({
                    "id": cid,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(inp, ensure_ascii=False, allow_nan=False)},
                })

        joined_text = "\n".join(t for t in texts if t).strip() or None
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": joined_text}
        if wire_calls:
            assistant_msg["tool_calls"] = wire_calls
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return ProviderStep(
            assistant_message=assistant_msg,
            tool_calls=tuple(parsed_calls),
            final_text=None if parsed_calls else (joined_text or ""),
            finish_reason=data.get("stop_reason") if isinstance(data.get("stop_reason"), str) else None,
            usage=dict(usage),
        )


def _strip_additional_properties(schema: Any) -> Any:
    """Gemini functionDeclarations reject JSON Schema 'additionalProperties' cleanly if stripped."""
    if isinstance(schema, Mapping):
        out: dict[str, Any] = {}
        for k, v in schema.items():
            if k == "additionalProperties":
                continue
            out[k] = _strip_additional_properties(v)
        return out
    if isinstance(schema, list):
        return [_strip_additional_properties(x) for x in schema]
    return schema


class GeminiGenerateContentAdapter:
    """Google Gemini `/v1beta/models/{model}:generateContent` native function-calling adapter."""

    transport_mode = "native_tools"

    def __init__(
        self,
        *,
        endpoint: str = "https://generativelanguage.googleapis.com",
        model: str,
        api_key: str,
        urlopen=None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.urlopen = urlopen
        self._call_seq = 0

    def step(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]],
        deadline: float | None = None,
        cancel: Callable[[], Any] | None = None,
    ) -> ProviderStep:
        self._call_seq += 1
        step_seq = self._call_seq
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        call_name_by_id: dict[str, str] = {}

        for m in messages:
            role = m.get("role")
            if role == "system":
                if isinstance(m.get("content"), str) and m["content"]:
                    system_parts.append(m["content"])
                continue
            if role == "user":
                contents.append({"role": "user", "parts": [{"text": str(m.get("content", ""))}]})
                continue
            if role == "assistant":
                parts: list[dict[str, Any]] = []
                if isinstance(m.get("content"), str) and m["content"]:
                    parts.append({"text": m["content"]})
                for tc in m.get("tool_calls") or ():
                    fn = tc.get("function") or {}
                    fname = str(fn.get("name", ""))
                    if tc.get("id"):
                        call_name_by_id[str(tc["id"])] = fname
                    raw_args = fn.get("arguments")
                    parsed_args = _strict_loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    parts.append({"functionCall": {"name": fname, "args": parsed_args if isinstance(parsed_args, dict) else {}}})
                contents.append({"role": "model", "parts": parts or [{"text": ""}]})
                continue
            if role == "tool":
                cid = str(m.get("tool_call_id", ""))
                fname = call_name_by_id.get(cid, "tool_result")
                raw_resp = m.get("content", "{}")
                try:
                    parsed_resp = _strict_loads(raw_resp) if isinstance(raw_resp, str) else raw_resp
                except ValueError:
                    parsed_resp = {"raw": str(raw_resp)}
                fr_part = {
                    "functionResponse": {
                        "name": fname,
                        "response": parsed_resp if isinstance(parsed_resp, dict) else {"result": parsed_resp},
                    }
                }
                if contents and contents[-1]["role"] == "user" and any("functionResponse" in p for p in contents[-1]["parts"]):
                    contents[-1]["parts"].append(fr_part)
                else:
                    contents.append({"role": "user", "parts": [fr_part]})

        payload: dict[str, Any] = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["function"]["name"],
                            "description": t["function"].get("description", ""),
                            "parameters": _strip_additional_properties(
                                t["function"].get("parameters", {"type": "object", "properties": {}})
                            ),
                        }
                        for t in tools
                    ]
                }
            ]

        # Pass API key strictly via header, never in URL query string.
        headers = {"x-goog-api-key": self.api_key} if self.api_key else {}
        url = f"{self.endpoint}/v1beta/models/{self.model}:generateContent"
        data = _http_post_json(
            url,
            payload,
            headers=headers,
            deadline=deadline,
            check_cancelled=cancel,
            transport_urlopen=self.urlopen,
        )
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error="Gemini 응답에 candidates[0]이 없습니다.",
            )
        if _token_limit(candidates[0].get("finishReason")):
            return ProviderStep(assistant_message={}, finish_reason=candidates[0]["finishReason"],
                                usage=data["usageMetadata"] if isinstance(data.get("usageMetadata"), dict) else {})
        content = candidates[0].get("content") or {}
        parts = content.get("parts")
        if not isinstance(parts, list):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error="Gemini 응답 content.parts가 목록이 아닙니다.",
            )
        texts: list[str] = []
        wire_calls: list[dict[str, Any]] = []
        parsed_calls: list[ToolCallV1] = []
        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
            if "functionCall" in part:
                fc = part["functionCall"]
                if not isinstance(fc, dict) or not isinstance(fc.get("name"), str):
                    return ProviderStep(
                        assistant_message={"role": "assistant", "content": "\n".join(texts)},
                        protocol_error=f"Gemini functionCall[{idx}] 형식이 올바르지 않습니다.",
                    )
                args = fc.get("args", {})
                if not isinstance(args, dict):
                    return ProviderStep(
                        assistant_message={"role": "assistant", "content": "\n".join(texts)},
                        protocol_error=f"Gemini functionCall[{idx}].args가 객체가 아닙니다.",
                    )
                cid = f"gemini-call-{step_seq}-{idx + 1}"
                parsed_calls.append(ToolCallV1(call_id=cid, tool_name=fc["name"], arguments=args))
                wire_calls.append({
                    "id": cid,
                    "type": "function",
                    "function": {"name": fc["name"], "arguments": json.dumps(args, ensure_ascii=False, allow_nan=False)},
                })

        joined_text = "\n".join(t for t in texts if t).strip() or None
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": joined_text}
        if wire_calls:
            assistant_msg["tool_calls"] = wire_calls
        usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        return ProviderStep(
            assistant_message=assistant_msg,
            tool_calls=tuple(parsed_calls),
            final_text=None if parsed_calls else (joined_text or ""),
            finish_reason=candidates[0].get("finishReason") if isinstance(candidates[0].get("finishReason"), str) else None,
            usage=dict(usage),
        )


class OpenScienceStructuredAdapter:
    """OpenScience CLI structured_action adapter enforcing strict <= 32 KiB action JSON."""

    transport_mode = "structured_action"

    def __init__(self, discuss_fn: Callable[[str], str]) -> None:
        self.discuss_fn = discuss_fn

    def step(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]],
        deadline: float | None = None,
        cancel: Callable[[], Any] | None = None,
    ) -> ProviderStep:
        _check_cancelled(cancel)
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("structured_action deadline exhausted")
        transcript_lines = []
        for m in messages:
            role = m.get("role", "user")
            content = m.get("content")
            if isinstance(content, str) and content:
                transcript_lines.append(f"[{role}] {content}")
            for tc in m.get("tool_calls") or ():
                fn = tc.get("function") or {}
                transcript_lines.append(f"[tool_call:{tc.get('id')}] {fn.get('name')}({fn.get('arguments')})")
        prompt = (
            "[structured_action 프로토콜]\n"
            f"사용 가능한 읽기 도구: {json.dumps([t['function']['name'] for t in tools], ensure_ascii=False)}\n"
            "도구가 필요하면 정확히 한 개의 JSON 객체 "
            '{"type":"tool_call","calls":[{"id":"c1","name":"...","arguments":{...}}]}'
            " 를 반환하고, 최종 답변은 "
            '{"type":"final","answer":"...","claims":[]}'
            " 로 반환하세요.\n\n" + "\n".join(transcript_lines)
        )
        raw = self.discuss_fn(prompt)
        _check_cancelled(cancel)
        raw_bytes = raw.encode("utf-8", errors="replace")
        if len(raw_bytes) > MAX_ACTION_MESSAGE_BYTES:
            return ProviderStep(
                assistant_message={"role": "assistant", "content": ""},
                protocol_error=f"structured_action 응답이 {MAX_ACTION_MESSAGE_BYTES}바이트(32KiB) 한도를 초과했습니다.",
            )
        stripped = raw.strip()
        if not stripped.startswith("{"):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": raw},
                final_text=raw,
                finish_reason="stop",
            )
        try:
            obj = _strict_loads(stripped)
        except ValueError as exc:
            return ProviderStep(
                assistant_message={"role": "assistant", "content": raw},
                protocol_error=f"structured_action JSON 손상: {exc}",
            )
        if not isinstance(obj, dict) or obj.get("type") not in {"tool_call", "final"}:
            return ProviderStep(
                assistant_message={"role": "assistant", "content": raw},
                protocol_error="structured_action 응답 type은 'tool_call' 또는 'final'이어야 합니다.",
            )
        if obj["type"] == "tool_call":
            calls_raw = obj.get("calls")
            if not isinstance(calls_raw, list) or not calls_raw:
                return ProviderStep(
                    assistant_message={"role": "assistant", "content": raw},
                    protocol_error="structured_action tool_call 응답에 비어 있지 않은 calls가 필요합니다.",
                )
            parsed_calls: list[ToolCallV1] = []
            wire_calls: list[dict[str, Any]] = []
            for idx, item in enumerate(calls_raw):
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    return ProviderStep(
                        assistant_message={"role": "assistant", "content": raw},
                        protocol_error=f"structured_action calls[{idx}] 형식이 잘못되었습니다.",
                    )
                cid = str(item.get("id") or f"action-{idx + 1}")
                call = ToolCallV1.from_wire(call_id=cid, name=item["name"], raw_arguments=item.get("arguments", {}))
                parsed_calls.append(call)
                wire_calls.append({
                    "id": cid,
                    "type": "function",
                    "function": {
                        "name": item["name"],
                        "arguments": json.dumps(call.arguments, ensure_ascii=False, allow_nan=False),
                    },
                })
            return ProviderStep(
                assistant_message={"role": "assistant", "content": None, "tool_calls": wire_calls},
                tool_calls=tuple(parsed_calls),
            )

        answer = obj.get("answer")
        if not isinstance(answer, str):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": raw},
                protocol_error="structured_action final 응답에 문자열 answer가 필요합니다.",
            )
        claims = obj.get("claims")
        if claims is not None and not isinstance(claims, list):
            return ProviderStep(
                assistant_message={"role": "assistant", "content": raw},
                protocol_error="structured_action claims는 목록이어야 합니다.",
            )
        return ProviderStep(
            assistant_message={"role": "assistant", "content": answer},
            final_text=answer,
            structured_claims=list(claims) if claims is not None else None,
            finish_reason="stop",
        )


# ------------------------------------------------------------------ Explicit Probe
def probe_provider_tools(
    provider: Any,
    *,
    timeout_seconds: float = 20.0,
    check_cancelled: Callable[[], Any] | None = None,
) -> ProviderCapabilities:
    """Explicit 2-POST live probe for provider tool-calling support.

    Setting config alone never marks probe_status='passed'. The host must observe:
      POST 1 -> harmless synthetic evidence_describe tool_call
      POST 2 -> final response after receiving synthetic ToolResultJSON
    """
    base_caps: ProviderCapabilities = (
        provider.capabilities() if hasattr(provider, "capabilities")
        else ProviderCapabilities(
            provider_id=getattr(provider, "id", "unknown"),
            model_id=getattr(provider, "model", "") or "",
            transport_mode="prompt_only",
            supported_tool_schema_version=None,
            max_context=None,
            configured=bool(provider.availability()[0]) if hasattr(provider, "availability") else False,
            probe_status="unsupported",
            verification_level="contract-verified",
        )
    )
    ok, reason = provider.availability() if hasattr(provider, "availability") else (False, "unavailable")
    if not ok:
        return ProviderCapabilities(
            **{
                **base_caps.to_dict(),
                "configured": False,
                "probe_status": "failed",
                "last_probe_at": _utc_now(),
                "verification_level": "contract-verified",
                "probe_reason": reason or "공급자가 구성되지 않았습니다.",
            }
        )
    if base_caps.transport_mode == "prompt_only" or not hasattr(provider, "step"):
        return ProviderCapabilities(
            **{
                **base_caps.to_dict(),
                "probe_status": "unsupported",
                "last_probe_at": _utc_now(),
                "verification_level": "contract-verified",
                "probe_reason": "프롬프트 전용 공급자는 도구 호출을 지원하지 않습니다.",
            }
        )

    probe_tool = next(
        t for t in TOOL_DECLARATIONS_V1 if t["function"]["name"] == "evidence_describe"
    )
    deadline = time.monotonic() + timeout_seconds
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are running a harmless connectivity probe. First call evidence_describe "
                'once with {"section": "overview"}, then summarize its synthetic result in one sentence.'
            ),
        },
        {
            "role": "user",
            "content": "Inspect synthetic probe-case-v1 evidence overview and reply once done.",
        },
    ]
    try:
        step1: ProviderStep = provider.step(
            messages, tools=[probe_tool], deadline=deadline, cancel=check_cancelled
        )
        if step1.protocol_error:
            raise ValueError(step1.protocol_error)
        if not step1.tool_calls or step1.tool_calls[0].canonical_name != "evidence.describe":
            raise ValueError("첫 번째 POST에서 evidence_describe 도구 호출이 관측되지 않았습니다.")

        call0 = step1.tool_calls[0]
        synthetic_result = ToolResultV1(
            call_id=call0.call_id,
            status="ok",
            data={
                "evidence_id": "probe-synthetic-case",
                "source_kind": "run",
                "solver_id": "calculix",
                "units": {"length": "mm", "force": "N"},
                "note": "synthetic connectivity probe payload",
            },
            error=None,
            evidence_refs=[{"kind": "evidence", "evidence_id": "probe-synthetic-case"}],
            provenance={
                "request_context_hash": "0" * 64,
                "corpus_revision": None,
                "source_hashes": {},
                "run_id": None,
                "frame_index": None,
                "units": {"length": "mm", "force": "N"},
                "basis": None,
                "measure": None,
            },
            limits={"truncated": False, "valid_count": None, "total_count": None},
            elapsed_ms=0.5,
        )
        messages.append(dict(step1.assistant_message))
        messages.append({
            "role": "tool",
            "tool_call_id": call0.call_id,
            "content": synthetic_result.to_bounded_json()[0],
        })
        step2: ProviderStep = provider.step(
            messages, tools=[probe_tool], deadline=deadline, cancel=check_cancelled
        )
        if step2.protocol_error:
            raise ValueError(step2.protocol_error)
        if step2.tool_calls or not (step2.final_text or "").strip():
            raise ValueError("두 번째 POST에서 유효한 최종 응답을 받지 못했습니다.")
    except Exception as exc:
        result_caps = ProviderCapabilities(
            **{
                **base_caps.to_dict(),
                "probe_status": "failed",
                "last_probe_at": _utc_now(),
                "verification_level": "contract-verified",
                "probe_reason": _redact_secret_text(
                    f"도구 연결 시험 실패: {exc}",
                    secrets=[str(getattr(provider, "api_key", "") or "")],
                ),
            }
        )
        if base_caps.probe_fingerprint:
            _PROBE_CACHE[base_caps.probe_fingerprint] = result_caps.to_dict()
        return result_caps

    passed_caps = ProviderCapabilities(
        **{
            **base_caps.to_dict(),
            "probe_status": "passed",
            "last_probe_at": _utc_now(),
            "verification_level": "live-provider-verified",
            "probe_reason": "2단계 도구 왕복 시험(POST 2회) 통과",
        }
    )
    if base_caps.probe_fingerprint:
        _PROBE_CACHE[base_caps.probe_fingerprint] = passed_caps.to_dict()
    return passed_caps


# ------------------------------------------------------------------ Multi-round Grounded Orchestrator
@dataclass(frozen=True)
class GroundedRunResult:
    status: str  # completed | budget_exhausted | failed | timed_out | cancelled
    reply: str
    error: str | None
    rounds: int
    tool_call_count: int
    provider_seconds: float
    events: list[dict[str, Any]]
    structured_claims: list[dict[str, Any]]
    unverified_claims: list[dict[str, Any]]
    capabilities: ProviderCapabilities


def _parse_final_answer(raw_text: str, explicit_claims: list[dict[str, Any]] | None) -> tuple[str, list[dict[str, Any]]]:
    text = (raw_text or "").strip()
    claims = list(explicit_claims or [])
    if text.startswith("{"):
        try:
            obj = _strict_loads(text)
        except ValueError:
            return text, claims
        if isinstance(obj, dict) and obj.get("type") == "final" and isinstance(obj.get("answer"), str):
            raw_claims = obj.get("claims")
            if isinstance(raw_claims, list):
                claims = [c for c in raw_claims if isinstance(c, dict)]
            return obj["answer"].strip(), claims
    return text, claims


def run_grounded_request(
    *,
    provider: Any,
    system_prompt: str,
    user_prompt: str,
    dispatcher: QueryToolDispatcher,
    max_rounds: int = MAX_TOOL_ROUNDS,
    max_calls_total: int = MAX_TOOL_CALLS_TOTAL,
    max_calls_per_round: int = MAX_TOOL_CALLS_PER_ROUND,
    provider_budget_seconds: float = PROVIDER_BUDGET_SECONDS,
    overall_deadline: float | None = None,
    check_cancelled: Callable[[], Any] | None = None,
    assessment=None,
    on_tool_event: Callable[[dict[str, Any]], None] | None = None,
    on_answer_delivery: Callable | None = None,
    prepare_numeric: Callable | None = None,
) -> GroundedRunResult:
    """Execute bounded multi-round tool-calling loop strictly within cae-read-v1 budgets."""
    caps: ProviderCapabilities = (
        provider.capabilities() if hasattr(provider, "capabilities")
        else ProviderCapabilities(
            provider_id=getattr(provider, "id", "unknown"),
            model_id=getattr(provider, "model", "") or "",
            transport_mode="native_tools",
            supported_tool_schema_version=TOOL_SCHEMA_VERSION,
            max_context=None,
            configured=True,
            probe_status="not_run",
            verification_level="contract-verified",
        )
    )
    prompt_budget = max(0, MAX_PROMPT_CHARS - len(system_prompt))
    if len(user_prompt) > prompt_budget:
        marker = "\n... [프롬프트 상한 절단]"
        keep = max(0, prompt_budget - len(marker))
        user_prompt = (user_prompt[:keep] + marker) if prompt_budget > len(marker) else user_prompt[:prompt_budget]

    tools = dispatcher.available_tool_declarations()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    rounds = assessment.rounds if assessment is not None else 0
    calls_used = 0
    provider_elapsed = 0.0
    events: list[dict[str, Any]] = []
    deadline = overall_deadline if overall_deadline is not None else (time.monotonic() + OVERALL_BUDGET_SECONDS)

    while True:
        _check_cancelled(check_cancelled)
        if assessment is not None:
            guidance = assessment.review(dispatcher.collected_corpus_specs.values(), max_rounds=max_rounds)
            if guidance:
                messages.append({"role": "user", "content": guidance})
            rounds = assessment.rounds
        now = time.monotonic()
        remaining_overall = deadline - now
        remaining_provider = provider_budget_seconds - provider_elapsed
        if remaining_overall <= 0.0 or remaining_provider <= 0.0:
            events.append({
                "stage": "provider",
                "status": "budget_exhausted",
                "reason": "예산 시간 초과",
                "round": rounds,
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="timed_out",
                reply="",
                error="공급자 응답 시간이 제한(cae-read-v1)을 초과했습니다.",
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=[],
                unverified_claims=[],
                capabilities=caps,
            )

        if rounds >= max_rounds:
            events.append({
                "stage": "provider",
                "status": "budget_exhausted",
                "reason": f"최대 반복 횟수({max_rounds}회) 초과",
                "round": rounds,
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="budget_exhausted",
                reply="",
                error=f"도구 호출 반복 상한({max_rounds}회)에 도달했습니다.",
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=[],
                unverified_claims=[],
                capabilities=caps,
            )

        rounds += 1
        step_deadline = min(deadline, now + remaining_provider)
        step_messages = _enforce_messages_char_budget(messages, max_chars=MAX_PROMPT_CHARS)
        call_started = time.monotonic()
        if assessment is not None:
            assessment.rounds = rounds
        try:
            _check_cancelled(check_cancelled)
            with literature_delivery.answer_boundary(provider, step_messages, rounds, on_answer_delivery):
                step: ProviderStep = provider.step(
                    step_messages,
                    tools=tools,
                    deadline=step_deadline,
                    cancel=check_cancelled,
                )
        except TimeoutError as exc:
            provider_elapsed += max(0.0, time.monotonic() - call_started)
            safe_timeout = _redact_secret_text(
                str(exc),
                secrets=[str(getattr(provider, "api_key", "") or "")],
            )
            events.append({
                "stage": "provider",
                "status": "timed_out",
                "round": rounds,
                "error": safe_timeout,
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="timed_out",
                reply="",
                error=safe_timeout or "공급자 호출 시간이 초과되었습니다.",
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=[],
                unverified_claims=[],
                capabilities=caps,
            )
        except RuntimeError as exc:
            provider_elapsed += max(0.0, time.monotonic() - call_started)
            safe_rt = _redact_secret_text(
                str(exc),
                secrets=[str(getattr(provider, "api_key", "") or "")],
            )
            if "cancel" in str(exc).lower():
                return GroundedRunResult(
                    status="cancelled",
                    reply="",
                    error=safe_rt,
                    rounds=rounds,
                    tool_call_count=calls_used,
                    provider_seconds=provider_elapsed,
                    events=events,
                    structured_claims=[],
                    unverified_claims=[],
                    capabilities=caps,
                )
            safe_err = _redact_secret_text(
                str(exc),
                secrets=[str(getattr(provider, "api_key", "") or "")],
            )
            events.append({
                "stage": "provider",
                "status": "failed",
                "round": rounds,
                "error": safe_err,
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="failed",
                reply="",
                error=safe_err,
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=[],
                unverified_claims=[],
                capabilities=caps,
            )
        except Exception as exc:
            provider_elapsed += max(0.0, time.monotonic() - call_started)
            if type(exc).__name__ == "Cancelled" or "cancel" in type(exc).__name__.lower():
                return GroundedRunResult(
                    status="cancelled",
                    reply="",
                    error=str(exc) or "cancelled",
                    rounds=rounds,
                    tool_call_count=calls_used,
                    provider_seconds=provider_elapsed,
                    events=events,
                    structured_claims=[],
                    unverified_claims=[],
                    capabilities=caps,
                )
            safe_err = _redact_secret_text(
                f"{type(exc).__name__}: {exc}",
                secrets=[str(getattr(provider, "api_key", "") or "")],
            )
            events.append({
                "stage": "provider",
                "status": "failed",
                "round": rounds,
                "error": safe_err,
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="failed",
                reply="",
                error=safe_err,
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=[],
                unverified_claims=[],
                capabilities=caps,
            )

        provider_elapsed += max(0.0, time.monotonic() - call_started)
        _check_cancelled(check_cancelled)

        if step.protocol_error:
            safe_proto = _redact_secret_text(
                step.protocol_error,
                secrets=[str(getattr(provider, "api_key", "") or "")],
            )
            events.append({
                "stage": "provider",
                "status": "failed",
                "round": rounds,
                "error": safe_proto,
                **({"finish_reason": step.finish_reason, "usage": step.token_usage()} if step.truncated else {}),
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="failed",
                reply="",
                error=safe_proto,
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=[],
                unverified_claims=[],
                capabilities=caps,
            )

        if not step.tool_calls:
            answer_text, claims = _parse_final_answer(step.final_text or "", step.structured_claims)
            if not answer_text:
                events.append({
                    "stage": "provider",
                    "status": "failed",
                    "round": rounds,
                    "error": "공급자가 빈 응답을 반환했습니다.",
                    "finished_at": _utc_now(),
                })
                return GroundedRunResult(
                    status="failed",
                    reply="",
                    error="공급자가 빈 응답을 반환했습니다.",
                    rounds=rounds,
                    tool_call_count=calls_used,
                    provider_seconds=provider_elapsed,
                    events=events,
                    structured_claims=[],
                    unverified_claims=[],
                    capabilities=caps,
                )
            events.append({
                "stage": "provider",
                "status": "completed",
                "round": rounds,
                "finish_reason": step.finish_reason,
                "usage": dict(step.usage),
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="completed",
                reply=answer_text,
                error=None,
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=claims,
                unverified_claims=[],
                capabilities=caps,
            )

        # Reject entire batch cleanly if round or total budget would be exceeded (never partial-execute!)
        batch_len = len(step.tool_calls)
        remaining_calls = max_calls_total - calls_used
        if batch_len > max_calls_per_round or batch_len > remaining_calls:
            events.append({
                "stage": "tool_dispatch",
                "status": "budget_exhausted",
                "round": rounds,
                "requested_calls": batch_len,
                "remaining_calls": remaining_calls,
                "max_calls_per_round": max_calls_per_round,
                "finished_at": _utc_now(),
            })
            return GroundedRunResult(
                status="budget_exhausted",
                reply="",
                error=(
                    f"도구 호출 예산 초과(요청 {batch_len}건, 남은 전체 허용 {remaining_calls}건, "
                    f"회당 상한 {max_calls_per_round}건)."
                ),
                rounds=rounds,
                tool_call_count=calls_used,
                provider_seconds=provider_elapsed,
                events=events,
                structured_claims=[],
                unverified_claims=[],
                capabilities=caps,
            )

        messages.append(dict(step.assistant_message))
        for call in step.tool_calls:
            _check_cancelled(check_cancelled)
            calls_used += 1
            result = dispatcher.dispatch(call, deadline=deadline, check_cancelled=check_cancelled)
            projection = (dispatcher.take_numeric_projection(result)
                          if prepare_numeric is not None and call.canonical_name == "evidence.query_field" else None)
            bounded_json, shrunk = result.to_bounded_json()
            event_data = {}
            if (projection is not None and not shrunk and result.status == "ok"
                    and not sensitive_literature(provider, bounded_json, call.call_id,
                                                 json.dumps(call.to_dict(), ensure_ascii=False))):
                offer = prepare_numeric(calls_used - 1, result, projection)
                if offer is not None:
                    bounded_json = offer.wire
                    event_data["numeric_offer"] = numeric_delivery.dispatch_binding(offer, call, calls_used - 1, rounds)
            if call.canonical_name == "knowledge.search":
                # Dispatch is a collection event. A later answer step may see
                # a smaller result, or never be launched at all.
                refs = result.evidence_refs
                entries = [dispatcher.collected_knowledge_entries.get(ref.get("citation")) for ref in refs]
                if sensitive_literature(provider, bounded_json, json.dumps(call.to_dict(), ensure_ascii=False), *(
                        value for entry in entries if entry for value in (entry.text, entry.topic))):
                    bounded_json = json.dumps({"status": "partial", "limits": {"truncated": True},
                                               "data": {"notice": "Sensitive literature withheld."}})
                    refs = []
                    shrunk = True
                    call_id = "[REDACTED]" if sensitive_literature(provider, call.call_id) else call.call_id
                    event_data.update(call={"call_id": call_id, "tool_name": call.tool_name, "arguments": {}},
                                      error=None, provenance={}, masked=True)
                bounded = _strict_loads(bounded_json)
                hits = {row["citation"] for row in (bounded.get("data") or {}).get("hits", ())}
                event_data.update(
                    collected_refs=refs, evidence_refs=[ref for ref in refs if ref["citation"] in hits],
                    tool_status=bounded.get("status", "partial"),
                    limits={**result.limits, "truncated": shrunk or result.limits.get("truncated", False)},
                )
            messages.append({
                "role": "tool",
                "tool_call_id": call.call_id,
                "content": bounded_json,
            })
            events.append({
                "stage": "tool_dispatch",
                "status": "completed" if result.status != "error" else "error",
                "round": rounds,
                "call": call.to_dict(),
                "tool_status": result.status,
                "error": result.error,
                "evidence_refs": result.evidence_refs,
                "provenance": result.provenance,
                "limits": result.limits,
                "elapsed_ms": result.elapsed_ms,
                "finished_at": _utc_now(),
                **event_data,
            })
            if on_tool_event is not None:
                on_tool_event(events[-1])


# ------------------------------------------------------------------ Built-in Retrieval Assessment Profiles
def _profile_record(profile_id: str, title: str, strict_solver: bool) -> dict[str, Any]:
    spec = {
        "schema_version": 1,
        "profile_id": profile_id,
        "strict_solver_scope": strict_solver,
        "require_approved_source_review": True,
        "require_exact_span_grounding": True,
    }
    return {
        "profile_id": profile_id,
        "title": title,
        "content_sha256": canonical_sha256(spec, exclude_keys=()),
        "spec": spec,
    }


BUILTIN_RETRIEVAL_PROFILES: dict[str, dict[str, Any]] = {
    "cae-lexical-grounding-v1": _profile_record(
        "cae-lexical-grounding-v1",
        "기본 근거 대조",
        strict_solver=False,
    ),
    "cae-strict-solver-scope-v1": _profile_record(
        "cae-strict-solver-scope-v1",
        "엄격 솔버·판본 대조",
        strict_solver=True,
    ),
}


def list_retrieval_profiles() -> list[dict[str, Any]]:
    """Return selectable UI descriptors for built-in retrieval assessment profiles."""
    from .relevance import PROFILE_ID, QUOTE_PROFILE_ID, profile_ref

    out: list[dict[str, Any]] = [
        {
            "label": "미평가 (선택 안 함)",
            "tooltip": "관련성 판정 프로필을 적용하지 않습니다 (unconfigured).",
            "ref": None,
        },
    ]
    for rec in BUILTIN_RETRIEVAL_PROFILES.values():
        out.append({
            "label": rec["title"],
            "tooltip": f"{rec['title']} ({rec['profile_id']})",
            "ref": {
                "profile_id": rec["profile_id"],
                "content_sha256": rec["content_sha256"],
            },
        })
    # Existing stored local-only profiles must never gain a provider call on upgrade.
    for profile_id, label in ((PROFILE_ID, "AI 문헌 관련성 판정"),
                              (QUOTE_PROFILE_ID, "AI 문헌 관련성 판정 (v2)")):
        out.append({
            "label": label,
            "tooltip": "현재 답변 공급자에게 질문과 문헌 후보를 별도 전송합니다. 답변과 합쳐 최대 4회 요청합니다.",
            "ref": profile_ref(profile_id),
        })
    return out


def evaluate_retrieval_profile(
    profile_ref: Mapping[str, Any] | None,
    plan: QueryPlan,
    candidates: Sequence[CorpusChunkSpec],
    *,
    source_review_refs: Sequence[ArtifactRefV1] = (),
    approved_source_reviews: Mapping[str, ArtifactRefV1] | None = None,
    assessment_trace_root: Path,
    assessment_rel_path: str,
    explicit_facets: Mapping[str, Any] | None = None,
) -> RetrievalDecisionV1 | None:
    """Evaluate candidate CorpusChunkSpecs under a pinned profile ref cleanly."""
    if profile_ref is None:
        return None
    profile_id = str(profile_ref.get("profile_id", "")).strip()
    profile_sha = profile_ref.get("content_sha256")
    record = BUILTIN_RETRIEVAL_PROFILES.get(profile_id)
    if record is None or profile_sha != record["content_sha256"] or not candidates:
        return None

    validate_relative_artifact_path(assessment_rel_path, root=assessment_trace_root)
    probe = build_retrieval_decision(
        plan,
        candidates,
        source_review_refs=source_review_refs,
        explicit_facets=explicit_facets,
        assessment_profile_id=profile_id,
        assessment_profile_sha256=profile_sha,
    )

    is_non_cae, non_cae_reason = classify_non_cae_intent(plan)
    checks: list[dict[str, Any]] = []
    all_citations: list[dict[str, Any]] = []
    strict_solver = bool(record["spec"]["strict_solver_scope"])

    for req in probe.requirements:
        matched_specs: list[CorpusChunkSpec] = []
        for spec in candidates:
            if req.facet == "solver":
                scopes = {
                    normalize_solver(v)
                    for v in spec.coverage_facets.get("solver_ids", ())
                    if isinstance(v, str)
                }
                if normalize_solver(req.expected) in scopes:
                    matched_specs.append(spec)
                elif not strict_solver and not scopes:
                    matched_specs.append(spec)
            elif req.facet == "edition":
                if spec.edition.removeprefix("v") == req.expected.removeprefix("v"):
                    matched_specs.append(spec)
            else:
                expected_cf = req.expected.casefold()
                text_cf = spec.text.casefold()
                tokens = [
                    tok for tok in expected_cf.replace("/", " ").replace("-", " ").replace("_", " ").split()
                    if len(tok) >= 2
                ]
                if expected_cf in text_cf or (tokens and all(tok in text_cf for tok in tokens)):
                    matched_specs.append(spec)

        spans = []
        for spec in matched_specs:
            span: dict[str, Any] = {
                "candidate_id": spec.citation,
                "start": 0,
                "end": min(len(spec.text), max(1, len(spec.text))),
            }
            if spec.page_start is not None:
                if spec.page_start == spec.page_end or spec.page_end is None:
                    span["page"] = spec.page_start
                else:
                    span["page_start"] = spec.page_start
                    span["page_end"] = spec.page_end
            spans.append(span)
            all_citations.append(span)

        checks.append({
            "requirement_id": req.requirement_id,
            "candidate_ids": [spec.citation for spec in matched_specs],
            "relation": "satisfied" if matched_specs else "missing",
            "quoted_spans": spans,
            "reason": (
                "프로필 기반 어휘·범위 대조 일치"
                if matched_specs
                else "해당 요구조건을 직접 입증하는 스팬이 후보에 없습니다."
            ),
        })

    trace_payload = {
        "schema": "caelab.retrieval_trace.v1",
        "assessment_id": probe.assessment_id,
        "query_plan_sha256": probe.query_plan_sha256,
        "candidate_set_sha256": probe.candidate_set_sha256,
        "candidate_ids": [spec.citation for spec in candidates],
        "events": [
            {
                "kind": "retrieval_completion",
                "status": "completed",
                "response": {"citations": all_citations},
            }
        ],
    }
    trace_bytes = canonical_json_bytes(trace_payload)
    trace_file = (assessment_trace_root / assessment_rel_path).resolve()
    trace_file.parent.mkdir(parents=True, exist_ok=True)
    trace_file.write_bytes(trace_bytes)
    trace_ref = ArtifactRefV1(
        id=f"assess-trace-{probe.assessment_id}",
        role="retrieval_trace",
        path=assessment_rel_path.replace("\\", "/"),
        sha256=hashlib.sha256(trace_bytes).hexdigest(),
        size=len(trace_bytes),
        format_id="cae-retrieval-trace-v1",
        producer=_ASSESSMENT_PRODUCER,
    )
    assessment_result = {
        "type": "retrieval_assessment",
        "checks": checks,
        "limitations": (
            []
            if approved_source_reviews
            else ["승인된 소스 리뷰 오버레이가 없어 supported 승격은 보류됩니다."]
        ),
        "out_of_scope": {
            "is_non_cae": bool(is_non_cae),
            "original_spans": [plan.original_text] if is_non_cae else [],
            "reason": non_cae_reason or "",
        },
    }
    return build_retrieval_decision(
        plan,
        candidates,
        source_review_refs=source_review_refs,
        approved_source_reviews=approved_source_reviews,
        assessment_profile_id=profile_id,
        assessment_profile_sha256=profile_sha,
        assessment_result=assessment_result,
        assessment_trace_ref=trace_ref,
        assessment_trace_root=assessment_trace_root,
        explicit_facets=explicit_facets,
    )
