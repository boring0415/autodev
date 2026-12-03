import httpx
import pytest

from autodev.providers import ProviderError
from autodev.providers.openai_compatible import OpenAICompatibleProvider


def provider(handler):
    return OpenAICompatibleProvider("https://example.test/v1", "secret", "mock",
                                    client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_openai_compatible_chat_completions():
    def handler(request):
        assert request.headers["authorization"] == "Bearer secret"
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    assert provider(handler).generate([{"role": "user", "content": "hi"}]) == "ok"


@pytest.mark.parametrize("reply", [None, {}, {"choices": []}, {"choices": [{"message": {"content": []}}]}])
def test_provider_validates_response_shape(reply):
    with pytest.raises(ProviderError):
        provider(lambda request: httpx.Response(200, json=reply)).generate([])


def test_http_failure_excludes_response_body_and_key():
    with pytest.raises(ProviderError, match="HTTP 401") as error:
        provider(lambda request: httpx.Response(401, text="echoed secret")).generate([])
    assert "secret" not in str(error.value)


def test_credential_in_url_is_rejected_without_echoing_it():
    with pytest.raises(ProviderError) as error:
        OpenAICompatibleProvider("https://key:secret@example.test/v1", "", "")
    assert "secret" not in str(error.value)
