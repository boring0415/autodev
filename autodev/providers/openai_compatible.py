"""OpenAI-compatible chat completions with bounded, observable transport retries."""

import json
import os
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from . import ProviderError, unique_json_object

_TRANSIENT = {408, 429, 500, 502, 503, 504}
_MAX_RETRIES = 2
_MAX_DELAY = 10
_MAX_RESPONSE = 4 * 1024 * 1024
_ADVICE = {
    400: "Check the model and its chat completions support.",
    401: "Check LLM_API_KEY for this service.",
    403: "Check your API key's access to this model.",
    404: "Check LLM_BASE_URL and the model ID.",
    413: "Reduce the task or use a model with more context.",
    429: "Check the rate limit and quota before resuming.",
}


def model_client() -> httpx.Client:
    """Validate local transport settings without exposing proxy credentials or certificate paths."""
    if (cert := os.getenv("SSL_CERT_FILE")) and not os.path.isfile(cert):
        # Older httpx versions silently ignore a missing trust bundle.
        raise ProviderError("SSL_CERT_FILE must point to a readable CA certificate bundle.")
    try:
        return httpx.Client()
    except ImportError:
        raise ProviderError("Check proxy settings. For SOCKS support install with "
                            "python -m pip install 'httpx[socks]'.") from None
    except OSError:
        raise ProviderError("Cannot load TLS certificates. Check SSL_CERT_FILE and SSL_CERT_DIR.") from None
    except (ValueError, httpx.InvalidURL, httpx.HTTPError):
        raise ProviderError("Cannot initialize the model HTTP client. Check proxy URLs and ports "
                            "(HTTP_PROXY, HTTPS_PROXY, ALL_PROXY).") from None


def chat_endpoint(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    try:
        url = urlsplit(base)
        if (url.scheme in {"http", "https"} and url.hostname and url.port != 0
                and url.username is None and not any(c in base for c in "?#\\")
                and not any(c.isspace() or not c.isprintable() for c in base)):
            endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
            httpx.URL(endpoint)  # Validate the host with the same parser that will send the key.
            return endpoint
    except (ValueError, httpx.InvalidURL):
        pass
    raise ProviderError("LLM_BASE_URL must be an HTTP(S) endpoint without credentials, query or fragment.")


@dataclass
class Usage:
    requests: int = 0
    retries: int = 0
    reported_calls: int = 0
    total_tokens: int = 0

    def record(self, usage: object) -> None:
        if not isinstance(usage, dict):
            return
        total = usage.get("total_tokens")
        if total is None:
            prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if type(prompt) is int and type(completion) is int and min(prompt, completion) >= 0:
                total = prompt + completion
        if type(total) is int and total >= 0:
            self.total_tokens += total
            self.reported_calls += 1


def _retry_delay(header: str, attempt: int) -> float:
    """Respect Retry-After (delta seconds or HTTP date) without a long interactive stall."""
    if header:
        try:
            if header.isascii() and header.isdecimal():
                return float(header)
            return max(0, parsedate_to_datetime(header).timestamp() - time.time())
        except (ValueError, OverflowError, OSError, TypeError):
            pass
    return 0.5 * 2**attempt


def _completion(response: httpx.Response, usage: Usage) -> str:
    data = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        if len(data) + len(chunk) > _MAX_RESPONSE:
            raise ProviderError("Model response exceeded 4 MiB. Request a smaller edit.")
        data.extend(chunk)
    try:
        body = json.loads(data, object_pairs_hook=unique_json_object)
        choice = body["choices"][0]
        message = choice["message"]
        if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
            raise TypeError
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        raise ProviderError("Invalid chat completion. Check the service's /chat/completions support.") from None
    usage.record(body.get("usage"))
    for part in (body, choice, message):
        if (part.get("error") or part.get("incomplete_details")
                or part.get("status") not in (None, "completed", "complete", "succeeded", "success", "ok", 200)):
            raise ProviderError("Model service reported an unsuccessful completion. Check the service and model ID.")
    return _message_text(message, choice.get("finish_reason"))


def _message_text(message: dict, reason: object) -> str:
    """Accept plain text or text parts only. A partial reply is never an edit."""
    if reason in ("length", "max_tokens", "max_output_tokens", "incomplete"):
        raise ProviderError("Model response was truncated. Use a larger output limit or a smaller task.")
    if reason == "content_filter" or message.get("refusal"):
        raise ProviderError("The model declined the request. Review the task and service policy.")
    if reason in ("tool_calls", "function_call") or message.get("tool_calls") or message.get("function_call"):
        raise ProviderError("Model returned native tool calls. Use a chat model that returns JSON as text.")
    if reason not in (None, "stop", "end_turn", "eos", "eos_token", "stop_token", "stop_sequence", "completed"):
        raise ProviderError("Model returned an unsuccessful or unknown finish_reason. Check the service and model ID.")
    content = message.get("content")
    if isinstance(content, list) and all(
        isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        for part in content
    ):
        content = "".join(part["text"] for part in content)
    if not isinstance(content, str) or not content.strip():
        raise ProviderError("Model service returned empty or non-text message content.")
    return content


class OpenAICompatibleProvider:
    def __init__(self, base_url: str, api_key: str, model: str, client: httpx.Client | None = None,
                 *, timeout: int = 60, on_retry: Callable[[str], None] | None = None):
        self.endpoint = chat_endpoint(base_url)
        self.api_key = api_key.strip()
        self.model = model.strip()
        if not self.api_key or not self.api_key.isascii() or not self.api_key.isprintable():
            raise ProviderError("Set LLM_API_KEY to a non-empty API key without control characters.")
        if not self.model or not self.model.isprintable():
            raise ProviderError("Set LLM_MODEL to a valid model ID.")
        if type(timeout) is not int or not 1 <= timeout <= 600:
            raise ProviderError("Model timeout must be an integer from 1 to 600 seconds.")
        self.timeout = httpx.Timeout(timeout, connect=min(10, timeout))
        self.client = client
        self.usage = Usage()
        self.on_retry = on_retry

    def generate(self, messages: list[dict[str, str]]) -> str:
        session = nullcontext(self.client) if self.client is not None else model_client()
        with session as client:
            attempt = 0
            while True:
                self.usage.requests += 1
                if attempt:
                    self.usage.retries += 1
                retry_after = ""
                try:
                    with client.stream(
                        "POST", self.endpoint, follow_redirects=False, timeout=self.timeout,
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json={"model": self.model, "messages": messages},
                    ) as response:
                        if response.is_success:
                            return _completion(response, self.usage)
                        status = response.status_code
                        reason = f"Model service returned HTTP {status}."
                        advice = _ADVICE.get(status, "Check the endpoint and service availability.")
                        if status not in _TRANSIENT:
                            raise ProviderError(f"{reason} {advice}")
                        retry_after = response.headers.get("Retry-After", "").strip()
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    reason = "Could not connect to the model service."
                    advice = "Check LLM_BASE_URL and connectivity."
                except httpx.TimeoutException:
                    # The server may have already generated and billed this completion.
                    raise ProviderError("Model request timed out. Check the service or increase the model timeout.") from None
                except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
                    raise ProviderError("Model request failed. Check LLM_BASE_URL and connectivity.") from None

                delay = _retry_delay(retry_after, attempt)
                if attempt == _MAX_RETRIES or delay > _MAX_DELAY:
                    raise ProviderError(f"{reason} {advice}")
                attempt += 1
                if self.on_retry:
                    self.on_retry(f"{reason} Retrying in {delay:g}s ({attempt}/{_MAX_RETRIES}).")
                time.sleep(delay)
