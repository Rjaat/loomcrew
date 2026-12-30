"""LLM client for the Planner and Verifier-critic agents (OpenRouter).

Resilience built in:
- retry with exponential backoff on 429/5xx/timeouts
- model fallback chain: if the primary model keeps failing, try the next
- hard per-run budget via guardrails.RunBudget (fails closed)
- `degraded` flag: once all models are unreachable the orchestrator switches
  to deterministic-only verification instead of dying mid-run

Stdlib-only (urllib) so it runs inside the deployment image with no installs.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

from .guardrails import LLM_TIMEOUT_S, RunBudget

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

DEFAULT_MODELS = [
    "openai/gpt-4o-mini",
    "openai/gpt-4.1-nano",
    "meta-llama/llama-3.3-70b-instruct",
]


class LLMError(Exception):
    pass


class LLMClient:
    def __init__(
        self,
        api_key: str | None = None,
        models: list[str] | None = None,
        budget: RunBudget | None = None,
    ):
        self.api_key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY", "")
        self.models = models or [
            m for m in (os.environ.get("LOOMCREW_LLM_MODEL"), *DEFAULT_MODELS) if m
        ]
        self.budget = budget or RunBudget()
        self.degraded = False
        self.degraded_reason = ""
        self.stats = {"calls": 0, "retries": 0, "fallbacks": 0, "tokens": 0}

    @property
    def available(self) -> bool:
        return bool(self.api_key) and not self.degraded

    def chat(self, messages: list[dict], max_tokens: int = 1200, temperature: float = 0.2) -> str:
        """Chat completion with retry + model fallback. Raises LLMError if all fail."""
        if not self.api_key:
            self._mark_degraded("no API key configured")
            raise LLMError("LLM unavailable: no API key")
        last_err = ""
        for mi, model in enumerate(self.models):
            for attempt in range(3):
                self.budget.spend()
                try:
                    content, usage = self._post(model, messages, max_tokens, temperature)
                    self.stats["calls"] += 1
                    self.stats["tokens"] += usage
                    return content
                except urllib.error.HTTPError as e:
                    last_err = f"HTTP {e.code}"
                    self.stats["retries"] += 1
                    if e.code in (401, 402, 403):
                        break  # auth/billing: model fallback only
                    if attempt == 2:
                        break
                    time.sleep(2**attempt)
                except Exception as e:  # timeout, JSON decode, connection reset
                    last_err = f"{type(e).__name__}"
                    self.stats["retries"] += 1
                    if attempt == 2:
                        break
                    time.sleep(2**attempt)
            if mi < len(self.models) - 1:
                self.stats["fallbacks"] += 1
        self._mark_degraded(last_err or "unknown")
        raise LLMError(f"all LLM models failed: {last_err}")

    def chat_json(self, messages: list[dict], max_tokens: int = 1200) -> dict | None:
        """Chat completion expected to contain a JSON object; None if unparseable."""
        text = self.chat(messages, max_tokens=max_tokens)
        return _first_json(text)

    def _post(self, model: str, messages: list[dict], max_tokens: int, temperature: float):
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        req = urllib.request.Request(
            OPENROUTER_URL,
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/Rjaat/loomcrew",
                "X-Title": "Loom Crew",
            },
        )
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode())
        choice = (data.get("choices") or [{}])[0]
        content = choice.get("message", {}).get("content") or ""
        if isinstance(content, list):  # some servers return parts
            content = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
        usage = data.get("usage") or {}
        tokens = int(usage.get("total_tokens") or 0) or _rough_tokens(messages, content)
        return content, tokens

    def _mark_degraded(self, reason: str) -> None:
        if not self.degraded:
            self.degraded = True
            self.degraded_reason = reason[:200]


def _rough_tokens(messages: list[dict], content: str) -> int:
    n = sum(len(m.get("content", "")) for m in messages) + len(content)
    return max(1, n // 4)


def _first_json(text: str) -> dict | None:
    from .validator import extract_json

    obj = extract_json(text)
    return obj if isinstance(obj, dict) else None