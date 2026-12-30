"""Guardrails: hard limits the orchestrator enforces on every run.

Every limit is a constant here so judges can audit the failure story in one
screen. The orchestrator fails closed: a limit breach stops that stage and
is recorded in the trace, never silently ignored.
"""
from __future__ import annotations

import ipaddress
import re
import socket

# --- request-level limits (FastAPI layer) ---
MAX_BODY_BYTES = 8192
MAX_URL_LEN = 2048
MAX_GOAL_LEN = 600
MAX_URLS_PER_RUN = 6          # crew never chews more than this many pages
PUBLIC_IP_SHORT = (5, 300)    # 5 requests / 5 minutes per IP
PUBLIC_IP_HOUR = (30, 3600)   # 30 requests / hour per IP
PUBLIC_RUNS_PER_DAY = 60      # global daily run budget (Modal Dict backed)

# --- per-run orchestration limits ---
MAX_LLM_CALLS = 24            # planner + critic + repairs across the whole run
MAX_LLM_TOKENS = 80_000       # summed prompt+completion tokens per run
MAX_REPAIR_ROUNDS = 2          # verifier -> repair -> re-verify cycles per task
RUN_TIMEOUT_S = 900           # wall-clock cap for one run
FETCH_TIMEOUT_S = 90
GENERATE_TIMEOUT_S = 240
PAGE_TEXT_CAP = 12_000        # chars of page markdown fed to the extractor
LLM_TIMEOUT_S = 45

_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


class GuardViolation(Exception):
    """Raised when a limit is breached; message is safe to show to users."""


def check_url(url: str) -> str:
    """Validate scheme/length and refuse non-public hosts (SSRF guard)."""
    url = (url or "").strip()
    if not _URL_RE.match(url):
        raise GuardViolation("url must be http(s)")
    if len(url) > MAX_URL_LEN:
        raise GuardViolation(f"url longer than {MAX_URL_LEN} chars")
    host = url.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]
    if not host_is_public(host):
        raise GuardViolation("host is not a public address")
    return url


def host_is_public(host: str) -> bool:
    """Refuse loopback, private, link-local, and reserved addresses (SSRF)."""
    if not host or host.lower() in ("localhost", "localhost.localdomain"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except Exception:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


def check_body_size(content_length: int | None) -> None:
    if content_length is not None and content_length > MAX_BODY_BYTES:
        raise GuardViolation("request body too large")


class RunBudget:
    """Per-run token/call budget ledger; fails closed when exhausted."""

    def __init__(self, max_calls: int = MAX_LLM_CALLS, max_tokens: int = MAX_LLM_TOKENS):
        self.max_calls = max_calls
        self.max_tokens = max_tokens
        self.calls = 0
        self.tokens = 0

    def spend(self, tokens: int = 0) -> None:
        self.calls += 1
        self.tokens += tokens
        if self.calls > self.max_calls:
            raise GuardViolation(f"run budget exhausted: {self.max_calls} LLM calls")
        if self.tokens > self.max_tokens:
            raise GuardViolation(f"run budget exhausted: {self.max_tokens} tokens")

    def remaining(self) -> dict:
        return {
            "calls_left": max(0, self.max_calls - self.calls),
            "tokens_left": max(0, self.max_tokens - self.tokens),
        }