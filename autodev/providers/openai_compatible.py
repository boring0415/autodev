from urllib.parse import urlsplit

import httpx

from . import ProviderError


class OpenAICompatibleProvider:
    def __init__(self, base_url: str, api_key: str, model: str, client: httpx.Client | None = None):
        try:
            url = urlsplit(base_url)
            valid = (url.scheme in {"http", "https"} and url.hostname and
                     not (url.username or url.password or url.query or url.fragment))
        except ValueError:
            valid = False
        if not valid:
            raise ProviderError("LLM_BASE_URL must be an HTTP(S) endpoint without credentials or query parameters")
        self.endpoint = base_url.rstrip("/") + "/chat/completions"
        self.api_key = api_key
        self.model = model
        self.client = client

    def generate(self, messages: list[dict[str, str]]) -> str:
        post = self.client.post if self.client else httpx.post
        try:
            response = post(
                self.endpoint,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "messages": messages},
                timeout=60,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(f"Model service returned HTTP {exc.response.status_code}. Check the endpoint, credentials and model.") from None
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
            raise ProviderError("Could not reach the model service. Check LLM_BASE_URL and connectivity.") from None
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError("Model service returned an invalid chat completion.") from None
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("Model service returned empty or non-text message content.")
        return content
