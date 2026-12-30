"""JSON extraction + normalisation helpers (stdlib-only).

`extract_json` pulls the first balanced {...} object out of raw model text;
`normalise` maps surface forms ("$60K", "per annum") onto schema enums.
Both are shared by the Extractor and Verifier agents.
"""
from __future__ import annotations

import json
import re

from .schemas import SCHEMAS, validate  # re-exported for convenience

__all__ = ["extract_json", "validate", "normalise", "norm_str", "SCHEMAS"]


def extract_json(text):
    """First balanced {...} object in text, parsed; None if absent/invalid."""
    if not isinstance(text, str):
        return text if isinstance(text, dict) else None
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start : i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
        start = text.find("{", start + 1)
    return None


def norm_str(s: str) -> str:
    s = s.casefold().replace("-", " ").replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


_SALARY_PERIOD = {
    "hourly": "hourly", "per hour": "hourly", "an hour": "hourly", "/hr": "hourly",
    "annual": "annual", "yearly": "annual", "per year": "annual",
    "per annum": "annual", "a year": "annual", "/year": "annual",
    "monthly": "monthly", "per month": "monthly", "month": "monthly",
}

_CURRENCY_SYM = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹"}
_CURRENCY_NAME = {
    "us dollar": "USD", "us dollars": "USD", "dollar": "USD", "dollars": "USD", "usd": "USD",
    "euro": "EUR", "euros": "EUR", "eur": "EUR",
    "pound": "GBP", "pounds": "GBP", "gbp": "GBP",
    "rupee": "INR", "rupees": "INR", "inr": "INR",
}


def normalise(schema: str, obj):
    """Map surface forms onto schema enums in-place; returns obj (or None)."""
    if not isinstance(obj, dict):
        return obj
    props = SCHEMAS.get(schema, {}).get("properties", {})

    period = obj.get("salary_period")
    if isinstance(period, str):
        key = norm_str(period)
        obj["salary_period"] = _SALARY_PERIOD.get(key, None) if key not in (
            "hourly", "annual", "monthly",
        ) else key
        if obj["salary_period"] is None and key not in _SALARY_PERIOD:
            obj["salary_period"] = None

    for field in ("salary_currency", "currency"):
        value = obj.get(field)
        if isinstance(value, str):
            key = norm_str(value)
            if value in _CURRENCY_SYM:
                obj[field] = value
            elif key in _CURRENCY_NAME:
                obj[field] = _CURRENCY_NAME[key]
            elif field in props and "enum" in props[field]:
                obj[field] = None  # unknown currency -> honest null

    avail = obj.get("availability")
    if isinstance(avail, str):
        key = norm_str(avail)
        mapping = {
            "in stock": "in_stock", "instock": "in_stock", "available": "in_stock",
            "out of stock": "out_of_stock", "sold out": "out_of_stock",
            "unavailable": "out_of_stock",
            "preorder": "preorder", "pre order": "preorder", "backorder": "preorder",
        }
        obj["availability"] = mapping.get(key, avail if avail in (
            "in_stock", "out_of_stock", "preorder",
        ) else None)

    etype = obj.get("employment_type")
    if isinstance(etype, str):
        key = norm_str(etype)
        mapping = {
            "full time": "full_time", "fulltime": "full_time", "full-time": "full_time",
            "part time": "part_time", "part-time": "part_time",
            "contract": "contract", "internship": "internship", "intern": "internship",
        }
        obj["employment_type"] = mapping.get(key, etype if etype in (
            "full_time", "part_time", "contract", "internship",
        ) else None)
    return obj