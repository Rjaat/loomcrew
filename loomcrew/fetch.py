"""Fetch tool: Firecrawl page scrape with SSRF guard, retries, and truncation.

JS-heavy pages get waitFor=3000ms. A page that yields too little text is
reported as a fetch failure (status recorded in the trace) rather than fed
to the extractor as noise.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

from .guardrails import FETCH_TIMEOUT_S, PAGE_TEXT_CAP, GuardViolation, check_url

FIRECRAWL_URL = "https://api.firecrawl.dev/v2/scrape"
MIN_USEFUL_CHARS = 200


class FetchError(Exception):
    pass


def fetch_page(url: str) -> str:
    """Scrape a page to markdown. Raises FetchError on failure (recorded, not fatal)."""
    check_url(url)  # raises GuardViolation (SSRF etc.) before any network call
    key = os.environ.get("FIRECRAWL_API_KEY", "")
    if not key:
        raise FetchError("Firecrawl API key not configured")

    body = json.dumps(
        {"url": url, "formats": ["markdown"], "onlyMainContent": True, "waitFor": 3000}
    ).encode()

    last_err = ""
    for attempt in range(3):
        req = urllib.request.Request(
            FIRECRAWL_URL,
            data=body,
            method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as resp:
                data = json.loads(resp.read().decode())
            text = (data.get("data") or {}).get("markdown") or ""
            if len(text) < MIN_USEFUL_CHARS:
                raise FetchError(
                    f"page had too little text ({len(text)} chars); may be "
                    "JavaScript-heavy, region-locked, or behind a consent wall"
                )
            return text[:PAGE_TEXT_CAP]
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
            if e.code in (401, 402, 403):
                break
        except GuardViolation:
            raise
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"[:120]
        if attempt < 2:
            time.sleep(2**attempt)
    raise FetchError(f"fetch failed after retries: {last_err}")