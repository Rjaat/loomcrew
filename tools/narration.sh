#!/usr/bin/env bash
# Generate narration beats for the Loom Crew walkthrough (edge-tts, en-US-GuyNeural).
set -euo pipefail
cd "$(dirname "$0")/.."
TTS=.venv/bin/edge-tts
VOICE=en-US-GuyNeural
OUT=/tmp/opencode/video/audio
mkdir -p "$OUT"

gen() { # gen <name> <text>
  $TTS --voice "$VOICE" --text "$2" --write-media "$OUT/$1.mp3" --write-subtitles "$OUT/$1.vtt" 2>/dev/null
  echo "beat $1: $(du -h "$OUT/$1.mp3" | cut -f1)"
}

gen beat1 "This is Loom Crew. An autonomous, multi-agent crew for web data collection. Give it a goal in plain English, and it plans, fetches, extracts, verifies, and repairs — and hands you a dataset you can actually trust. Watch the live agent trace as it works."

gen beat2 "I gave it three recipe pages and one goal. The planner agent assigns a schema to each page. The fetch tool scrapes them. Extraction runs on a fine-tuned Qwen 4-billion parameter model, on an L4 GPU. But no output is ever trusted blindly."

gen beat3 "Here is the heart of the system. Every field passes a deterministic verifier that checks whether the value actually appears in the page text. On one page, a field failed grounding. The verifier rejected it. The repair critic ordered the fix. Re-extraction passed — with zero fabrication. Failures get caught and fixed, not papered over."

gen beat4 "The run completes. Every task schema-valid. Mean fabrication rate: zero. The dataset downloads as JSON or CSV. Every decision is traced, and every failure is labelled honestly — never silently dropped."

gen beat5 "And the whole orchestration state machine is unit tested with fakes. Thirty-one tests. No GPU needed. Guardrails cover SSRF, budgets, rate limits, and even LLM outages — because verification is deterministic, it works when the APIs are down. Extraction you can audit. This is Loom Crew."

echo "all beats generated"