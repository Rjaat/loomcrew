# EVIDENCE — measured runs against the live deployment

All numbers below come from real runs of the deployed system
(https://rajgadhwal99--loomcrew-web.us-east.modal.run), recorded on
**2026-12-30 (IST)**. No metrics are invented; each has a run id you can
re-fetch from the live API or the Modal volume.

## Run `4969a6470803` — autonomous discovery, chana masala recipes

Goal: *"collect chana masala recipes with ingredient lists and cooking
steps"* — **no URLs provided**; the crew discovered pages itself.

| Metric | Value |
|---|---|
| Status | `done` in **671.8 s** |
| Pages discovered (Tavily) | 6 recipe pages, all SSRF-checked |
| Schema chosen (LLM planner) | `recipe` × 6 |
| Tasks ok | **5 / 6** |
| Schema-valid | **5 / 5** ok tasks |
| Mean fabrication rate | **0.0** (every non-null field grounded in page text) |
| Repair cycles | 1 — culinaryhill.com: verifier rejected 1 unsupported field → critic: *"set time_minutes to null"* → re-extraction → passed, fabrication 0.0 |
| Honest failure | indianhealthyrecipes.com: failed after 2 repair rounds, reported `failed` with fabrication 1.0 (kept visible, never silently dropped) |
| Duplicates dropped | 1 (two pages yielded the same recipe name) |
| Dataset | 4 rows (JSONL + CSV), verified downloadable |
| LLM usage (planner + critic) | 4 calls, 3,399 tokens, 0 retries, 0 fallbacks, **not degraded** |
| Run budget after | 24/24 calls, 80k/80k tokens unconsumed beyond the 4 used |

Dataset sample (row 1 of 4):

```json
{"url": "https://hebbarskitchen.com/chana-masala-recipe-chickpea-masala",
 "schema": "recipe",
 "data": {"name": "chana masala recipe",
          "ingredients": ["1 cup chickpea / chana", "water, for soaking", "¼ tsp baking soda", "..."],
          "steps": ["..."], "time_minutes": ..., "servings": ...},
 "valid": true, "fabrication": 0.0, "repairs": 0}
```

## Run `ad4b91514152` — forced recipe schema, repair cycle on camera

Goal: same 3 URLs, `schema=recipe` — the run recorded for the walkthrough
video. `done` in **188.5 s**: 3/3 ok, 3/3 schema-valid, mean fabrication
0.0, **1 repair cycle** (culinaryhill: verifier rejected 1 unsupported
field → critic: *"set time_minutes to null"* → re-extraction → passed),
1 LLM call (691 tokens), not degraded. A second run `c384830abcfe`
(`schema=auto`, planner picked per-page schemas) finished in 148.9 s with
3/3 valid and 0 repairs.

Reproduce:

```bash
curl -s https://rajgadhwal99--loomcrew-web.us-east.modal.run/runs/ad4b91514152
```

## Unit tests

`python -m pytest -q` → **31 passed** (orchestrator state machine under
fakes: repair loop, exhaustion, fetch isolation, extractor crash, planner
degradation, discovery + SSRF rejection, dedupe, timeout, budgets; grounding
checks; guardrails). No GPU, no network, no API keys required.

## Reproduce

```bash
curl -s https://rajgadhwal99--loomcrew-web.us-east.modal.run/runs/4969a6470803
curl -sO https://rajgadhwal99--loomcrew-web.us-east.modal.run/runs/4969a6470803/dataset
```