# VIDEO-SCRIPT — Loom Crew walkthrough (target 2:30–3:00)

End-to-end demo of the live system. Screen-record the UI at
https://rajgadhwal99--loomcrew-web.us-east.modal.run while narrating.

## Beats

1. **(0:00–0:20) Hook + what it is.**
   - Show the UI. "Loom Crew: give an autonomous multi-agent crew a goal in
     plain English; get back a verified, structured dataset."
   - One sentence on the core idea: "a fine-tuned model extracts; a
     deterministic verifier checks every field against the page; a critic
     repairs failures."

2. **(0:20–0:50) Autonomous discovery run.**
   - Type goal: "collect chana masala recipes with ingredient lists and
     cooking steps". Leave URLs empty. Schema: auto. Press **Run crew**.
   - Narrate the trace as it fills: planner discovers pages (Tavily), picks
     schemas; fetcher scrapes; extractor (fine-tuned Qwen3-4B+LoRA on an L4)
     generates JSON; verifier checks grounding.

3. **(0:50–1:30) The verify → repair loop (the money shot).**
   - Point at a `verifier rejected` → `repair critique` → `extractor
     extracted (repair 1)` cycle in the trace. Read one critique aloud
     ("set X to null; the page says Y").
   - Show the task card flipping to `schema-valid` with `0 unsupported
     fields`, or the honest labelling if repairs were exhausted.

4. **(1:30–2:00) Results + dataset.**
   - Stats bar: tasks ok, schema-valid count, repairs, mean fabrication,
     rows. Download dataset.jsonl / dataset.csv; open one row.

5. **(2:00–2:30) Resilience + close.**
   - Terminal: run the test suite (`pytest -q` → 31 passed) — "the whole
     state machine is unit-tested with fakes, no GPU needed."
   - Point to guardrails.py / failure matrix: SSRF, budgets, rate limits,
     LLM-outage degradation.
   - Close: "extraction you can audit. Loom Crew."

## Fallback if live repair cycle doesn't trigger on camera

Run the scripted demo against a page with a known fabrication trap first
(e.g. a job page), or show a previously completed run's trace from
`GET /runs/{id}` — the persisted snapshot replays identically.

## Recording checklist

- [ ] UI at 100% zoom, browser chrome hidden, dark theme visible
- [ ] Trace legible (zoom if needed); critiques readable
- [ ] One dataset download shown
- [ ] pytest output shown (31 passed)
- [ ] Total ≤ 3:00; export 1080p