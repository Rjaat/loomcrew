"""Extractor agent: the fine-tuned specialist model on GPU.

Qwen3-4B-Instruct-2507 + the public `RJaat/qwen3-4b-web-extract-lora`
adapter (trained on 1k+ real web pages across product/job/recipe families;
Halo field-F1 0.625 -> 0.778 on unseen domains). The model is loaded lazily
on first use and kept warm for the container's lifetime.

`extract()` returns (raw_text, parsed_object_or_None). Repair rounds append
the verifier's feedback to the prompt instead of starting from scratch.

The class is deliberately dependency-injected: tests pass a fake, the Modal
app passes the real torch/transformers stack.
"""
from __future__ import annotations

import json

from .validator import extract_json, normalise

MODEL = "Qwen/Qwen3-4B-Instruct-2507"
ADAPTER = "RJaat/qwen3-4b-web-extract-lora"

SYSTEM = (
    "You are a precise data-extraction engine. Read the page text and extract the "
    "requested fields into ONE JSON object matching the schema exactly. Use null for "
    "fields not stated in the text; never invent values. Output ONLY the JSON object."
)

REPAIR_SYSTEM_SUFFIX = (
    " A previous attempt failed verification. Fix ONLY the problems listed in the "
    "feedback. Fields you cannot support from the page text must be null."
)


class GpuExtractor:
    """Real extractor: loads the model on first call (Modal L4)."""

    def __init__(self):
        self._model = None
        self._tok = None

    def _load(self):
        if self._model is None:
            import torch
            from peft import PeftModel
            from transformers import AutoModelForCausalLM, AutoTokenizer

            tok = AutoTokenizer.from_pretrained(MODEL)
            if tok.pad_token is None:
                tok.pad_token = tok.eos_token
            model = AutoModelForCausalLM.from_pretrained(
                MODEL, torch_dtype=torch.bfloat16, device_map="cuda"
            )
            model = PeftModel.from_pretrained(model, ADAPTER).eval()
            self._model, self._tok = model, tok
        return self._model, self._tok

    def extract(self, text: str, schema: dict, feedback: str | None = None):
        import torch

        model, tok = self._load()
        system = SYSTEM + (REPAIR_SYSTEM_SUFFIX if feedback else "")
        user = (
            f"Schema:\n{json.dumps(schema)}\n\n"
            f"Page text:\n{text}\n\n"
            + (f"Verification feedback:\n{feedback}\n\n" if feedback else "")
            + "JSON:"
        )
        prompt = tok.apply_chat_template(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            tokenize=False,
            add_generation_prompt=True,
        )
        enc = tok(prompt, return_tensors="pt", truncation=True, max_length=4096).to(model.device)
        with torch.no_grad():
            out = model.generate(
                **enc,
                max_new_tokens=768,
                do_sample=False,
                pad_token_id=tok.pad_token_id or tok.eos_token_id,
            )
        raw = tok.decode(out[0][enc["input_ids"].shape[1] :], skip_special_tokens=True)
        obj = extract_json(raw)
        if obj is not None:
            obj = normalise(_family(schema), obj)
        return raw, obj


def _family(schema: dict) -> str:
    from .schemas import SCHEMAS

    for name, s in SCHEMAS.items():
        if s == schema:
            return name
    return ""


class FakeExtractor:
    """Test double: scripted outputs per (schema family, call index).

    `script` maps family -> list of raw strings; the list is consumed in
    order, last entry repeats. Lets tests drive invalid-then-valid repair
    paths deterministically.
    """

    def __init__(self, script: dict[str, list]):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[dict] = []

    def extract(self, text: str, schema: dict, feedback: str | None = None):
        from .schemas import SCHEMAS

        family = next((n for n, s in SCHEMAS.items() if s == schema), "?")
        self.calls.append({"family": family, "feedback": feedback, "chars": len(text)})
        entries = self.script.get(family, ['{"ok": true}'])
        n = sum(1 for c in self.calls if c["family"] == family)
        raw = entries[min(n - 1, len(entries) - 1)]
        obj = extract_json(raw)
        if obj is not None:
            obj = normalise(family, obj)
        return raw, obj