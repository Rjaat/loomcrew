# Loom Crew — Architecture

## 1. Problem

Converting live web pages into structured data usually fails in one of two
ways: a single-prompt pipeline that silently hallucinates fields the page
never contained, or a scraper farm with no semantic verification. Both hide
their failures. Loom Crew makes verification the centre of the system:

> **A fine-tuned specialist extracts. A deterministic layer verifies.
> A critic-guided loop repairs. Whatever survives is labelled honestly.**

## 2. System overview

```text
                        ┌────────────────────────────────────────────┐
   POST /runs           │                Orchestrator                │
   {goal, urls?,        │  run state machine + tracing + budgets     │
    schema?}  ─────────▶│  plan ──▶ collect ──▶ aggregate            │
                        └──┬───────────┬───────────────┬─────────────┘
                           │           │               │
                     ┌─────▼────┐ ┌────▼─────┐   ┌─────▼──────┐
                     │ Planner  │ │ per task │   │ Aggregator │
                     │ (LLM +   │ │ ┌────────┤   │ dedupe +   │
                     │ fallback)│ │ │Fetcher │   │ statistics │
                     └─────┬────┘ │ │(Fire-  │   │ JSONL/CSV  │
                           │      │ │ crawl) │   └─────┬──────┘
                     Tavily│      │ ├────────┤         │
                     discovery    │ │Extrac- │   ┌─────▼──────┐
                                  │ │ tor    │   │   volume   │
                     OpenRouter    │ │(Qwen3- │   │ /mnt/loom  │
                     (plan+critic) │ │ 4B+    │   │ runs/*.json │
                                  │ │ LoRA,  │   │ datasets/*  │
                                  │ │ L4 GPU)│   └────────────┘
                                  │ ├────────┤
                                  │ │Verifier│  deterministic:
                                  │ │(schema │  schema + per-field
                                  │ │+ground)│  grounding
                                  │ ├────────┤
                                  │ │Repair  │  LLM critic →
                                  │ │(≤2 rds)│  targeted re-extract
                                  │ └────────┘
                                  └────────┘
```

Deployment: one Modal app, one L4 GPU container, FastAPI ASGI + vanilla-JS
UI, scale-to-zero. State: in-memory run registry + atomic JSON snapshots on a
Modal volume after every trace event; a Modal Dict backs the global daily
counter.

## 3. Run lifecycle

```text
queued → planning → collecting → aggregating → done
                                     └───────▶ failed | timeout
```

1. **POST /runs** validates the body (goal ≤ 600 chars, ≤ 6 URLs, every URL
   passes the SSRF guard), applies rate limits, persists an initial snapshot,
   and returns `202 {run_id}`. The run executes as a background asyncio task;
   the client polls `GET /runs/{id}`.
2. **Planning.** With user URLs: schema per URL (user-fixed, LLM-chosen, or
   keyword-classified). Without URLs: **Tavily discovery** → candidate pages
   (each re-checked against the SSRF guard) → LLM planner selects pages and
   schemas, returning a strict JSON array. Any parse failure falls back to
   deterministic keyword classification — the run never dies because the LLM
   misbehaved.
3. **Collection (per task, sequential — one GPU):**
   - `fetch`: Firecrawl scrape (waitFor 3 s for JS pages), ≤ 12 k chars,
     3 attempts with backoff. Failure ⇒ task `failed`, run continues.
   - `extract`: Qwen3-4B + LoRA generates one JSON object for the schema.
   - `verify`: schema validation **and** per-field grounding against the
     page text. Pass ⇒ task `ok`. Fail ⇒ `repair` round (≤ 2): the critic
     turns findings into imperative instructions ("set salary_max to null;
     the page says €60-80K"), appended to the next extraction prompt.
   - Exhausted repairs ⇒ honest labelling: schema-invalid ⇒ `failed`;
     schema-valid but fabricated ⇒ kept with its fabrication rate reported.
4. **Aggregation.** Dedupe on family-specific keys (job: title+company;
   product/recipe: name; financial: period_end), compute statistics
   (ok/failed, schema-valid count, repairs, mean fabrication, duplicates),
   write `datasets/{run_id}.jsonl` + `.csv`, commit the volume.

## 4. Agent contracts (all pure functions over injected deps)

| Agent | Input | Output | Failure mode |
|---|---|---|---|
| Planner | goal, urls, schema pref | `Task[]` (url, schema, reason) | LLM down ⇒ keyword classification, traced |
| Fetcher | url | page markdown | network/JS-wall ⇒ `FetchError`, task failed, run continues |
| Extractor | text, schema, feedback? | (raw, obj\|None) | crash ⇒ recorded per-task |
| Verifier | obj, schema family, source text | `VerifyResult(valid, schema_errors, unsupported[], fabrication)` | never fails — stdlib-only |
| Repair-critic | VerifyResult + excerpt | instruction string | LLM down ⇒ deterministic findings list |
| Aggregator | Task[] | stats + rows | — |

Every agent emits trace events `{t, agent, action, detail}` — the UI renders
them live and judges can replay any run from the persisted snapshot.

## 5. The verifier (the core idea)

`grounding.py` preprocesses the page once (normalised text + digit string
with K-notation expansion), then checks each non-null leaf:

- numbers → digit match (`60-80K` supports 60000/80000; `95000` on a page
  that says 80K is **flagged**)
- currency → symbol/name presence (`USD` on a `€` page is flagged)
- enums → canonical phrase presence
- strings → normalised substring or ≥ 80 % token overlap
- string lists → per-item; unsupported items named

Output is per-field `{path, value, reason}` — targeted feedback, not a single
score. The same heuristic powers the run's fabrication rate.

Why deterministic and not an LLM judge? **Availability and auditability.**
The verifier works when every API is down, costs nothing, runs in the unit
tests, and its decisions are reproducible. The LLM critic is an *enhancement*
that phrases repair instructions better; it is never load-bearing.

## 6. State, persistence, recovery

- Every trace event writes an atomic snapshot (`tmp` + `os.replace`) to
  `/mnt/loom/runs/{id}.json` on the Modal volume.
- `GET /runs/{id}` serves from memory; if the container restarted, the run
  reloads from the volume (status/trace/stats survive).
- Datasets are written once at aggregation; `volume.commit()` makes them
  durable across containers.
- The global daily counter lives in a Modal Dict so it survives restarts.

## 7. Failure matrix (summary — full list in README)

SSRF · oversized input · fetch failure · extractor crash · invalid output ·
fabricated output · LLM outage · budget exhaustion · wall-clock timeout ·
per-IP abuse · global budget · container restart · volume commit failure
(every `volume.commit()` is best-effort and traced; a commit failure never
breaks a run).

## 8. Design decisions & trade-offs

1. **Specialist + deterministic verifier instead of one big prompt.** The
   fine-tuned 4B model beats general models on schema-following for this
   family of tasks (Halo field-F1 evidence), and the deterministic verifier
   is auditable. Trade-off: family coverage is limited to the trained schema
   families; the planner says so loudly rather than guessing.
2. **Sequential collection on one GPU.** A demo-scale constraint, but it
   makes the GPU lock trivial and the trace linear/readable. The task loop
   is the only sequential part; scaling out means N extractors, not a
   rewrite.
3. **LLM as enhancement, never dependency.** Planner and critic have
   deterministic fallbacks; the verifier has none by design.
4. **Fails closed on budgets, honest on output.** Budget breaches stop the
   run (traced); unverifiable output is labelled with its fabrication rate
   instead of being dropped or trusted.
5. **Stdlib-only core package.** `loomcrew/` has zero runtime dependencies;
   the deployment image adds FastAPI only. The orchestrator's full state
   machine runs under pytest with fakes (31 tests, no GPU/network).

## 9. What a judge should look at

1. `loomcrew/grounding.py` + `tests/test_grounding.py` — the verification core.
2. `loomcrew/orchestrator.py` — the state machine; note every failure path
   returns a recorded outcome, never an exception.
3. `tests/test_orchestrator.py` — repair loop, degradation, SSRF rejection,
   timeout, dedupe: all proven without a GPU.
4. `loomcrew/guardrails.py` — every limit in one file.
5. A live run in the UI: watch `verifier → repair → extractor` cycles and
   the final fabrication stats.