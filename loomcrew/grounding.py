"""Deterministic grounding check — the Verifier agent's anti-fabrication core.

For every non-null leaf value in an extracted object, decide whether the
source page text actually supports it. Unlike a score-only fabrication rate,
this returns *which* fields are unsupported and *why*, so the Repair agent
gets targeted feedback ("salary_max has no support in the page") instead of
a single number.

Heuristics (same family as the Halo competition scorer, extended per-field):
- numbers: digit-sequence match after K-notation expansion ($60K -> 60000)
- currency codes: symbol or name present in the text
- enums (salary_period, availability, employment_type): canonical phrase present
- strings: normalised substring, or >= 80% token overlap
"""
from __future__ import annotations

import re

from .validator import norm_str

_CURRENCY_SYM = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹"}

_ENUM_PHRASES = {
    "salary_period": {
        "hourly": ["per hour", "hourly", "an hour", "/hr"],
        "annual": ["per year", "annual", "per annum", "a year", "/year"],
        "monthly": ["per month", "monthly", "a month", "/month"],
    },
    "availability": {
        "in_stock": ["in stock"],
        "out_of_stock": ["out of stock", "unavailable", "sold out"],
        "preorder": ["preorder", "pre order", "backorder"],
    },
    "employment_type": {
        "full_time": ["full time", "full-time", "fulltime"],
        "part_time": ["part time", "part-time", "parttime"],
        "contract": ["contract"],
        "internship": ["internship", "intern"],
    },
}


def _digits(s: str) -> str:
    return re.sub(r"[,\s.]", "", s)


def _expand_k(s: str) -> str:
    """Expand K-notation so '$60-120K' supports 60000 and 120000."""

    def _range(m):
        return f"{int(float(m.group(1)) * 1000)}-{int(float(m.group(2)) * 1000)}"

    s = re.sub(r"(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)\s*[kK]\b", _range, s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*[kK]\b", lambda m: str(int(float(m.group(1)) * 1000)), s)
    return s


def leaves(obj, path: str = "$"):
    """Yield (path, value) for scalars; string lists yield (path, set(items))."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from leaves(v, f"{path}.{k}")
    elif isinstance(obj, list):
        if all(isinstance(x, str) for x in obj):
            yield path, {norm_str(x) for x in obj}
        else:
            for i, v in enumerate(obj):
                yield from leaves(v, f"{path}[{i}]")
    else:
        yield path, obj


class GroundingCheck:
    """Preprocesses source text once, then checks each leaf value against it."""

    def __init__(self, source_text: str):
        self.source_norm = norm_str(source_text)
        self.source_digits = _digits(_expand_k(source_text))

    def check_value(self, value, path: str) -> tuple[bool, str]:
        """Return (supported, reason). None values are trivially supported."""
        if value is None:
            return True, "null"
        leaf = path.rsplit(".", 1)[-1].split("[", 1)[0]

        if isinstance(value, bool):
            return (norm_str(str(value)) in self.source_norm, "boolean")
        if isinstance(value, (int, float)):
            v = float(value)
            forms = {str(int(v)) if v == int(v) else str(v), str(v)}
            if any(_digits(f) in self.source_digits for f in forms):
                return True, "digits"
            return False, "number not present in page text"

        if isinstance(value, str):
            if leaf in ("currency", "salary_currency") and value in _CURRENCY_SYM:
                sym = _CURRENCY_SYM[value]
                if sym in self.source_norm or norm_str(value) in self.source_norm:
                    return True, "currency symbol"
                return False, f"currency {value} not indicated on page"
            if leaf in _ENUM_PHRASES and value in _ENUM_PHRASES[leaf]:
                phrases = _ENUM_PHRASES[leaf][value]
                if any(p in self.source_norm for p in phrases):
                    return True, "enum phrase"
                return False, f"{leaf}={value} not stated on page"
            nv = norm_str(value)
            if not nv:
                return True, "empty"
            if nv in self.source_norm:
                return True, "substring"
            toks = nv.split()
            if toks:
                hit = sum(1 for t in toks if t in self.source_norm)
                if hit / len(toks) >= 0.8:
                    return True, "token overlap"
            return False, "string not found in page text"

        if isinstance(value, set):  # string list leaf
            supported = {v for v in value if self._item_supported(v)}
            missing = value - supported
            if not missing:
                return True, "list items"
            return False, f"unsupported items: {sorted(missing)[:3]}"

        return True, "other"

    def _item_supported(self, norm_item: str) -> bool:
        if norm_item in self.source_norm:
            return True
        toks = norm_item.split()
        if toks:
            hit = sum(1 for t in toks if t in self.source_norm)
            if hit / len(toks) >= 0.8:
                return True
        return False

    def unsupported(self, obj) -> list[dict]:
        """All non-null leaves without source support: [{path, value, reason}]."""
        out = []
        for path, value in leaves(obj):
            ok, reason = self.check_value(value, path)
            if not ok:
                out.append({"path": path, "value": value, "reason": reason})
        return out

    def fabrication_rate(self, obj) -> float:
        total = bad = 0
        for path, value in leaves(obj):
            vals = value if isinstance(value, set) else [value]
            for v in vals:
                if v is None:
                    continue
                total += 1
                if not self.check_value(v, path)[0]:
                    bad += 1
        return bad / total if total else 0.0