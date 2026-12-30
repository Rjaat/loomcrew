# Devpost submission — Loom Crew

*(paste-ready text for the Zyrelyx Global AI Hackathon submission form)*

---

## Project title

**Loom Crew — autonomous multi-agent crew that turns a goal into a verified dataset**

## Tagline

Give it a goal in plain English. It discovers pages, extracts with a
fine-tuned model, verifies every field against the source text, repairs
failures, and hands you a labelled dataset — with a full agent trace.

## What it does

Loom Crew is a deployed, autonomous multi-agent system for web-to-data
collection. You provide a goal (e.g. *"collect chana masala recipes with
ingredient lists and cooking steps"*) and optionally some URLs. The crew:

1. **Plans** — an LLM planner decomposes the goal into per-page tasks and
   picks an extraction schema per page. With no URLs, it **discovers pages
   itself** via Tavily web search (every discovered URL re-checked against an
   SSRF guard).
2. **Fetches** — a fetch tool scrapes each page (Firecrawl), with retries,
   truncation, and a hard "too little text" rejection.
3. **Extracts** — a **fine-tuned specialist model** (Qwen3-4B-Instruct +
   public LoRA adapter, running on an L4 GPU via Modal) converts page text
   into one schema-conformant JSON object per page.
4. **Verifies** — a **deterministic verifier** checks every non-null field
   against the actual page text: digit-grounding for numbers (with K-notation
   expansion), symbol/name grounding for currencies, phrase grounding for
   enums, substring/token-overlap for strings, per-item checks for lists —
   plus JSON-schema validation. This is the anti-hallucination core, and it
   never depends on an LLM being available.
5. **Repairs** — failed verification triggers an LLM repair-critic that turns
   findings into targeted instructions ("set salary_max to null; the page
   says €60-80K"), fed back into re-extraction (≤ 2 rounds). Output that
   survives but remains unverifiable is **kept and labelled with its
   fabrication rate**, never silently trusted or dropped.
6. **Aggregates** — dedupes records, computes run statistics (schema-valid
   rate, repairs, mean fabrication), and emits a downloadable dataset
   (JSONL + CSV) with the complete agent trace.

## How we built it

- **Orchestration:** a deterministic run state machine (`queued → planning →
  collecting → aggregating → done/failed/timeout`) with per-run budgets
  (≤ 6 URLs, ≤ 24 LLM calls, ≤ 80k tokens, ≤ 900 s), wall-clock timeouts,
  per-task failure isolation, and an atomic trace snapshot after every event
  (runs survive container restarts via a Modal volume).
- **Agents as pure functions** over injected dependencies — the whole
  state machine runs under pytest with fakes: **31 tests, no GPU/network**.
- **LLM as enhancement, never dependency:** if OpenRouter is down, the
  planner and repair-critic degrade to deterministic fallbacks (keyword
  schema classification; verbatim findings as repair instructions) and the
  **verifier still catches fabrications**. Degradation is recorded in run
  stats, not hidden.
- **Guardrails, fail closed:** SSRF policy on every URL ingress (user input,
  planner output, discovered URLs), body/URL/goal size caps, per-IP + global
  daily rate limits, GPU serialization, scale-to-zero.
- **Models:** Qwen3-4B-Instruct-2507 + `RJaat/qwen3-4b-web-extract-lora`
  (public adapter trained on real web pages; Halo-competition field-F1
  0.625 → 0.778 on unseen domains). Planner/critic: OpenRouter with a
  3-model fallback chain.
- **Stack:** Modal (L4, FastAPI ASGI, volume/dict state), vanilla-JS live
  trace UI, stdlib-only core package.

## Challenges we ran into

- **Verification that survives an LLM outage.** An LLM-judge verifier dies
  with its API. We made the grounding check deterministic (stdlib-only) and
  the LLM critic optional — the failure matrix in the README covers every
  path, and tests prove the degradation modes.
- **Honest labelling vs. clean demos.** Repair-exhausted rows that are
  schema-valid but partially fabricated could be dropped; we instead keep
  them with their fabrication rate visible, because a dataset tool that
  silently deletes data is worse than one that labels it.
- **Cold-start UX.** The L4 + model load takes ~30–60 s after idle; the UI
  sets expectations and the trace shows real progress rather than hanging.

## Accomplishments that we're proud of

- A genuinely autonomous run: goal → web discovery → multi-page collection →
  verified dataset, unattended, with a replayable trace.
- The verify→repair loop demonstrably catching fabrications live (watch the
  `verifier → repair → extractor` cycles in the trace).
- Zero-dependency core: the entire orchestration brain is stdlib Python and
  fully unit-tested.

## What we learned

- Deterministic verification is the only layer you can audit, test, and
  trust when everything else is probabilistic.
- Budgets that fail closed + traces that persist every event turn "flaky
  agent demo" into "operable system".
- Specialized fine-tuned models + a strict verifier beat one big general
  prompt for schema-conformant extraction.

## What's next

- More schema families (events, vendors, docs) via the same adapter pipeline.
- Parallel extraction across multiple GPUs / batched serving.
- A public benchmark README: accuracy + fabrication rate on a fixed eval set.
- Pilot integration for civic-data teams (the Open Loom direction).

## Try it

- **Live demo (no sign-in):** https://rajgadhwal99--loomcrew-web.us-east.modal.run
- **Source (public):** https://github.com/Rjaat/loomcrew
- **Architecture:** docs/ARCHITECTURE.md · **Runbook:** docs/RUNBOOK.md
- **Measured evidence:** docs/EVIDENCE.md (live run `4969a6470803`:
  5/6 tasks ok, 5/5 schema-valid, mean fabrication 0.0, 1 repair cycle)
- **Walkthrough video (2:40):** `loomcrew-walkthrough.mp4` next to this
  repo (`~/Documents/Projects/loomcrew-walkthrough.mp4`) — upload to
  Devpost/YouTube and paste the link here. Beats: live UI → 3× run with
  the verify→repair cycle on screen → dataset results → test suite.

## Setup / run instructions

See `docs/RUNBOOK.md` (tests: `python -m pytest -q` → 31 passed; deploy:
`modal deploy app.py`). Required secrets are listed there; none are stored
in the repository.