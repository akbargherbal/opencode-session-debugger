"""Minimal DeepSeek client used by the cheap summarizer and optional analyzer.

The summarizer deliberately does *not* go through an opencode agent: a fresh
agent call carries ~6k tokens of system prompt and tool definitions, which
would dominate a 700-token per-turn summary. A direct chat-completions call
keeps the fan-out genuinely cheap. Set ``DEEPSEEK_API_KEY`` to enable it.
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_CHEAP_MODEL = "deepseek-flash"
DEFAULT_STRONG_MODEL = "deepseek-v4-pro"


class LLMError(RuntimeError):
    pass


@dataclass
class LLMResult:
    text: str
    model: str
    usage: dict[str, Any]
    finish_reason: str | None
    elapsed_ms: int
    raw: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "model": self.model,
            "usage": self.usage,
            "finish_reason": self.finish_reason,
            "elapsed_ms": self.elapsed_ms,
        }


class DeepSeekClient:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: int = 180,
        retries: int = 3,
    ) -> None:
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        if not self.api_key:
            raise LLMError(
                "DEEPSEEK_API_KEY is not set. Export it, or run extract/merge only "
                "and let the opencode agent do the high-end analysis."
            )
        self.base_url = (base_url or os.environ.get("DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.retries = retries

    def chat(
        self,
        model: str,
        system: str,
        user: str,
        *,
        max_tokens: int = 900,
        temperature: float = 0.0,
        json_mode: bool = True,
        disable_thinking: bool = False,
        reasoning_effort: str | None = None,
    ) -> LLMResult:
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if disable_thinking:
            # On DeepSeek V4 flash this removes hidden reasoning tokens. Without
            # it a 50-token JSON answer can spend its entire budget thinking and
            # return an empty string.
            body["thinking"] = {"type": "disabled"}
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort

        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        url = f"{self.base_url}/chat/completions"
        last_error: Exception | None = None
        start = time.time()

        for attempt in range(self.retries + 1):
            request = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    data = json.load(response)
                choice = (data.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                text = message.get("content") or ""
                usage = data.get("usage") or {}
                return LLMResult(
                    text=text,
                    model=data.get("model") or model,
                    usage=usage,
                    finish_reason=choice.get("finish_reason"),
                    elapsed_ms=int((time.time() - start) * 1000),
                    raw=data,
                )
            except urllib.error.HTTPError as error:
                last_error = error
                detail = ""
                try:
                    detail = error.read().decode("utf-8", "replace")[:800]
                except Exception:
                    pass
                if error.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep((2**attempt) + random.random())
                    continue
                raise LLMError(f"HTTP {error.code} from {url}: {detail}") from error
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
                last_error = error
                if attempt < self.retries:
                    time.sleep((2**attempt) + random.random())
                    continue
                raise LLMError(f"request to {url} failed: {error}") from error

        raise LLMError(f"request to {url} failed after retries: {last_error}")


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object, tolerating a fenced code block."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object, got {type(value).__name__}")
    return value
