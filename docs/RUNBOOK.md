# RUNBOOK — deploy, test, operate Loom Crew

## 0. Prerequisites

- [modal CLI](https://modal.com/docs/guide) authenticated (workspace `rajgadhwal99`)
- Modal secrets (created once):
  - `huggingface-secret` → `HF_TOKEN` (downloads the public adapter)
  - `firecrawl-secret` → `FIRECRAWL_API_KEY`
  - `loomcrew-llm-secret` → `OPENROUTER_API_KEY`, `TAVILY_API_KEY`
- Python ≥ 3.11 locally (tests only)

## 1. Tests (no GPU, no network, no keys)

```bash
cd loomcrew
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q        # expect: 31 passed
```

The suite drives the full orchestrator state machine with fakes: repair
loop, repair exhaustion, fetch isolation, extractor crash, planner
degradation, discovery + SSRF rejection, dedupe, timeout, budget ledger.

## 2. Deploy

```bash
modal deploy app.py
# → https://rajgadhwal99--loomcrew-web.us-east.modal.run
```

Notes:
- If a warm container from a previous deploy still serves old code after a
  redeploy, force it: `modal app stop loomcrew -y && modal deploy app.py`.
- `/health` reports the running `build` marker — check it after deploys.
- First extraction after cold start loads the model (~30–60 s); subsequent
  runs are warm. `scaledown_window=300`, `max_containers=1`, GPU serialised
  by a lock.

## 3. Operate / verify a run

```bash
# create a run (discovery mode — no URLs)
curl -sX POST https://rajgadhwal99--loomcrew-web.us-east.modal.run/runs \
  -H 'Content-Type: application/json' \
  -d '{"goal":"collect chana masala recipes","schema":"auto"}'

# poll
curl -s https://rajgadhwal99--loomcrew-web.us-east.modal.run/runs/<run_id>

# datasets
curl -sO https://rajgadhwal99--loomcrew-web.us-east.modal.run/runs/<run_id>/dataset
curl -sO https://rajgadhwal99--loomcrew-web.us-east.modal.run/runs/<run_id>/dataset.csv
```

Or open the UI and watch the live trace.

## 4. Limits (all in `loomcrew/guardrails.py`)

| Layer | Limit |
|---|---|
| Request | body ≤ 8 KB; goal ≤ 600 chars; URL ≤ 2048 chars, public hosts only |
| Per IP | 5 req/5 min; 30 req/hour |
| Global | 60 runs/UTC day (Modal Dict) |
| Per run | ≤ 6 URLs; ≤ 24 LLM calls; ≤ 80 k tokens; ≤ 900 s; ≤ 2 repair rounds/task |
| Tools | Firecrawl 90 s timeout ×3 attempts; page ≤ 12 k chars; Tavily ≤ 8 results |
| GPU | 1 generation at a time (lock); container cap via scale-to-zero |

## 5. Troubleshooting

| Symptom | Check |
|---|---|
| `build` marker stale after deploy | `modal app stop loomcrew -y` then redeploy |
| Run stuck in `collecting` | GPU cold start; poll again — trace timestamps show progress |
| `llm.degraded: true` in stats | OpenRouter key/credits; verification still deterministic |
| 429s from the API | per-IP or daily budget; `Retry-After` header says when |
| Dataset 404 | run had zero `ok` tasks, or container restarted mid-write (snapshot still on volume) |