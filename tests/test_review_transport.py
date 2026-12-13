"""Isolated request/response checks. No model, account or system profile is used."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import subprocess
import sys
import threading
import time

import pytest

from caelab.assist import experts, openscience, review_transport as transport
from test_openscience_provider import NativeProcess, configured  # noqa: F401 — temporary CLI profile


SYSTEM = "고정된 자료로만 별도 검토합니다."
USER = '{"answer":"고정 답변","shown_chunks":["문헌 인용\\n두 번째 줄"]}'
RAW = ' {"type":"answer_review","segments":[]} \r\n'
KEY = "isolated-test-credential"


def _messages():
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": USER}]


def _chat(text=RAW, finish="stop", **extra):
    message = {"role": "assistant", "content": text, **extra}
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": {"total_tokens": 9, "input_tokens": True, "completion_tokens": -1, "diagnostic": KEY}}


def _call(provider, messages=None, seconds=5, **kwargs):
    return transport.request_review(provider, _messages() if messages is None else messages,
                                    deadline=time.monotonic() + seconds, **kwargs)


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("CAELAB_EXPERT_ENDPOINT", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("CAELAB_EXPERT_MODEL", "review-test")
    monkeypatch.setenv("CAELAB_EXPERT_API_KEY", KEY)
    return experts.LocalLLMProvider()


@pytest.fixture
def server(local, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.requests.append((self.path, body))
            self.send_response(self.server.status)
            self.send_header("Content-Type", "application/json")
            if 300 <= self.server.status < 400:
                self.send_header("Location", "/elsewhere")
            if self.server.incomplete:
                self.send_header("Content-Length", str(len(json.dumps(self.server.reply)) + 1))
            self.end_headers()
            self.wfile.write(json.dumps(self.server.reply).encode())

        def do_GET(self):
            self.server.requests.append((self.path, {}))
            self.send_error(500)

        def log_message(self, *args):
            pass

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        http.requests, http.status, http.reply, http.incomplete = [], 200, _chat(), False
        monkeypatch.setenv("CAELAB_EXPERT_ENDPOINT", f"http://127.0.0.1:{http.server_port}")
        worker = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        try:
            yield http
        finally:
            http.shutdown()
            worker.join(2)


@pytest.mark.parametrize("provider_id", ["local_llm", "openai", "openai_compatible", "openrouter", "anthropic", "gemini"])
def test_one_post_with_only_the_original_system_and_user(server, provider_id):
    provider = experts.get_provider(provider_id)
    if provider_id == "anthropic":
        server.reply = {"content": [{"type": "text", "text": RAW}], "stop_reason": "end_turn",
                        "usage": {"total_tokens": 9}}
    if provider_id == "gemini":
        server.reply = {"candidates": [{"content": {"parts": [{"text": RAW}]}, "finishReason": "STOP"}],
                        "usageMetadata": {"total_tokens": 9}}
    result = _call(provider)
    assert result == transport.ReviewResponse("completed", RAW, 1, {"total_tokens": 9})
    assert len(server.requests) == 1
    path, body = server.requests[0]
    if provider_id == "anthropic":
        assert path == "/v1/messages"
        assert body == {"system": SYSTEM, "messages": _messages()[1:], "model": provider.model, "max_tokens": 2048}
    elif provider_id == "gemini":
        assert path == "/v1beta/models/review-test:generateContent"
        assert body == {"systemInstruction": {"parts": [{"text": SYSTEM}]},
                        "contents": [{"role": "user", "parts": [{"text": USER}]}]}
    else:
        assert path == "/chat/completions"
        assert body == {"messages": _messages(), "model": provider.model, "stream": False}


@pytest.mark.parametrize("status", [302, 307, 401, 503])
def test_no_followup_request_or_private_http_error(server, status):
    server.status, server.reply = status, {"detail": KEY}
    result = _call(experts.OpenAICompatibleProvider())
    assert result == transport.ReviewResponse("failed", request_count=1, error_code="provider_error")
    assert len(server.requests) == 1


def test_incomplete_http_body_never_counts_as_a_review_even_if_json_parses(server):
    server.incomplete = True
    result = _call(experts.OpenAICompatibleProvider())
    assert result == transport.ReviewResponse("failed", request_count=1, error_code="invalid_provider_action")
    assert len(server.requests) == 1


def _intercept(monkeypatch, body):
    sent = []

    def post(req, *, timeout):
        sent.append((json.loads(req.data), timeout))
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(transport, "_open_http", post)
    return sent


@pytest.mark.parametrize("provider_id,body", [
    ("local_llm", _chat(finish="length")),
    ("local_llm", _chat(finish="content_filter")),
    ("local_llm", _chat(finish=None)),
    ("local_llm", _chat(refusal=KEY)),
    ("local_llm", _chat(function_call={"name": "foo"})),
    ("local_llm", _chat(function_call={})),
    ("local_llm", _chat(tool_calls=[{"id": "one", "function": {"name": "foo", "arguments": "{}"}}])),
    ("local_llm", {"choices": _chat()["choices"] * 2}),
    ("anthropic", {"stop_reason": "max_tokens", "content": [{"type": "text", "text": RAW}]}),
    ("anthropic", {"stop_reason": "end_turn", "content": [{"type": "text", "text": RAW}, {"type": "tool_use"}]}),
    ("gemini", {"candidates": [{"finishReason": "SAFETY", "content": {"parts": [{"text": RAW}]}}]}),
    ("gemini", {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": RAW, "functionCall": {}}]}}]}),
    ("gemini", {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": RAW}]}}],
                "promptFeedback": {"blockReason": "SAFETY"}}),
])
def test_valid_looking_content_cannot_override_an_incomplete_or_mixed_response(local, monkeypatch, provider_id, body):
    calls = _intercept(monkeypatch, body)
    result = _call(experts.get_provider(provider_id))
    assert result.status == "failed" and not result.raw and result.error_code == "invalid_provider_action"
    assert result.request_count == len(calls) == 1
    if provider_id == "local_llm" and body.get("usage"):
        assert result.usage == {"total_tokens": 9}


@pytest.mark.parametrize("raw", [
    '{"r":1,"r":2}', '{"r":NaN}', '{"r":"isolated-test-credential"}',
    '{"r":"\\u0069solated-test-credential"}', '{"r":"Bearer secret-private"}',
    '{"r":"http://127.0.0.1:1/v1"}', '{"r":"\\ud800"}', '\x60\x60\x60json\n{}\n\x60\x60\x60',
    '{"r":"' + '가' * 11000 + '"}', ' ' * 20000 + '{}',
], ids=["duplicate", "nonfinite", "key", "escaped-key", "authorization", "endpoint", "unicode", "fence", "bytes", "chars"])
def test_rejects_invalid_sensitive_and_oversized_actions_without_returning_fragments(local, monkeypatch, raw):
    sent = _intercept(monkeypatch, _chat(raw))
    result = _call(local)
    assert result.status == "failed" and result.error_code == "invalid_provider_action"
    assert result.request_count == len(sent) == 1 and not result.raw
    assert KEY not in repr(result)


def test_exact_input_budget_without_trimming_or_history_and_no_unknown_provider_fallback(local, monkeypatch):
    calls = _intercept(monkeypatch, _chat())
    messages = _messages()
    messages[1]["content"] = "문" * (60000 - 2 - len(SYSTEM))
    result = _call(local, messages, seconds=180)
    assert result.status == "completed" and result.request_count == 1
    assert calls[0][0]["messages"] == messages and 0 < calls[0][1] <= 60
    messages[1]["content"] += "x"
    result = _call(local, messages)
    assert result == transport.ReviewResponse("failed", error_code="budget_exhausted")
    for invalid in (_messages() + _messages(), _messages()[::-1], [],
                    [_messages()[0], dict(_messages()[1], tools=[])],
                    [_messages()[0], {"role": "user", "content": '{"key":"\\u0069solated-test-credential"}'}],
                    [_messages()[0], {"role": "user", "content": KEY}]):
        assert _call(local, invalid) == transport.ReviewResponse("failed", error_code="invalid_provider_action")
    local.model = ""
    assert _call(local, messages=_messages()) == transport.ReviewResponse("failed", error_code="provider_unavailable")
    assert _call(experts.UnavailableProvider(KEY)) == transport.ReviewResponse("failed", error_code="provider_unavailable")
    assert len(calls) == 1


def test_adapter_cannot_silently_add_or_drop_content_before_the_send(local, monkeypatch):
    calls = _intercept(monkeypatch, _chat())
    adapter = local._adapter()
    step = adapter.step

    def altered(messages, **kwargs):
        messages[1]["content"] = "다른 문헌"
        return step(messages, **kwargs)

    monkeypatch.setattr(adapter, "step", altered)
    monkeypatch.setattr(local, "_adapter", lambda: adapter)
    result = _call(local)
    assert result == transport.ReviewResponse("failed", error_code="invalid_provider_action")
    assert not calls


@pytest.mark.parametrize("status", ["cancelled", "timed_out"])
def test_blocked_http_does_not_change_terminal_state_or_start_another_send(local, monkeypatch, status):
    entered, release, done, stopped = (threading.Event() for _ in range(4))
    calls = []

    def blocked(req, *, timeout):
        calls.append(timeout)
        entered.set()
        release.wait(3)
        done.set()
        return io.BytesIO(json.dumps(_chat()).encode())

    monkeypatch.setattr(transport, "_open_http", blocked)
    monkeypatch.setattr(local, "cancel", stopped.set)
    try:
        seconds = .25 if status == "timed_out" else 2
        result = _call(local, seconds=seconds, check_cancelled=entered.is_set if status == "cancelled" else None)
        assert stopped.is_set() and entered.is_set() and not done.is_set()
        assert result == transport.ReviewResponse(status, request_count=1, error_code=status)
    finally:
        release.set()
    assert done.wait(2) and len(calls) == 1 and 0 < calls[0] <= seconds
    assert not result.raw


def test_cancellation_or_elapsed_deadline_before_start_never_sends(local, monkeypatch):
    sent = _intercept(monkeypatch, _chat())

    def cancel():
        raise RuntimeError(KEY)

    monkeypatch.setattr(local, "cancel", cancel)
    assert _call(local, check_cancelled=cancel) == transport.ReviewResponse("cancelled", error_code="cancelled")
    assert _call(local, seconds=-1) == transport.ReviewResponse("timed_out", error_code="timed_out")
    assert not sent


@pytest.mark.parametrize("structured", [False, True])
def test_subscription_sends_the_same_utf8_file_only_once_to_isolated_child(configured, monkeypatch, structured):
    profile, binary = configured
    expected = hashlib.sha256((SYSTEM + "\n\n" + USER).encode()).hexdigest()
    popen, commands = subprocess.Popen, []
    script = (
        "import sys, json, hashlib; "
        "digest=hashlib.sha256(sys.stdin.buffer.read()).hexdigest(); "
        "reply=json.dumps({'type':'answer_review','digest':digest}); "
        "print(json.dumps({'type':'text','part':{'text':reply}})); "
        "print(json.dumps({'type':'done','status':'completed'}))"
    )

    def launch(command, **kwargs):
        assert command[0] == str(binary)
        commands.append(command)
        return popen([sys.executable, "-I", "-c", script], **kwargs)

    monkeypatch.setattr(openscience.subprocess, "Popen", launch)
    result = _call(experts.OpenScienceProvider(structured_action=structured))
    assert result.status == "completed" and result.request_count == len(commands) == 1
    assert json.loads(result.raw) == {"type": "answer_review", "digest": expected}
    assert 0 < int(commands[0][commands[0].index("--deadline") + 1]) <= 5
    assert "--deny-prompts" in commands[0] and not list((profile / "temp").iterdir())


@pytest.mark.parametrize("failure", ["launch", "missing_done", "tool", "limit", "duplicate", "tail", "refused", "bad_done"])
def test_cli_counts_only_a_started_child_and_requires_uninterrupted_completion(configured, monkeypatch, failure):
    profile, _ = configured
    text = {"type": "text", "part": {"text": RAW}}
    done = {"type": "done", "status": "completed"}
    events = {
        "launch": [],
        "missing_done": [text],
        "tool": [text, {"type": "tool_use"}, done],
        "limit": [text, {"type": "step_finish", "part": {"reason": "length"}}, done],
        "duplicate": [text, text, done],
        "tail": [done, text],
        "refused": [text, {"type": "done", "status": KEY}],
        "bad_done": [text],
    }[failure]
    started = []

    def launch(command, **kwargs):
        if failure == "launch":
            raise OSError(KEY)
        body = "\n".join(json.dumps(e) for e in events)
        if failure == "bad_done":
            body += '\n{"type":"done","status":"failed","status":"completed"}'
        child = NativeProcess(body)
        child.returncode = 0  # No real PID belongs to this fake process.
        started.append(child)
        return child

    monkeypatch.setattr(openscience.subprocess, "Popen", launch)
    result = _call(experts.OpenScienceProvider())
    assert result.status == "failed" and result.request_count == len(started) == int(failure != "launch")
    assert KEY not in repr(result) and not result.raw and not list((profile / "temp").iterdir())


def test_subscription_aborted_during_preflight_never_launches_late(configured, monkeypatch):
    provider = experts.OpenScienceProvider()
    install = provider.transport._installation
    entered, release, finished = (threading.Event() for _ in range(3))
    launches = []

    def verify(*, verify_binary=False):
        if verify_binary:
            entered.set()
            release.wait(3)
        return install(verify_binary=verify_binary)

    def launch(*args, **kwargs):
        launches.append(True)
        raise OSError("unexpected")

    original = provider.transport.discuss

    def discuss(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(provider.transport, "_installation", verify)
    monkeypatch.setattr(provider.transport, "discuss", discuss)
    monkeypatch.setattr(openscience.subprocess, "Popen", launch)
    try:
        result = _call(provider, check_cancelled=entered.is_set)
        assert result == transport.ReviewResponse("cancelled", error_code="cancelled")
        assert provider.transport.cancelled.is_set()
    finally:
        release.set()
    assert finished.wait(2) and not launches


def test_subscription_cancel_during_wait_signals_only_the_owned_child(configured, monkeypatch):
    provider = experts.OpenScienceProvider()
    child = NativeProcess(KEY, blocked=True)
    cleaned = threading.Event()
    stopped = []

    def stop(process):
        stopped.append(process)
        child.returncode = -9
        cleaned.set()

    monkeypatch.setattr(openscience.subprocess, "Popen", lambda *a, **kw: child)
    monkeypatch.setattr(provider.transport, "_stop", stop)
    result = _call(provider, check_cancelled=child.entered.is_set)
    assert result == transport.ReviewResponse("cancelled", request_count=1, error_code="cancelled")
    assert provider.transport.cancelled.is_set() and cleaned.wait(2) and stopped == [child]


@pytest.mark.parametrize("separator", ["\t", "\n", "\r\n"])
@pytest.mark.parametrize("as_key", [False, True])
def test_reject_decoded_authentication_in_nested_keys_and_values(local, monkeypatch, separator, as_key):
    token = "Bearer" + separator + "inert-demo"
    detail = {token: "ignored"} if as_key else {"reason": token}
    raw = json.dumps({"items": [detail]})
    calls = _intercept(monkeypatch, _chat(raw))
    messages = _messages()
    messages[1]["content"] = raw
    assert _call(local, messages) == transport.ReviewResponse("failed", error_code="invalid_provider_action")
    assert not calls
    result = _call(local)
    assert result.status == "failed" and not result.raw and result.error_code == "invalid_provider_action"
    assert result.request_count == len(calls) == 1


@pytest.mark.parametrize("status", ["cancelled", "timed_out"])
def test_wait_during_process_creation_returns_unconfirmed_then_cleans_late_child(configured, monkeypatch, status):
    profile, binary = configured
    provider = experts.OpenScienceProvider()
    entered, release, finished = (threading.Event() for _ in range(3))
    popen = subprocess.Popen
    original = provider.transport.discuss
    children = []

    def delayed_start(command, **kwargs):
        assert command[0] == str(binary)
        entered.set()
        release.wait(4)
        child = popen([sys.executable, "-I", "-c", "import time; time.sleep(15)"], **kwargs)
        children.append(child)
        return child

    def stop_owned(command, **kwargs):
        # Exercise the actual cleanup path with a portable stand-in for taskkill.
        child, = children
        assert command == ["taskkill", "/PID", str(child.pid), "/T", "/F"]
        child.kill()

    def discuss(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(openscience.subprocess, "Popen", delayed_start)
    monkeypatch.setattr(openscience.subprocess, "run", stop_owned)
    monkeypatch.setattr(provider.transport, "discuss", discuss)
    try:
        result = _call(provider, seconds=.3 if status == "timed_out" else 2,
                       check_cancelled=entered.is_set if status == "cancelled" else None)
        assert entered.is_set() and not children and not finished.is_set()
        assert provider.transport.cancelled.is_set()
        assert result == transport.ReviewResponse(status, error_code=status, launch_unconfirmed=True)
    finally:
        release.set()
        finished.wait(4)
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
                pytest.fail("A child created after cancellation was not stopped")
    assert finished.is_set() and len(children) == 1 and children[0].poll() is not None
    assert not list((profile / "temp").iterdir())
    assert result.launch_unconfirmed and result.request_count == 0 and not result.raw
