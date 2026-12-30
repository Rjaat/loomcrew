"""The agent roster: Planner, Verifier, Repair-critic, Aggregator.

Each agent is a pure function over injected dependencies (LLM client, search
tool), so the whole crew is testable without GPU or network:

- Planner      goal (+ optional URLs / Tavily discovery) -> per-URL tasks
- Verifier     extracted object + page text -> schema errors + unsupported fields
- Repair       verifier findings -> targeted re-extraction instructions
- Aggregator   task results -> deduped dataset rows + run statistics
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .guardrails import GuardViolation
from .grounding import GroundingCheck
from .schemas import SCHEMAS, validate
from .validator import extract_json, normalise

FAMILIES = list(SCHEMAS)

# --- deterministic schema classification (Planner fallback when LLM is down) ---
_SCHEMA_KEYWORDS = {
    "job": ["job", "career", "hiring", "vacanc", "employment", "recruit", "position", "opening"],
    "recipe": ["recipe", "ingredient", "cook", "bake", "dish", "cuisine", "food"],
    "financial": ["earnings", "8-k", "quarterly", "revenue", "net-income", "results", "xbrl"],
    "product": ["product", "shop", "buy", "price", "store", "cart", "add to"],
}


def classify_schema(url: str, snippet: str = "") -> str:
    """Keyword heuristic over URL + search snippet. Never raises."""
    hay = f"{url} {snippet}".casefold()
    best, best_hits = "product", 0
    for family, words in _SCHEMA_KEYWORDS.items():
        hits = sum(1 for w in words if w in hay)
        if hits > best_hits:
            best, best_hits = family, hits
    return best


@dataclass
class Task:
    url: str
    schema: str
    reason: str = ""
    # filled during collection:
    status: str = "pending"          # pending|fetched|extracted|verified|failed
    source_chars: int = 0
    data: dict | None = None
    raw: str = ""
    valid: bool = False
    schema_errors: list = field(default_factory=list)
    unsupported: list = field(default_factory=list)
    fabrication: float = 0.0
    repairs: int = 0
    error: str = ""


@dataclass
class VerifyResult:
    valid: bool
    schema_errors: list
    unsupported: list
    fabrication: float


def verify(obj, schema_family: str, source_text: str) -> VerifyResult:
    """Deterministic verification: schema validation + per-field grounding."""
    schema = SCHEMAS[schema_family]
    if obj is None:
        return VerifyResult(False, ["no parseable JSON object in model output"], [], 1.0)
    errors = validate(obj, schema)
    gc = GroundingCheck(source_text)
    unsupported = gc.unsupported(obj)
    return VerifyResult(
        valid=not errors,
        schema_errors=errors,
        unsupported=unsupported,
        fabrication=round(gc.fabrication_rate(obj), 4),
    )


# --------------------------------------------------------------------------
# Planner
# --------------------------------------------------------------------------
PLANNER_PROMPT = """\
You are the Planner agent of an autonomous data-collection crew.
Goal: {goal}

Candidate pages (url | title | snippet):
{candidates}

Decide which pages to collect (at most {max_urls}) and which extraction schema
fits each page. Allowed schemas: {families}.

Reply with ONLY a JSON array, no prose:
[{{"url": "...", "schema": "...", "reason": "one short sentence"}}]
Pick a schema only when the page plausibly contains those fields; prefer fewer,
better-matching pages over padding the list.
"""


def plan_tasks(
    goal: str,
    urls: list[str] | None,
    schema_pref: str,
    max_urls: int,
    llm,
    search_fn: Callable[[str, int], list],
    trace: Callable[[str, str, str], None],
) -> list[Task]:
    """Build the task list. `trace(agent, action, detail)` records every step."""
    schema_pref = (schema_pref or "auto").lower()
    if schema_pref not in FAMILIES:
        schema_pref = "auto"

    candidates: list[dict] = []
    if urls:
        for u in urls[:max_urls]:
            candidates.append({"url": u, "title": "", "content": ""})
        trace("planner", "accept", f"{len(candidates)} user-supplied URL(s)")
    else:
        trace("planner", "discover", f"searching the web for: {goal[:120]}")
        results = search_fn(goal, max_urls) or []
        if not results:
            trace("planner", "discover_failed", "no discovery results (search unavailable)")
        candidates = results
        trace("planner", "discover", f"{len(candidates)} candidate page(s) found")

    if not candidates:
        return []

    # LLM planning pass (skipped when the user fixed both URLs and schema)
    if schema_pref != "auto" or not _llm_usable(llm):
        tasks = [
            Task(url=c["url"], schema=schema_pref if schema_pref != "auto" else classify_schema(c["url"], c.get("content", "")),
                 reason="deterministic classification (planner LLM unavailable)" if schema_pref == "auto" else "schema fixed by user")
            for c in candidates
        ]
        if schema_pref == "auto":
            trace("planner", "classify", "keyword heuristic applied (LLM unavailable)")
        return tasks[:max_urls]

    prompt = PLANNER_PROMPT.format(
        goal=goal[:400],
        candidates="\n".join(
            f"- {c['url']} | {c.get('title', '')[:80]} | {c.get('content', '')[:160]}"
            for c in candidates[:max_urls + 2]
        ),
        max_urls=max_urls,
        families=", ".join(FAMILIES),
    )
    trace("planner", "propose", "asking LLM to select pages + schemas")
    try:
        plan = llm.chat_json([{"role": "user", "content": prompt}], max_tokens=900)
    except Exception as e:
        plan = None
        trace("planner", "propose_failed", f"{type(e).__name__}: {e}"[:120])
    if not isinstance(plan, list):
        # graceful degradation: deterministic classification
        trace("planner", "fallback", "LLM plan unparseable; keyword heuristic used")
        return [
            Task(url=c["url"], schema=classify_schema(c["url"], c.get("content", "")),
                 reason="deterministic classification")
            for c in candidates[:max_urls]
        ]

    tasks, seen = [], set()
    for item in plan:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url", "")).strip()
        schema = str(item.get("schema", "")).strip().lower()
        if not url or url in seen or len(tasks) >= max_urls:
            continue
        try:
            from .guardrails import check_url

            check_url(url)
        except GuardViolation as e:
            trace("planner", "reject", f"{url[:80]} -> {e}")
            continue
        if schema not in FAMILIES:
            schema = classify_schema(url)
        seen.add(url)
        tasks.append(Task(url=url, schema=schema, reason=str(item.get("reason", ""))[:160]))
    trace("planner", "plan_ready", f"{len(tasks)} task(s): " + ", ".join(t.schema for t in tasks))
    return tasks


def _llm_usable(llm) -> bool:
    return bool(llm) and getattr(llm, "available", False)


# --------------------------------------------------------------------------
# Repair critic
# --------------------------------------------------------------------------
REPAIR_PROMPT = """\
You are the Verifier-critic agent. An extraction of a web page into the
"{schema}" schema failed verification.

Findings:
{findings}

Page text (excerpt):
{excerpt}

Write 1-3 short imperative instructions telling the extractor exactly how to
fix the output (e.g. "set salary_max to null", "use the exact company name as
printed"). Only reference fields in the findings. Reply with ONLY the
instructions, no preamble.
"""


def repair_instructions(vr: VerifyResult, schema: str, excerpt: str, llm, trace) -> str:
    """Targeted repair instructions; deterministic fallback when LLM is down."""
    lines = []
    for err in vr.schema_errors[:5]:
        lines.append(f"- schema error: {err}")
    for u in vr.unsupported[:6]:
        val = u["value"]
        if isinstance(val, set):
            val = sorted(val)[:3]
        lines.append(f"- unsupported {u['path']} = {val!r}: {u['reason']}")
    deterministic = "Fix these problems; null out anything you cannot support:\n" + "\n".join(lines)

    if not _llm_usable(llm):
        trace("repair", "deterministic", "critic LLM unavailable; listing findings directly")
        return deterministic
    prompt = REPAIR_PROMPT.format(
        schema=schema,
        findings="\n".join(lines) or "- output was empty or unparseable",
        excerpt=excerpt[:2500],
    )
    try:
        text = llm.chat([{"role": "user", "content": prompt}], max_tokens=300)
        text = text.strip()
        if text:
            trace("repair", "critique", text[:160])
            return text
    except Exception as e:
        trace("repair", "critique_failed", f"{type(e).__name__}"[:80])
    trace("repair", "deterministic", "critic call failed; listing findings directly")
    return deterministic


# --------------------------------------------------------------------------
# Aggregator
# --------------------------------------------------------------------------
_DEDUP_KEYS = {
    "job": lambda d: (str(d.get("title", "")).casefold(), str(d.get("company", "")).casefold()),
    "product": lambda d: str(d.get("name", "")).casefold(),
    "recipe": lambda d: str(d.get("name", "")).casefold(),
    "financial": lambda d: str(d.get("period_end", "")),
}


def dedup_key(schema: str, data: dict) -> tuple:
    fn = _DEDUP_KEYS.get(schema)
    return fn(data) if fn and isinstance(data, dict) else ()


def aggregate(tasks: list[Task]) -> dict:
    """Dedupe results and compute run statistics."""
    seen: set = set()
    rows, dupes = [], 0
    for t in tasks:
        if t.status != "ok" or not isinstance(t.data, dict):
            continue
        key = (t.schema, *dedup_key(t.schema, t.data))
        if key in seen:
            dupes += 1
            continue
        seen.add(key)
        rows.append(
            {
                "url": t.url,
                "schema": t.schema,
                "data": t.data,
                "valid": t.valid,
                "fabrication": t.fabrication,
                "repairs": t.repairs,
            }
        )
    ok = [t for t in tasks if t.status == "ok"]
    return {
        "tasks": len(tasks),
        "ok": len(ok),
        "failed": sum(1 for t in tasks if t.status == "failed"),
        "schema_valid": sum(1 for t in ok if t.valid),
        "repaired": sum(1 for t in ok if t.repairs > 0),
        "repair_rounds": sum(t.repairs for t in ok),
        "mean_fabrication": round(sum(t.fabrication for t in ok) / len(ok), 4) if ok else None,
        "duplicates_dropped": dupes,
        "rows": rows,
    }