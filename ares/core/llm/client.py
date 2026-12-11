from __future__ import annotations

import asyncio
import re

import httpx

from ares.core.utils.logging import get_logger

log = get_logger(__name__)


MAX_RETRY_AFTER_S = 20.0


def _retry_after_s(response: httpx.Response, default: float) -> float:
    """Seconds to wait from a Retry-After header, capped so a turn never stalls."""
    try:
        value = float(response.headers.get("retry-after", ""))
    except ValueError:
        return default
    return min(max(value, 0.0), MAX_RETRY_AFTER_S)


def _usage_summary(usage: dict | None) -> dict | None:
    """The token counts worth tracing from an OpenAI-style `usage` block."""
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details") or {}
    summary = {
        "prompt": usage.get("prompt_tokens"),
        "cached": details.get("cached_tokens"),
        "cache_write": details.get("cache_write_tokens"),
        "completion": usage.get("completion_tokens"),
        "cost": usage.get("cost"),
    }
    return {k: v for k, v in summary.items() if v is not None}


class LLMError(Exception):
    """Raised when LLM communication fails after retries."""

    pass


class LLMCreditError(LLMError):
    """The provider refused the call for lack of credit (HTTP 402)."""


# OpenRouter's 402 names what the balance still covers: "You requested up to
# 32000 tokens, but can only afford 31718." ARES was down for four days in
# Nov 2026 with that much left; one retry inside the affordable amount keeps
# it answering while the operator tops up.
_AFFORD_RE = re.compile(r"can only afford (\d+)")
_AFFORD_MARGIN = 64
MIN_AFFORDABLE_TOKENS = 1024


def affordable_max_tokens(text: str) -> int | None:
    """The reduced max_tokens a 402 body allows, or None if too small to use."""
    m = _AFFORD_RE.search(text or "")
    if not m:
        return None
    tokens = int(m.group(1)) - _AFFORD_MARGIN
    return tokens if tokens >= MIN_AFFORDABLE_TOKENS else None


class LLMClient:
    """OpenAI-compatible LLM client with retry logic."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 60.0,
        max_retries: int = 2,
        max_tokens: int | None = None,
    ) -> None:
        """Initialize LLM client.

        Args:
            base_url: Base URL for the LLM API (e.g., https://api.openai.com/v1)
            api_key: API key for authentication
            model: Model name (e.g., gpt-4)
            timeout_s: Request timeout in seconds (default 60)
            max_retries: Maximum number of retries on failure (default 2)
            max_tokens: Cap on generated tokens per call (OpenAI `max_tokens`).
                None omits it (provider default).
        """
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.max_tokens = max_tokens
        # Token counts of the most recent successful call (for the trace).
        self.last_usage: dict | None = None
        self._client = httpx.AsyncClient(timeout=timeout_s)

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
    ) -> dict:
        """Send a chat message and get a response.

        Args:
            messages: List of message dicts with 'role' and 'content' keys
            tools: Optional list of tool definitions in OpenAI format
            temperature: Sampling temperature (0.0-1.0, default 0.7)

        Returns:
            Raw OpenAI response message dict with 'content' and/or 'tool_calls'

        Raises:
            LLMError: If the request fails after retries or on non-retryable errors
        """
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        # Build request body
        body: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if self.max_tokens is not None:
            body["max_tokens"] = self.max_tokens
        if tools is not None:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        # Anthropic models cache only on request; other providers (DeepSeek,
        # OpenAI) cache prefixes automatically. The breakpoint lands on the last
        # cacheable block, so each tool round re-reads the turn so far.
        if self.model.lstrip("~").startswith("anthropic/"):
            body["cache_control"] = {"type": "ephemeral"}

        # Retry loop: attempt up to max_retries + 1 times
        last_error: str | None = None
        self.last_usage = None
        shrunk = False
        for attempt in range(self.max_retries + 1):
            try:
                log.debug(f"LLM chat attempt {attempt + 1}/{self.max_retries + 1}")
                response = await self._client.post(url, json=body, headers=headers)

                # Out of credit: retry once inside what the balance covers.
                if response.status_code == 402 and not shrunk:
                    affordable = affordable_max_tokens(response.text)
                    if affordable is not None:
                        shrunk = True
                        log.warning(f"LLM credit low: retrying with max_tokens={affordable}")
                        body["max_tokens"] = affordable
                        response = await self._client.post(url, json=body, headers=headers)
                if response.status_code == 402:
                    raise LLMCreditError(f"Out of LLM credit: HTTP 402: {response.text}")

                # Rate limited: back off (honouring a short Retry-After) and retry.
                if response.status_code == 429:
                    last_error = f"HTTP 429: {response.text}"
                    if attempt < self.max_retries:
                        delay = _retry_after_s(response, default=2.0 * (attempt + 1))
                        log.debug(f"Rate limited, waiting {delay:.1f}s before retry")
                        await asyncio.sleep(delay)
                        continue
                    raise LLMError(
                        f"Rate limited after {self.max_retries + 1} attempts: {last_error}"
                    )

                # Retry on 5xx errors
                if 500 <= response.status_code <= 599:
                    last_error = (
                        f"HTTP {response.status_code}: {response.text}"
                    )
                    if attempt < self.max_retries:
                        log.debug(
                            f"Retryable server error {response.status_code}, "
                            f"waiting 2s before retry"
                        )
                        await asyncio.sleep(2)
                        continue
                    # Exhausted retries on 5xx
                    raise LLMError(
                        f"Server error after {self.max_retries + 1} attempts: "
                        f"{last_error}"
                    )

                # Non-retryable client errors (4xx)
                if 400 <= response.status_code < 500:
                    raise LLMError(
                        f"Client error (no retry): HTTP {response.status_code}: "
                        f"{response.text}"
                    )

                # Success case (2xx)
                if 200 <= response.status_code < 300:
                    data = response.json()
                    # OpenRouter (and some gateways) can return HTTP 200 with an
                    # {"error": ...} body and no choices — handle it instead of
                    # crashing with KeyError.
                    if not data.get("choices"):
                        raise LLMError(
                            f"LLM returned no choices: {data.get('error', data)}"
                        )
                    message = data["choices"][0]["message"]
                    self.last_usage = _usage_summary(data.get("usage"))
                    log.debug(f"LLM response: {message} usage={self.last_usage}")
                    return message

                # Unexpected status code
                last_error = f"HTTP {response.status_code}: {response.text}"
                if attempt < self.max_retries:
                    log.debug(f"Unexpected status {response.status_code}, retrying")
                    await asyncio.sleep(2)
                    continue
                raise LLMError(f"Unexpected response after retries: {last_error}")

            except httpx.HTTPError as e:
                # Network/timeout errors are retryable
                last_error = str(e)
                if attempt < self.max_retries:
                    log.debug(f"Network error: {e}, waiting 2s before retry")
                    await asyncio.sleep(2)
                    continue
                # Exhausted retries on network error
                raise LLMError(
                    f"Network error after {self.max_retries + 1} attempts: {e}"
                ) from e

        # Should not reach here, but ensure we raise if all retries exhausted
        raise LLMError(f"LLM request failed after {self.max_retries + 1} attempts")

    async def aclose(self) -> None:
        """Close the HTTP client and release resources."""
        await self._client.aclose()
