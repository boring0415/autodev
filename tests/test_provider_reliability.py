"""The provider must never turn transport problems into model instructions."""

import json

import httpx
import pytest

from autodev.providers import ProviderError
from autodev.providers.openai_compatible import OpenAICompatibleProvider


def completion(content="ok", **fields):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}], **fields})


@pytest.mark.parametrize(("base", "expected"), [
    (" https://api.example/v1/ ", "https://api.example/v1/chat/completions"),
    ("http://[::1]:1234/openai/v1", "http://[::1]:1234/openai/v1/chat/completions"),
    ("https://api.example", "https://api.example/chat/completions"),
    ("https://api.example/proxy/chat/completions/", "https://api.example/proxy/chat/completions"),
])
def test_endpoints_preserve_the_providers_prefix(base, expected):
    assert OpenAICompatibleProvider(base, "key", "model").endpoint == expected


@pytest.mark.parametrize("base", [
    "ftp://api.example/v1", "https://user:private@api.example/", "https://api.example/?key=private",
    "https://api.example:99999/", "http://example:abc/", "http://example/#private",
    "https://@example.test/v1", "https://example.test?", "https://bad host/v1", "http://bad\nhost/v1",
])
def test_bad_endpoint_fails_before_any_request(base):
    with pytest.raises(ProviderError, match="LLM_BASE_URL") as error:
        OpenAICompatibleProvider(base, "private", "model")
    assert "private" not in str(error.value)


@pytest.mark.parametrize(("key", "model"), [
    ("", "model"), (" \t", "model"), ("private\nmore", "model"), ("key", "  "), ("key", "bad\nname"),
])
def test_invalid_settings_are_not_echoed(key, model):
    with pytest.raises(ProviderError) as error:
        OpenAICompatibleProvider("https://api.example", key, model)
    assert "private" not in str(error.value)


def test_bounded_retries_honor_retry_after_and_preserve_messages(monkeypatch):
    requests, delays, progress = [], [], []
    monkeypatch.setattr("time.sleep", delays.append)

    def handle(request):
        requests.append(json.loads(request.content))
        assert request.extensions["timeout"]["read"] == 33
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, text="private")
        if len(requests) == 2:
            raise httpx.ConnectTimeout("private")
        return completion(usage={"prompt_tokens": 30, "completion_tokens": 4, "total_tokens": 34})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleProvider("https://example.test", "private", "model", client,
                                            timeout=33, on_retry=progress.append)
        assert provider.generate([{"role": "user", "content": "fix"}]) == "ok"
    assert len(requests) == 3 and requests[0] == requests[1] == requests[2]
    assert delays[0] == 2 and len(delays) == 2 and 0 < delays[1] <= 10
    assert len(progress) == 2 and "private" not in str(progress)
    assert provider.usage.requests == 3 and provider.usage.retries == 2
    assert provider.usage.total_tokens == 34


@pytest.mark.parametrize(("status", "advice"), [
    (400, "model"), (401, "LLM_API_KEY"), (403, "access"), (404, "LLM_BASE_URL"), (413, "context"),
])
def test_permanent_failures_are_actionable_and_not_retried(status, advice):
    def handle(request):
        return httpx.Response(status, text="private response body")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleProvider("https://api.example/v1", "private", "model", client)
        with pytest.raises(ProviderError, match=f"HTTP {status}") as error:
            provider.generate([])
        assert advice in str(error.value) and "private" not in str(error.value)
        assert provider.usage.requests == 1


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_persistent_transport_failures_have_a_limit(monkeypatch, status):
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(ProviderError, match=f"HTTP {status}"):
            provider.generate([])
        assert provider.usage.requests == 3 and len(delays) == 2


def test_long_rate_limit_does_not_busy_retry(monkeypatch):
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    with httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"Retry-After": "3600"})
    )) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(ProviderError, match="429"):
            provider.generate([])
        assert not delays and provider.usage.requests == 1


def test_cancelled_backoff_does_not_count_an_unsent_retry(monkeypatch):
    def interrupt(delay):
        raise KeyboardInterrupt

    monkeypatch.setattr("time.sleep", interrupt)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(429))) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(KeyboardInterrupt):
            provider.generate([])
        assert provider.usage.requests == 1 and provider.usage.retries == 0


def test_client_cannot_follow_redirects_or_send_a_key_to_a_redirect_target():
    def handle(request):
        assert request.url.host == "api.example"
        return httpx.Response(307, headers={"Location": "https://elsewhere.example/v1"})

    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(ProviderError, match="307"):
            provider.generate([])


def test_text_parts_and_optional_usage_are_counted_without_guessing():
    replies = iter([
        completion([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                   usage={"prompt_tokens": 7, "completion_tokens": 3}),
        completion(usage={"total_tokens": 4}),
        completion(usage={"total_tokens": True}),
        completion(usage={"total_tokens": -1}),
        completion(),
    ])
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        assert provider.generate([]) == "ab"
        for _ in range(4):
            assert provider.generate([]) == "ok"
        assert provider.usage.requests == 5
        assert provider.usage.total_tokens == 14 and provider.usage.reported_calls == 2


def test_truncated_completion_does_not_turn_into_an_edit():
    def handle(request):
        return httpx.Response(200, json={"choices": [
            {"message": {"content": "private partial content"}, "finish_reason": "length"}
        ]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(ProviderError, match="truncated") as error:
            provider.generate([])
        assert "private" not in str(error.value)


@pytest.mark.parametrize(("reason", "extra", "hint"), [
    ("content_filter", {}, "declined"),
    ("stop", {"refusal": "private reason"}, "declined"),
    ("tool_calls", {}, "JSON as text"),
    ("stop", {"tool_calls": [{"name": "private"}]}, "JSON as text"),
    ("function_call", {}, "JSON as text"),
    ("error", {}, "unsuccessful"),
    ("cancelled", {}, "unsuccessful"),
    ("timeout", {}, "unsuccessful"),
    ({"type": "error"}, {}, "unsuccessful"),
    ("unrecognized", {}, "unsuccessful"),
    ("max_tokens", {}, "truncated"),
    ("max_output_tokens", {}, "truncated"),
    ("stop", {"error": "private reason"}, "unsuccessful"),
])
def test_do_not_apply_ambiguous_or_declined_model_content(reason, extra, hint):
    def handle(request):
        message = {"content": '{"action":"tool","tool":"edit_file"}', **extra}
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": reason}],
                                         "usage": {"total_tokens": 41}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleProvider("https://api.example", "private", "model", client)
        with pytest.raises(ProviderError, match=hint) as error:
            provider.generate([])
        assert "private" not in str(error.value) and "edit_file" not in str(error.value)
        assert provider.usage.requests == 1 and provider.usage.total_tokens == 41


@pytest.mark.parametrize("reason", [None, "stop", "end_turn", "eos_token", "stop_sequence"])
def test_compatible_text_completion_reasons(reason):
    reply = {"status": "completed", "choices": [{"message": {"content": "ok"}, "finish_reason": reason}]}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply))) as client:
        assert OpenAICompatibleProvider("https://api.example", "key", "model", client).generate([]) == "ok"


@pytest.mark.parametrize("payload", [
    b'{"status":"incomplete","choices":[{"message":{"content":"apply"},"finish_reason":"stop"}]}',
    b'{"status":"failed","choices":[{"message":{"content":"apply"}}]}',
    b'{"choices":[{"status":"in_progress","message":{"content":"apply"}}]}',
    b'{"incomplete_details":{"reason":"length"},"choices":[{"message":{"content":"apply"}}]}',
    b'{"error":"private","choices":[{"message":{"content":"apply"}}]}',
    b'{"choices":[{"error":"private","message":{"content":"apply"}}]}',
    b'{"choices":[{"message":{"content":"private","content":"apply"}}]}',
    br'{"choices":[{"message":{"content":"\ud800"}}]}',
    b'{"choices":[{"message":{"content":"apply"}}],"usage":{"total_tokens":1e999}}',
    b'{"choices":[{"message":{"role":"user","content":"apply"}}]}',
])
def test_an_invalid_reply_cannot_be_hidden_by_an_http_success(payload):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=payload))) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(ProviderError) as error:
            provider.generate([])
        assert "private" not in str(error.value) and "apply" not in str(error.value)
        assert provider.usage.requests == 1


@pytest.mark.parametrize(("failure", "hint"), [
    (ImportError("private socks settings"), "SOCKS"), (httpx.InvalidURL("private proxy"), "HTTPS_PROXY"),
    (OSError("private cert"), "SSL_CERT_FILE"),
])
def test_invalid_transport_environment_is_private_and_actionable(monkeypatch, failure, hint):
    def fail():
        raise failure

    monkeypatch.setattr(httpx, "Client", fail)
    provider = OpenAICompatibleProvider("https://api.example", "private", "model")
    with pytest.raises(ProviderError, match=hint) as error:
        provider.generate([])
    assert "private" not in str(error.value)
    assert provider.usage.requests == 0


def test_read_timeout_does_not_replay_a_potentially_billed_request():
    def handle(request):
        raise httpx.ReadTimeout("private")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(ProviderError, match="timed out") as error:
            provider.generate([])
        assert "private" not in str(error.value) and provider.usage.requests == 1


def test_oversized_service_reply_is_bounded():
    with httpx.Client(transport=httpx.MockTransport(lambda _: completion("x" * (4 * 1024**2)))) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        with pytest.raises(ProviderError, match="4 MiB"):
            provider.generate([])


@pytest.mark.parametrize("timeout", [0, True, 601])
def test_invalid_timeout_is_rejected(timeout):
    with pytest.raises(ProviderError, match="timeout"):
        OpenAICompatibleProvider("https://api.example", "key", "model", timeout=timeout)


def test_retry_after_date_and_malformed_header(monkeypatch):
    delays = []
    replies = iter([
        httpx.Response(503, headers={"Retry-After": "Thu, 01 Jan 1970 00:01:05 GMT"}),
        httpx.Response(429, headers={"Retry-After": "not a date"}),
        completion(),
    ])
    monkeypatch.setattr("time.time", lambda: 60.0)
    monkeypatch.setattr("time.sleep", delays.append)
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        provider = OpenAICompatibleProvider("https://api.example", "key", "model", client)
        assert provider.generate([]) == "ok"
        assert delays == [5, 1]
