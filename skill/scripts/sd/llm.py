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
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_CHEAP_MODEL = "opencode/flint-40b-free"
DEFAULT_STRONG_MODEL = "opencode/deepseek-v4.1-flash-free"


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
        # Canonical ids are ``provider/model``; this client speaks raw DeepSeek
        # ids, so drop a ``deepseek/`` prefix if the caller passed the catalog form.
        if "#" in model:
            model, _, variant = model.partition("#")
            variant = variant.strip() or None
            if reasoning_effort is None and variant in {"low", "high", "max"}:
                reasoning_effort = variant
        if model.startswith("deepseek/"):
            model = model.split("/", 1)[1]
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


class OpenCodeClient:
    """Route chat requests through the local ``opencode run`` CLI.

    This lets the pipeline use any model OpenCode can reach — including the
    free ``opencode/*`` models — with no API key. It costs OpenCode's per-call
    overhead (~5-6k input tokens), which is irrelevant for free models.
    """

    def __init__(self, model: str, timeout: int = 900) -> None:
        self.model = model
        self.timeout = timeout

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
        del max_tokens, temperature, json_mode, disable_thinking, reasoning_effort
        prompt = f"{system}\n\n{user}".strip()
        command = [
            "opencode", "run",
            "--model", self.model,
            "--format", "json",
            "--auto",
            "--archived",
            prompt,
        ]
        start = time.time()
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as error:
            raise LLMError(f"opencode run timed out after {self.timeout}s") from error
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "")[:800]
            raise LLMError(f"opencode run failed ({proc.returncode}): {detail}")
        return _parse_opencode_stream(proc.stdout, self.model, start)


def _parse_opencode_stream(stdout: str, model: str, start: float) -> LLMResult:
    """Parse ``opencode run --format json`` (newline-delimited events).

    The assistant text lives in ``{"type":"text", ..., "part":{"text":...}}``
    events; the final ``step_finish`` event carries token usage.
    """
    text_parts: list[str] = []
    usage: dict[str, Any] = {}
    finish_reason: str | None = None
    raw: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        raw.append(event)
        event_type = event.get("type")
        if event_type == "text":
            part = event.get("part") or {}
            if part.get("type") == "text" and part.get("text"):
                text_parts.append(part["text"])
        elif event_type == "step_finish":
            part = event.get("part") or {}
            finish_reason = part.get("reason") or finish_reason
            tokens = part.get("tokens") or {}
            cache = tokens.get("cache") or {}
            usage = {
                "prompt_tokens": int(tokens.get("input") or 0),
                "completion_tokens": int(tokens.get("output") or 0),
                "reasoning_tokens": int(tokens.get("reasoning") or 0),
                "cache_read": int(cache.get("read") or 0),
                "cache_write": int(cache.get("write") or 0),
            }
    return LLMResult(
        text="".join(text_parts).strip(),
        model=model,
        usage=usage,
        finish_reason=finish_reason,
        elapsed_ms=int((time.time() - start) * 1000),
        raw={"events": raw},
    )


def make_client(model: str) -> Any:
    """Return the right client for a model id.

    Canonical ids are ``provider/model``:

    - ``opencode/*`` routes through the local OpenCode CLI (no key).
    - ``deepseek/*`` uses the direct HTTP client (cheaper: no agent overhead)
      when ``DEEPSEEK_API_KEY`` is set, and otherwise falls back to the OpenCode
      CLI (which may have a stored credential).
    - any other ``provider/*`` also routes through the OpenCode CLI, which owns
      the credentials for the providers it discovered in the environment.
    - a bare id keeps the legacy behavior and is treated as a DeepSeek model.
    """
    provider, separator, _ = model.partition("/")
    if separator and provider == "opencode":
        return OpenCodeClient(model)
    if separator and provider == "deepseek":
        if os.environ.get("DEEPSEEK_API_KEY"):
            return DeepSeekClient()
        return OpenCodeClient(model)
    if separator:
        return OpenCodeClient(model)
    return DeepSeekClient()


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
