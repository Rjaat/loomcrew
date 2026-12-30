"""Discovery tool: Tavily web search, used by the Planner agent when the
user gives a goal but no URLs. Every result URL passes the SSRF guard in
guardrails before it can enter a run.
"""
from __future__ import annotations

import json
import os
import urllib.request

from .guardrails import GuardViolation, check_url

TAVILY_URL = "https://api.tavily.com/search"
TIMEOUT_S = 30


def search(query: str, max_results: int = 6) -> list[dict]:
    """Return [{url, title, content}] for a query; [] if search is unavailable.

    Search failure is never fatal: the orchestrator falls back to user-provided
    URLs or reports the gap in the trace.
    """
    key = os.environ.get("TAVILY_API_KEY", "")
    if not key:
        return []
    payload = {
        "query": query,
        "max_results": max(1, min(max_results, 8)),
        "search_depth": "basic",
    }
    req = urllib.request.Request(
        TAVILY_URL,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode())
    except Exception:
        return []
    out = []
    for r in data.get("results") or []:
        url = (r.get("url") or "").strip()
        if not url:
            continue
        try:
            check_url(url)  # SSRF guard on discovered URLs too
        except GuardViolation:
            continue
        out.append(
            {
                "url": url,
                "title": (r.get("title") or "")[:200],
                "content": (r.get("content") or "")[:500],
            }
        )
    return out