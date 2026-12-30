# 🧵 Loom Crew

**Autonomous multi-agent crew that turns a plain-English goal into a verified,
structured dataset collected from live web pages.**

> **Live demo:** https://rajgadhwal99--loomcrew-web.us-east.modal.run
> (no sign-in; GPU cold start ~30 s after idle)

Give the crew a goal — *"collect chana masala recipes with ingredient lists
and cooking steps"* — and optionally a few URLs. It plans, **discovers pages
on its own** (Tavily), fetches them (Firecrawl), extracts structured JSON
with a **fine-tuned specialist model** (Qwen3-4B + LoRA on an L4 GPU),
**verifies every field against the page text** (deterministic grounding +
schema validation), **repairs failures with critic feedback** (up to 2 rounds),
and delivers a deduped dataset (JSONL + CSV) with a full agent trace.

Every step is traced. Every failure mode is handled explicitly. Nothing is
accepted unless it is grounded in the source page.

---

## Why this exists

Web-to-data pipelines are usually either (a) a single prompt wrapper that
silently hallucinates, or (b) a brittle scraper farm with no verification.
Loom Crew is built around the opposite bet: **an extraction is only as good
as its verification.** A small fine-tuned model does the extraction; a
deterministic verifier checks every non-null field against the actual page
text; a repair loop feeds findings back until the output is clean or the
budget is exhausted — and whatever survives is labelled honestly with its
fabrication rate.

## The crew (agents)

| Agent | Job | Intelligence |
|---|---|---|
| **Orchestrator** | run state machine: plan → collect → aggregate; timeouts, budgets, failure isolation | code (deterministic) |
| **Planner** | goal → per-URL tasks with schema selection; discovers pages via Tavily when no URLs given | LLM (OpenRouter) + deterministic keyword fallback |
| **Fetcher** | Firecrawl scrape; SSRF guard; retries; truncation | tool |
| **Extractor** | page text + schema → JSON | **fine-tuned Qwen3-4B + LoRA on L4 GPU** |
| **Verifier** | schema validation + **per-field grounding** (is each value actually on the page?) | deterministic (stdlib-only heuristic) |
| **Repair-critic** | turns verifier findings into targeted re-extraction instructions | LLM + deterministic fallback |
| **Aggregator** | dedupe, statistics, dataset (JSONL/CSV), honest fabrication reporting | code (deterministic) |

The division is deliberate: **the specialist model extracts, the deterministic
layer verifies.** Verification never depends on an LLM being available — if
OpenRouter is down, the planner and repair-critic degrade to deterministic
mode and the verifier still catches fabrications.

## Verification: what "grounded" means

For every non-null leaf value in an extracted object, the Verifier decides
whether the source page supports it:

- **numbers** — digit-sequence match after K-notation expansion (`$60-80K` supports `60000` and `80000`)
- **currency codes** — symbol (`€`) or name present on the page
- **enums** (`salary_period`, `availability`, `employment_type`) — canonical phrase present
- **strings** — normalised substring or ≥ 80 % token overlap
- **string lists** — per-item check; unsupported items are named

Unsupported fields are reported per-field with a reason, fed to the repair
critic, and reflected in the run's **fabrication rate**. A row that survives
max repairs still schema-valid but with unsupported fields is kept and
labelled — never silently dropped or silently trusted.

## Guardrails & failure story (fail closed, always traced)

| Failure | Handling |
|---|---|
| SSRF (private/link-local/metadata hosts) | refused at every URL ingress: user input, planner output, discovered URLs |
| Oversized body/URL/goal | 429/413/400 at the edge; constants in `guardrails.py` |
| Fetch failure (JS-heavy, consent wall, network) | task marked `failed`, run continues with remaining tasks |
| Extractor crash (e.g. CUDA OOM) | recorded per-task; run completes; other tasks unaffected |
| Unparseable / invalid / fabricated output | verify → repair loop (≤ 2 rounds) → honest labelling |
| LLM API down / out of credits | planner + repair-critic degrade to deterministic mode; **verification unaffected**; run stats record `llm.degraded` |
| Runaway run | per-run budget: ≤ 6 URLs, ≤ 24 LLM calls, ≤ 80 k tokens, ≤ 900 s wall clock — fails closed |
| Abuse | per-IP 5/5 min + 30/h; global 60 runs/UTC day (Modal Dict); 1 GPU job at a time; scale-to-zero |
| Container restart mid-run | full run state persisted atomically after every trace event; runs reload from the volume |

## Stack

- **Deployment:** Modal (L4 GPU, FastAPI ASGI, scale-to-zero, volume + dict state)
- **Extraction model:** `Qwen/Qwen3-4B-Instruct-2507` + [`RJaat/qwen3-4b-web-extract-lora`](https://huggingface.co/RJaat/qwen3-4b-web-extract-lora) (public adapter; trained on real web pages across product/job/recipe families — Halo competition field-F1 0.625 → 0.778 on unseen domains)
- **Planner/critic LLM:** OpenRouter (`gpt-4o-mini` → `gpt-4.1-nano` → `llama-3.3-70b` fallback chain)
- **Tools:** Firecrawl (page text), Tavily (discovery)
- **Core package:** stdlib-only by design — validator, grounding, orchestrator run under plain pytest with fakes; **31 tests, no GPU/network needed**

## Evidence (measured on the live deployment, 2026-12-30)

Autonomous run `4969a6470803` — goal *"collect chana masala recipes"*,
**no URLs given**: the crew discovered 6 pages via Tavily, planned the
`recipe` schema per page, and finished `done` in 671.8 s:
**5/6 tasks ok · 5/5 schema-valid · mean fabrication 0.0 · 1 live
verify→repair cycle · 1 duplicate dropped · 4 LLM calls (3,399 tokens) ·
not degraded**. The one failure (a JS-heavy page) is reported honestly as
`failed` after 2 repair rounds — never silently dropped. Full numbers,
dataset sample, and reproduce commands: [docs/EVIDENCE.md](docs/EVIDENCE.md).

Unit tests: `python -m pytest -q` → **31 passed** (full state machine under
fakes; no GPU/network/keys).

## Repository map

```text
loomcrew/
├── app.py                  ← Modal deployment: FastAPI app, rate limits, run queue, datasets
├── ui.html                 ← single-page live-trace UI (vanilla JS)
├── loomcrew/
│   ├── orchestrator.py     ← run state machine (plan → collect → aggregate), tracing, budgets
│   ├── agents.py           ← Planner / Verifier / Repair-critic / Aggregator logic
│   ├── extractor.py        ← GPU specialist model wrapper (+ test double)
│   ├── grounding.py        ← per-field fabrication detection (the anti-hallucination core)
│   ├── validator.py        ← JSON extraction + schema/enum normalisation
│   ├── schemas.py          ← schema families + stdlib JSON-Schema-subset validator
│   ├── llm.py              ← OpenRouter client: retry, model fallback, degradation flag
│   ├── fetch.py            ← Firecrawl tool with SSRF guard + retries
│   ├── search.py           ← Tavily discovery tool (SSRF-guarded)
│   └── guardrails.py       ← every hard limit in one auditable file
├── tests/                  ← 31 tests: orchestrator under fakes, grounding, guardrails
├── docs/
│   ├── ARCHITECTURE.md     ← design doc: data flow, agent contracts, failure matrix
│   ├── RUNBOOK.md          ← deploy, test, operate
│   └── VIDEO-SCRIPT.md     ← walkthrough script
└── SUBMISSION.md           ← Devpost submission text
```

## Run it yourself

```bash
# tests (no GPU, no network, no keys)
python -m pytest -q          # 31 passed

# deploy (needs Modal + the secrets listed in docs/RUNBOOK.md)
modal deploy app.py
```

Or just use the live demo: open the URL, type a goal, press **Run crew**, and
watch the trace. Datasets download as JSONL/CSV when the run finishes.

## Honest limits

- The crew is demo-scale: 6 URLs/run, 60 runs/day. It is a reference
  implementation of the orchestration + verification pattern, not a scraping
  service.
- Grounding is heuristic (substring/digit/phrase). It catches fabrications
  reliably but can flag legitimate paraphrases; flagged rows are labelled,
  not deleted.
- The fine-tuned adapter covers product/job/recipe/financial families; the
  planner will pick the closest family and the verifier will complain loudly
  if the page does not actually contain the fields.

## Credits

Built by Rajesh ([@Rjaat](https://github.com/Rjaat)) for the **Zyrelyx Global
AI Hackathon**. The extraction adapter and its training pipeline come from the
White Circle Halo competition work (five post-training entries, Dec 2026);
the multi-agent orchestration, verification, and repair layer in this repo
are new.