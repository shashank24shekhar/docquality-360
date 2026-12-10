"""Reusable, document-agnostic helpers for Indian financial-report extraction.

These helpers deliberately preserve uncertainty: ambiguous units, scopes and
segments are returned as unknown rather than guessed from a company name.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple


_UNIT_PATTERNS = [
    (re.compile(r"(?:₹|rs\.?|inr)\s*(?:in\s*)?(?:thousand\s+)?crores?\b|\bin\s+crores?\b|\bcrs?\.?\b", re.I), "Crores"),
    (re.compile(r"(?:₹|rs\.?|inr)\s*(?:in\s*)?lakhs?\b|\bin\s+lakhs?\b", re.I), "Lakhs"),
    (re.compile(r"(?:₹|rs\.?|inr)\s*(?:in\s*)?millions?\b|\bin\s+millions?\b|\bmn\b", re.I), "Millions"),
    (re.compile(r"(?:₹|rs\.?|inr)\s*(?:in\s*)?billions?\b|\bin\s+billions?\b|\bbn\b", re.I), "Billions"),
    (re.compile(r"(?:₹|rs\.?|inr)\s*(?:in\s*)?thousands?\b|\bin\s+thousands?\b|\b000s\b", re.I), "Thousands"),
    (re.compile(r"₹\s*k\s*cr\b|\brs\.?\s*k\s*cr\b|\bin\s*k\s*cr\b", re.I), "Thousands of Crores"),
]

def detect_currency_unit(*contexts: object) -> Tuple[Optional[str], Optional[str]]:
    """Return (currency, scale) only when explicitly supported by source text."""
    text = " ".join(str(x or "") for x in contexts)
    currency = "INR" if re.search(r"₹|\b(?:inr|rs\.?|rupees?)\b", text, re.I) else None
    # Prefer the more specific K-Cr notation over generic Cr.
    for pattern, unit in reversed(_UNIT_PATTERNS):
        if pattern.search(text):
            return currency or "INR", unit
    return currency, None


def classify_scope(context: object) -> str:
    """Classify the nearest explicit standalone/consolidated cue in local context."""
    text = re.sub(r"\s+", " ", str(context or "")).lower()
    matches = list(re.finditer(r"\b(standalone|consolidated)\b", text))
    if not matches:
        return "Unknown"
    # A local context may contain both words; the last nearby heading is the
    # best available cue. Callers should pass table-local context, not whole PDF.
    return "Standalone" if matches[-1].group(1) == "standalone" else "Consolidated"


def classify_statement(context: object, metric: Optional[str] = None) -> str:
    """Classify a fact using metric semantics first, then local statement headings."""
    m = re.sub(r"[^a-z0-9]+", " ", str(metric or "").lower()).strip()
    balance_metrics = {
        "total assets", "current assets", "non current assets", "total equity",
        "total liabilities", "current liabilities", "borrowings",
        "current borrowings", "non current borrowings", "cash and cash equivalents",
    }
    cash_metrics = {
        "operating cash flow", "investing cash flow", "financing cash flow",
        "cash generated from operations", "capital expenditure",
    }
    income_metrics = {
        "revenue", "total income", "other income", "ebitda", "ebitda margin",
        "profit before tax", "profit after tax", "eps", "finance costs",
        "depreciation amortisation", "gross margin", "pat margin", "pbt margin",
    }
    if m in balance_metrics:
        return "Balance Sheet"
    if m in cash_metrics:
        return "Cash Flow"
    if m in income_metrics:
        return "Income Statement"
    text = re.sub(r"\\s+", " ", str(context or "")).lower()
    if re.search(r"\\b(cash flow|cash flows|net cash generated|cash generated from operations)\\b", text):
        return "Cash Flow"
    if re.search(r"\\b(balance sheet|assets and liabilities|statement of assets)\\b", text):
        return "Balance Sheet"
    if re.search(r"\\b(profit and loss|statement of profit|financial results|income statement)\\b", text):
        return "Income Statement"
    return "Other"


def scale_to_millions(value: float, unit: object):
    """Convert explicit INR monetary scales to INR millions; unknown stays None."""
    label = re.sub(r"[^a-z0-9]+", " ", str(unit or "").lower()).strip()
    factors = {
        "thousands of crores": 10000.0,
        "crores": 10.0,
        "crore": 10.0,
        "lakhs": 0.1,
        "lakh": 0.1,
        "billions": 1000.0,
        "billion": 1000.0,
        "millions": 1.0,
        "million": 1.0,
        "thousands": 0.001,
        "thousand": 0.001,
    }
    factor = factors.get(label)
    return float(value) * factor if factor is not None else None


def detect_business_segments(*contexts: object):
    """Return every explicitly named segment found in the supplied context."""
    text = re.sub(r"\s+", " ", " ".join(str(x or "") for x in contexts)).lower()
    patterns = [
        (r"\bbase business(?:\s*\([^)]*\))?\b", "Base Business"),
        (r"\bibuprofen business\b|\bibuprofen segment\b", "Ibuprofen"),
        (r"\boverall business\b|\boverall performance\b", "Overall"),
    ]
    return [label for pattern, label in patterns if re.search(pattern, text)]


def detect_business_segment(*contexts: object) -> str:
    """Return a segment only when context identifies exactly one segment."""
    found = detect_business_segments(*contexts)
    return found[0] if len(found) == 1 else "Unknown"


def period_basis(period: object) -> str:
    """Return a stable basis label for canonical Indian reporting periods."""
    p = re.sub(r"\s+", " ", str(period or "").strip().upper())
    if re.match(r"Q[1-4]\s+FY\d{2}", p):
        return "Quarter"
    if re.match(r"H[1-2]\s+FY\d{2}", p):
        return "Half Year"
    if re.match(r"9M\s+FY\d{2}", p):
        return "Nine Months"
    if re.match(r"FY\d{2}", p):
        return "Full Year"
    return "Unknown"


def fact_identity(document_id, metric, period, scope, statement_type, segment="Unknown"):
    """Composite natural identity; database surrogate ID remains the primary key."""
    return (document_id, metric, period, period_basis(period), scope, statement_type, segment)
