"""Free models answer first; Claude is called on Anthropic only when they fail."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as N

import httpx2
import openai
import pytest

from app.config import Settings
from app.pipeline import ModelReply
from app.providers import ClaudeBackup, EmptyReplyError, OpenAIChat

REPLY = {"answer": "from claude", "can_answer": True, "sources": []}
MESSAGES = [{"role": "system", "content": "Use only evidence"}, {"role": "user", "content": "hi"}]


@pytest.fixture
def anthropic_server():
    state = N(seen=[], status=200, stop_reason="end_turn", text=json.dumps(REPLY))

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.seen.append(N(path=self.path, body=body, headers=dict(self.headers)))
            out = {"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                   "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": state.text}],
                   "stop_reason": state.stop_reason, "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 7}}
            if state.status != 200:
                out = {"type": "error", "error": {"type": "invalid_request_error", "message": "credit balance is too low"}}
            data = json.dumps(out).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{srv.server_port}"
    yield state
    srv.shutdown()
    srv.server_close()


def _settings(**kw):
    base = dict(chat_base_url="https://openrouter.ai/api/v1", chat_api_key="sk-or", openai_api_key="",
                chat_model="nvidia/nemotron-3.5-super-vl:free", chat_free_only=True,
                chat_paid_fallback_model="claude-haiku-5-5", anthropic_api_key="sk-ant-test")
    return Settings(**{**base, **kw})


def _chat(server, primary):
    async def create(**kwargs):
        if isinstance(primary, Exception):
            raise primary
        return primary

    c = OpenAIChat(_settings())
    c.client = N(chat=N(completions=N(create=create)))
    c.claude.client.base_url = server.url
    return c


def _error(cls, code):
    req = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    return cls("boom", response=httpx2.Response(code, request=req), body=None)


def _ok(content):
    return N(model="free", choices=[N(message=N(content=content))])


async def test_free_reply_never_calls_claude(anthropic_server):
    assert await _chat(anthropic_server, _ok("free-ok")).complete(MESSAGES, json_mode=True) == "free-ok"
    assert anthropic_server.seen == []


@pytest.mark.parametrize("primary", [
    _error(openai.RateLimitError, 429), _error(openai.AuthenticationError, 401), _error(openai.NotFoundError, 404),
    openai.APITimeoutError(request=httpx2.Request("POST", "https://openrouter.ai")),
    _ok(""), _ok(None), N(model="free", choices=None),
], ids=["rate-limit", "auth", "missing-model", "timeout", "empty", "null", "no-choices"])
async def test_claude_answers_when_free_models_fail(anthropic_server, primary):
    out = await _chat(anthropic_server, primary).complete(MESSAGES, json_mode=True, max_tokens=700)
    assert ModelReply.model_validate_json(out, strict=True).answer == "from claude"


async def test_claude_request_shape_and_credential(anthropic_server):
    await _chat(anthropic_server, _error(openai.RateLimitError, 429)).complete(MESSAGES, json_mode=True, max_tokens=700)
    req = anthropic_server.seen[0]
    assert req.path == "/v1/messages" and req.body["model"] == "claude-haiku-5-5"
    assert req.body["system"] == "Use only evidence" and req.body["messages"] == [{"role": "user", "content": "hi"}]
    assert req.body["output_config"]["effort"] == "low"
    assert set(req.body["output_config"]["format"]["schema"]["required"]) == set(ModelReply.model_fields)
    assert req.body["max_tokens"] > 700                                  # room for thinking
    assert not {"temperature", "response_format", "thinking"} & set(req.body)  # Haiku 5.5 rejects sampling settings
    headers = {k.lower(): v for k, v in req.headers.items()}
    assert headers["authorization"] == "Bearer sk-ant-test" and "sk-or" not in str(headers)


async def test_plain_text_call_has_no_schema(anthropic_server):
    anthropic_server.text = "standalone query"
    out = await _chat(anthropic_server, _error(openai.RateLimitError, 429)).complete(MESSAGES, max_tokens=80)
    assert out == "standalone query" and "format" not in anthropic_server.seen[0].body["output_config"]


async def test_bad_primary_request_is_not_sent_to_claude(anthropic_server):
    with pytest.raises(openai.BadRequestError):
        await _chat(anthropic_server, _error(openai.BadRequestError, 400)).complete(MESSAGES)
    assert anthropic_server.seen == []


async def test_failed_backup_keeps_rate_limit_for_busy_message(anthropic_server):
    anthropic_server.status = 400  # what Anthropic returns when credit runs out
    with pytest.raises(openai.RateLimitError):
        await _chat(anthropic_server, _error(openai.RateLimitError, 429)).complete(MESSAGES, json_mode=True)
    assert len(anthropic_server.seen) == 1


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal"])
async def test_incomplete_claude_reply_is_rejected(anthropic_server, stop_reason):
    anthropic_server.stop_reason = stop_reason
    backup = ClaudeBackup(_settings())
    backup.client.base_url = anthropic_server.url
    with pytest.raises(EmptyReplyError, match=stop_reason):
        await backup.complete(MESSAGES, json_mode=True)


def test_claude_backup_needs_its_own_key_and_fits_widget_timeout():
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        OpenAIChat(_settings(anthropic_api_key="", openai_api_key="sk-oa"))
    c = OpenAIChat(_settings())
    assert c.paid_client is None and c.client.max_retries == 0 and c.claude.client.max_retries == 0
    assert c.s.openai_timeout + ClaudeBackup.TIMEOUT < 45


def test_anthropic_key_is_loaded_from_environment(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", " sk-ant-env ")
    assert Settings.from_env().anthropic_api_key == "sk-ant-env"
