"""Indian financial-year period interpretation helpers.

Indian FY runs from 1 April through 31 March:
Q1 Apr-Jun, Q2 Jul-Sep, Q3 Oct-Dec, Q4 Jan-Mar.
"""
import re
from datetime import datetime

_MONTHS = (
    "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    "jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
    "nov(?:ember)?|dec(?:ember)?"
)
_DATE_RE = re.compile(
    rf"(?P<month_first>\b(?:{_MONTHS})\s+\d{{1,2}},?\s*20\d{{2}}\b)|"
    rf"(?P<day_first>\b\d{{1,2}}\s+(?:{_MONTHS})[,\s]+20\d{{2}}\b)|"
    r"(?P<numeric>\b\d{1,2}[./-]\d{1,2}[./-]20\d{2}\b)",
    re.I,
)


def _parse_date(text):
    match = _DATE_RE.search(text or "")
    if not match:
        return None
    token = match.group(0).replace(",", " ")
    for fmt in ("%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y",
                "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%m-%d-%Y", "%m/%d/%Y", "%m.%d.%Y"):
        try:
            return datetime.strptime(token.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _fy_label(year, month):
    fy_end = year + 1 if month >= 4 else year
    return f"FY{fy_end % 100:02d}"


def _quarter_label(year, month):
    fy = _fy_label(year, month)
    quarter = ((month - 4) % 12) // 3 + 1
    return f"Q{quarter} {fy}"


def _canonical_explicit_period(text):
    label = re.sub(r"\s+", " ", str(text or "").upper())
    label = re.sub(r"[-_]+", " ", label)
    patterns = [
        (r"\bFY\s*(20\d{2}|\d{2})\s*[-/]?\s*Q\s*([1-4])\b", "quarter"),
        (r"\bQ\s*([1-4])\s*[-/]?\s*FY\s*(20\d{2}|\d{2})\b", "quarter_rev"),
        (r"\bH1\s*FY\s*(20\d{2}|\d{2})\b", "h1"),
        (r"\bH2\s*FY\s*(20\d{2}|\d{2})\b", "h2"),
        (r"\b9M\s*FY\s*(20\d{2}|\d{2})\b", "9m"),
        (r"\bFY\s*(20\d{2}|\d{2})\b", "fy"),
    ]
    for pattern, kind in patterns:
        match = re.search(pattern, label)
        if not match:
            continue
        if kind == "quarter":
            year, quarter = match.groups()
            return f"Q{quarter} FY{int(year) % 100:02d}"
        if kind == "quarter_rev":
            quarter, year = match.groups()
            return f"Q{quarter} FY{int(year) % 100:02d}"
        year = match.group(1)
        prefix = {"h1": "H1 ", "h2": "H2 ", "9m": "9M ", "fy": ""}[kind]
        return f"{prefix}FY{int(year) % 100:02d}"
    return None


def period_from_header(header, fallback=None):
    """Interpret a table column header using duration semantics and Indian FY dates."""
    text = re.sub(r"\s+", " ", str(header or "").strip())
    lower = text.lower()
    explicit = _canonical_explicit_period(text)
    date = _parse_date(text)

    if date is None:
        return explicit or fallback

    year, month = date.year, date.month
    fy = _fy_label(year, month)
    if re.search(r"\b(nine months|9 months|nine-month|9-month)\b", lower):
        return f"9M {fy}"
    elapsed_month = ((month - 4) % 12) + 1
    if re.search(r"\b(year[- ]to[- ]date)\b", lower):
        if elapsed_month <= 3:
            return f"Q1 {fy}"
        if elapsed_month <= 6:
            return f"H1 {fy}"
        if elapsed_month <= 9:
            return f"9M {fy}"
        return fy
    if re.search(r"\b(six months|6 months|half year|half-year|six-month)\b", lower):
        return f"H1 {fy}" if elapsed_month <= 6 else f"H2 {fy}"
    if re.search(r"\b(year ended|twelve months|12 months|annual)\b", lower):
        return fy
    # Balance sheets are point-in-time statements. A March 31 "As at" date
    # belongs to the completed financial year, not a standalone Q4 flow period.
    if re.search(r"\bas at\b", lower) and month == 3:
        return fy
    return _quarter_label(year, month)
