"""One explicitly requested review of a host-frozen prompt, without tools or fallback.

A completed *transport* still needs the host's full answer-review schema and
evidence checks. No provider diagnostic or partial text is a review.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import io
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ..artifact_refs import canonical_json_bytes
from . import experts
from .provider_steps import _strict_loads, sensitive_literature
from .query_tools import (
    MAX_ACTION_MESSAGE_BYTES, MAX_PROMPT_CHARS, MAX_RESULT_CHARS, PROVIDER_BUDGET_SECONDS,
)

_MAX_HTTP_BYTES = 1024 * 1024  # Envelope, escaped JSON and usage metadata.


@dataclass(frozen=True)
class ReviewResponse:
    status: str
    raw: str = field(default="", repr=False)
    request_count: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    error_code: str | None = None
    launch_unconfirmed: bool = False


class _Cancelled(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _open_http(req, *, timeout):
    return urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout)


def _fixed_messages(messages):
    system, user = messages
    for message, role in ((system, "system"), (user, "user")):
        if (type(message) is not dict or set(message) != {"role", "content"} or message["role"] != role
                or type(message["content"]) is not str or not message["content"].strip()
                or "\0" in message["content"]):
            raise ValueError
    return system["content"], user["content"]


def _sensitive_json(provider, value):
    # Re-serializing would hide tabs, newlines and escaped credentials again.
    if isinstance(value, dict):
        return any(sensitive_literature(provider, key) or _sensitive_json(provider, child)
                   for key, child in value.items())
    if isinstance(value, list):
        return any(_sensitive_json(provider, child) for child in value)
    return isinstance(value, str) and sensitive_literature(provider, value)


def _sensitive(provider, text):
    if sensitive_literature(provider, text):
        return True
    try:
        decoded = _strict_loads(text)
    except ValueError:
        return False  # The system instruction and question may be plain text.
    return _sensitive_json(provider, decoded)


def _only(items):
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise ValueError
    return items[0]


def _http_text(provider, data):
    """Check the original envelope before adapters select, join or strip text."""
    if not isinstance(data, dict) or data.get("error"):
        raise ValueError
    if isinstance(provider, experts.AnthropicProvider):
        part = _only(data["content"])
        if data.get("stop_reason") != "end_turn" or part.get("type") != "text":
            raise ValueError
        return part["text"]
    if isinstance(provider, experts.GeminiProvider):
        candidate = _only(data["candidates"])
        part = _only(candidate["content"]["parts"])
        if (candidate.get("finishReason") != "STOP" or data.get("promptFeedback", {}).get("blockReason")
                or "functionCall" in part or part.get("thought") or "executableCode" in part):
            raise ValueError
        return part["text"]
    choice = _only(data["choices"])
    message = choice["message"]
    if (choice.get("finish_reason") != "stop" or message.get("role") != "assistant"
            or message.get("refusal") not in (None, "") or message.get("tool_calls") not in (None, [])
            or message.get("function_call") is not None):
        raise ValueError
    return message["content"]


def _validate_cli(stdout):
    """The CLI must complete one text response without a tool or interrupted step."""
    events = [_strict_loads(line) for line in stdout.splitlines() if line.strip()]
    _only([e for e in events if e.get("type") == "done"])
    _only([e for e in events if e.get("type") == "text"])
    for event in events:
        if event.get("type") in {"tool_use", "tool_call", "error", "refusal"}:
            raise ValueError
        if event.get("type") == "step_finish" and event.get("part", {}).get("reason") != "stop":
            raise ValueError
    if events[-1].get("type") != "done":
        raise ValueError
    return events


class _Attempt:
    def __init__(self, provider, deadline, check_cancelled):
        self.provider = provider
        self.deadline = min(deadline, time.monotonic() + PROVIDER_BUDGET_SECONDS)
        self.check_cancelled = check_cancelled
        self.stopped = threading.Event()
        self.gate = threading.Lock()
        self.sent = 0
        self.launch_unconfirmed = False
        self.usage = {}

    def check(self):
        if self.stopped.is_set():
            raise _Cancelled
        if self.check_cancelled is not None:
            try:
                if self.check_cancelled() is True:
                    raise _Cancelled
            except TimeoutError:
                raise
            except Exception:
                self.stopped.set()
                raise _Cancelled from None
        if not time.monotonic() < self.deadline:
            raise TimeoutError

    def _before_send(self):
        self.check()
        if self.sent or self.launch_unconfirmed:
            raise ValueError

    def _launch(self, *args, **kwargs):
        # Process creation itself may block. Freeze the in-flight state for a
        # cancellation without claiming that the child has already started.
        with self.gate:
            self._before_send()
            self.launch_unconfirmed = True
        try:
            child = subprocess.Popen(*args, **kwargs)
        except Exception:
            with self.gate:
                self.launch_unconfirmed = False
            raise
        with self.gate:
            self.launch_unconfirmed = False
            self.sent = 1
            if self.stopped.is_set():
                self.provider.transport.cancel()
        # SubscriptionTransport owns the handle, including late cleanup.
        return child

    def _post(self, req, *, timeout):
        # Check the final serialized payload, not just the adapter's inputs.
        system, user = self.prompt
        if isinstance(self.provider, experts.GeminiProvider):
            expected = {"systemInstruction": {"parts": [{"text": system}]},
                        "contents": [{"role": "user", "parts": [{"text": user}]}]}
        elif isinstance(self.provider, experts.AnthropicProvider):
            expected = {"system": system, "model": self.provider.model, "max_tokens": self.max_tokens,
                        "messages": [{"role": "user", "content": user}]}
        else:
            expected = {"model": self.provider.model, "stream": False,
                        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if req.get_method() != "POST" or req.data != canonical_json_bytes(expected):
            raise ValueError
        with self.gate:
            self._before_send()
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError
            self.sent = 1  # One transport attempt even on HTTP or connection failure.
        try:
            with _open_http(req, timeout=timeout) as response:
                body = response.read(_MAX_HTTP_BYTES + 1)
                if len(body) > _MAX_HTTP_BYTES or getattr(response, "length", None):
                    raise ValueError  # Oversized, or fewer bytes than Content-Length.
        except urllib.error.HTTPError as exc:
            exc.close()  # Never forward the server's diagnostic or authentication details.
            raise OSError from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TimeoutError from None
            raise OSError from None
        self.check()
        self.envelope = body
        return io.BytesIO(body)

    def send(self):
        self.check()
        if not self.provider.availability()[0]:
            return self.failure("provider_unavailable")
        system, user = self.prompt
        if _sensitive(self.provider, system) or _sensitive(self.provider, user):
            raise ValueError
        if isinstance(self.provider, experts.OpenScienceProvider):
            raw = self.provider.transport.discuss(
                system + "\n\n" + user, deadline=self.deadline, launch=self._launch, read_events=_validate_cli,
            )
        else:
            url = urllib.parse.urlsplit(self.provider.endpoint)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
                return self.failure("provider_unavailable")
            adapter = self.provider._adapter()
            self.max_tokens = getattr(adapter, "max_tokens", None)
            adapter.urlopen = self._post
            step = adapter.step(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                tools=(), deadline=self.deadline, cancel=self.check,
            )
            self.usage = {k: n for k, n in step.token_usage().items() if n >= 0}
            if step.protocol_error or step.tool_calls or not step.final_text:
                raise ValueError
            raw = _http_text(self.provider, _strict_loads(self.envelope))
        self.check()
        if (self.sent != 1 or not isinstance(raw, str) or len(raw) > MAX_RESULT_CHARS
                or len(raw.encode()) > MAX_ACTION_MESSAGE_BYTES):
            raise ValueError
        decoded = _strict_loads(raw)
        if (not isinstance(decoded, dict) or sensitive_literature(self.provider, raw)
                or _sensitive_json(self.provider, decoded)):
            raise ValueError
        canonical_json_bytes(decoded)  # Reject invalid Unicode and non-finite values.
        return ReviewResponse("completed", raw, self.sent, self.usage)

    def failure(self, code):
        status = code if code in {"cancelled", "timed_out"} else "failed"
        return ReviewResponse(status, request_count=self.sent, usage=self.usage,
                              error_code=code, launch_unconfirmed=self.launch_unconfirmed)

    def run(self, responses):
        try:
            result = self.send()
        except _Cancelled:
            result = self.failure("cancelled")
        except TimeoutError:
            result = self.failure("timed_out")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
            result = self.failure("invalid_provider_action")
        except Exception:
            result = self.failure("provider_error")
        responses.put(result)


def request_review(provider, messages, *, deadline: float, check_cancelled=None) -> ReviewResponse:
    """Send the frozen pair once. The caller supplies an absolute monotonic deadline."""
    attempt = _Attempt(provider, deadline, check_cancelled)
    if type(provider) not in (
        experts.OpenAICompatibleProvider, experts.LocalLLMProvider, experts.OpenAIProvider,
        experts.OpenRouterProvider, experts.AnthropicProvider, experts.GeminiProvider, experts.OpenScienceProvider,
    ):
        return attempt.failure("provider_unavailable")
    try:
        attempt.prompt = _fixed_messages(messages)
        if sum(map(len, attempt.prompt)) + 2 > MAX_PROMPT_CHARS:
            return attempt.failure("budget_exhausted")
    except (ValueError, TypeError):
        return attempt.failure("invalid_provider_action")
    responses = queue.Queue(maxsize=1)
    try:
        attempt.check()
        threading.Thread(target=attempt.run, args=(responses,), name="expert-review", daemon=True).start()
        while True:
            attempt.check()
            try:
                result = responses.get(timeout=max(0, min(.05, attempt.deadline - time.monotonic())))
            except queue.Empty:
                continue
            attempt.check()
            if result.status not in {"cancelled", "timed_out"}:
                return result
            status = result.status
            break
    except (_Cancelled, TimeoutError) as error:
        status = "cancelled" if isinstance(error, _Cancelled) else "timed_out"
    # Blocking HTTP reads may finish later. The worker has no access to host
    # storage and its private queue is never consumed again.
    with attempt.gate:
        attempt.stopped.set()
        result = attempt.failure(status)
    try:
        provider.cancel()
    except Exception:
        # A failed local stop cannot validate late output or expose a diagnostic.
        pass
    return result
