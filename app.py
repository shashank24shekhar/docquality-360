import hashlib
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin
from urllib.request import Request, build_opener, HTTPRedirectHandler
import ipaddress
import socket

import fitz
import pandas as pd
import plotly.express as px
import streamlit as st

# ============================================================
# DOCQUALITY 360 | Batch intake and document quality comparison
# ============================================================

st.set_page_config(page_title="DocQuality 360", page_icon="📊", layout="wide")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = BASE_DIR / "docquality.db"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

TRACKED_COMPANIES = [
    "Sun Pharma",
    "Divi's Laboratories",
    "Laurus Labs",
    "Syngene International",
    "Sai Life Sciences",
]

COMPANY_ALIASES = {
    "Sun Pharma": ["sun pharma", "sun pharmaceutical", "sun pharmaceutical industries"],
    "Divi's Laboratories": ["divi's laboratories", "divis laboratories", "divi's", "divis"],
    "Laurus Labs": ["laurus labs", "laurus laboratories", "laurus"],
    "Syngene International": ["syngene international", "syngene"],
    "Sai Life Sciences": ["sai life sciences", "sai life"],
}


def _norm_text(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def company_alias_catalog():
    """Tracked companies plus companies already present in this workspace."""
    catalog = {name: list(aliases) for name, aliases in COMPANY_ALIASES.items()}
    try:
        with db() as conn:
            rows = conn.execute("SELECT DISTINCT company FROM documents WHERE company IS NOT NULL").fetchall()
        for row in rows:
            name = (row["company"] or "").strip()
            if name and name not in ("Needs company assignment", "Auto-detect"):
                catalog.setdefault(name, [name])
    except Exception:
        pass
    return catalog


def detect_company_from_content(filename, text, metadata=None):
    """Resolve company from filename, embedded PDF metadata and prominent PDF text."""
    catalog = company_alias_catalog()
    metadata = metadata or {}
    filename_text = _norm_text(Path(filename).stem)
    metadata_text = _norm_text(" ".join(str(metadata.get(k) or "") for k in ("title", "subject", "author", "keywords")))
    opening_text = _norm_text((text or "")[:16000])
    full_text = _norm_text(text or "")
    hits = []
    for company, aliases in catalog.items():
        best = 0
        evidence = []
        for alias in set(aliases + [company]):
            token = _norm_text(alias)
            if len(token) < 4:
                continue
            pattern = r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])"
            filename_count = len(re.findall(pattern, filename_text))
            metadata_count = len(re.findall(pattern, metadata_text))
            opening_count = len(re.findall(pattern, opening_text))
            full_count = len(re.findall(pattern, full_text))
            score = filename_count * 14 + metadata_count * 16 + opening_count * 6 + min(max(full_count-opening_count, 0), 5)
            if score > best:
                best = score
                evidence = [label for count, label in ((filename_count,"filename"),(metadata_count,"PDF metadata"),(opening_count,"opening pages"),(full_count-opening_count,"body text")) if count]
        if best:
            hits.append((best, company, evidence))
    hits.sort(key=lambda item: item[0], reverse=True)
    if not hits:
        return None, "No known company alias found in filename, PDF metadata or content"
    if len(hits) > 1 and hits[0][0] == hits[1][0]:
        return None, "Ambiguous company evidence: " + ", ".join(x[1] for x in hits if x[0] == hits[0][0])
    # A lone incidental mention deep in the document is not enough to auto-assign.
    if hits[0][0] < 6:
        return None, "Company evidence is too weak; manual assignment required"
    if len(hits) > 1 and hits[1][0] >= hits[0][0] * 0.8:
        return None, "Conflicting company evidence: " + ", ".join(x[1] for x in hits[:2])
    return hits[0][1], "Matched from " + ", ".join(hits[0][2])


def normalize_reporting_period(text, detected_period=None, filename=None):
    """Return only FY YYYY, FYNN QN, or None using filename first, then PDF content."""
    # Parse the filename independently and first: filenames such as
    # FY27-Q2-Earnings-Call-Transcript.pdf are authoritative period hints.
    filename_text = Path(filename).stem.lower() if filename else ""
    filename_patterns = [
        r"(?<![a-z0-9])fy\s*(\d{2,4})\s*[-_/ ]*\s*q\s*([1-4])(?!\d)",
        r"(?<![a-z0-9])q\s*([1-4])\s*[-_/ ]*\s*fy\s*(\d{2,4})(?!\d)",
    ]
    for idx, pattern in enumerate(filename_patterns):
        match = re.search(pattern, filename_text)
        if match:
            if idx == 0:
                fy_num, quarter = int(match.group(1)), int(match.group(2))
            else:
                quarter, fy_num = int(match.group(1)), int(match.group(2))
            fy_num = fy_num if fy_num >= 100 else 2000 + fy_num
            return f"FY{str(fy_num)[-2:]} Q{quarter}"

    source = " ".join(x for x in [filename or "", detected_period or "", (text or "")[:30000]] if x)
    low = source.lower()

    # Explicit quarter formats: FY27 Q1, FY 2027-Q2, Q3 FY27.
    q_match = re.search(r"\bfy\s*(\d{2,4})\s*[-/]?\s*q\s*([1-4])\b", low)
    if q_match:
        fy_num, quarter = int(q_match.group(1)), int(q_match.group(2))
        fy_num = fy_num if fy_num >= 100 else 2000 + fy_num
        return f"FY{str(fy_num)[-2:]} Q{quarter}"
    q_match = re.search(r"\bq\s*([1-4])\s*[-/]?\s*fy\s*(\d{2,4})\b", low)
    if q_match:
        quarter, fy_num = int(q_match.group(1)), int(q_match.group(2))
        fy_num = fy_num if fy_num >= 100 else 2000 + fy_num
        return f"FY{str(fy_num)[-2:]} Q{quarter}"

    # Full-year labels: FY 2027, FY27, FY 2026-27, 2026-27 financial year.
    fy_match = re.search(r"\bfy\s*(20\d{2})\s*[-/]\s*(\d{2,4})\b", low)
    if fy_match:
        end_year = int(fy_match.group(2))
        if end_year < 100:
            end_year = (int(fy_match.group(1)) // 100) * 100 + end_year
        return f"FY {end_year}"
    fy_match = re.search(r"\bfy\s*(20\d{2})\b", low)
    if fy_match:
        return f"FY {int(fy_match.group(1))}"
    fy_match = re.search(r"\bfy\s*(\d{2})\b", low)
    if fy_match:
        return f"FY {2000 + int(fy_match.group(1))}"

    # Date/month-to-quarter mapping. Apr-Jun Q1, Jul-Sep Q2,
    # Oct-Dec Q3, Jan-Mar Q4; FY is the year in which March falls.
    month_map = {m.lower(): i for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June",
         "July", "August", "September", "October", "November", "December"], 1
    )}
    month_map.update({k[:3]: v for k, v in list(month_map.items())})

    date_patterns = [
        r"\b(?:quarter|period)\s+ended\s+(\d{1,2})\s+([a-z]{3,9})\s+(20\d{2})\b",
        r"\b(?:quarter|period)\s+ended\s+([a-z]{3,9})\s+(\d{1,2}),?\s+(20\d{2})\b",
        r"\b(\d{1,2})[- /]([a-z]{3,9})[- /](20\d{2})\b",
        r"\b([a-z]{3,9})\s+(20\d{2})\b",
    ]
    for idx, pattern in enumerate(date_patterns):
        match = re.search(pattern, low)
        if not match:
            continue
        groups = match.groups()
        month_token = groups[1] if idx in (0, 2) else groups[0]
        year_token = groups[2] if idx in (0, 1, 2) else groups[1]
        month = month_map.get(month_token[:3])
        if not month:
            continue
        year = int(year_token)
        quarter = ((month - 4) % 12) // 3 + 1
        fy_end = year + 1 if month >= 4 else year
        return f"FY{str(fy_end)[-2:]} Q{quarter}"

    return None

def detect_company_mismatch(filename, text, selected_company):
    """Detect clear tracked-company conflicts using filename and extracted PDF text."""
    if not selected_company:
        return None

    filename_text = re.sub(r"[^a-z0-9 ]", " ", Path(filename).stem.lower())
    opening_text = re.sub(r"[^a-z0-9 ]", " ", (text or "")[:12000].lower())
    selected_aliases = COMPANY_ALIASES.get(selected_company, [selected_company.lower()])
    selected_found = any(
        re.search(r"\b" + re.escape(re.sub(r"[^a-z0-9 ]", " ", alias.lower()).strip()) + r"\b", filename_text)
        or re.search(r"\b" + re.escape(re.sub(r"[^a-z0-9 ]", " ", alias.lower()).strip()) + r"\b", opening_text)
        for alias in selected_aliases
    )

    detected_others = []
    for company_name, aliases in COMPANY_ALIASES.items():
        if company_name == selected_company:
            continue
        for alias in aliases:
            normalized_alias = re.sub(r"[^a-z0-9 ]", " ", alias.lower()).strip()
            if not normalized_alias:
                continue
            if re.search(r"\b" + re.escape(normalized_alias) + r"\b", filename_text):
                detected_others.append(company_name)
                break
            if re.search(r"\b" + re.escape(normalized_alias) + r"\b", opening_text[:5000]):
                detected_others.append(company_name)
                break

    if detected_others and not selected_found:
        return detected_others[0]
    return None


# Transparent heuristic indicators for this first POC.
# They are not a substitute for a labelled ground-truth evaluation set.
DOC_TERMS = [
    "annual report", "quarterly results", "financial results",
    "investor presentation", "balance sheet", "cash flow",
    "statement of profit", "revenue from operations", "profit after tax",
    "earnings per share", "management discussion", "auditor's report",
    "directors' report", "consolidated financial statements",
    "unaudited", "audited", "quarter ended", "year ended",
]
FIELD_PATTERNS = {
    "Company / entity": [
        r"(?:company name|name of the company)\s*[:\-]?\s*([A-Za-z0-9&.,'() -]{3,80})"
    ],
    "Reporting period": [
        r"\b(Q[1-4]\s*(?:FY\s*)?20\d{2})\b",
        r"\b(FY\s*20\d{2}(?:[-/]\d{2,4})?)\b",
        r"\b(?:quarter|year) ended\s+[A-Za-z0-9 ,'-]{3,35}",
    ],
    "Revenue": [
        r"(?:revenue from operations|total income|revenue)[^\d]{0,70}([\d,]+(?:\.\d+)?)"
    ],
    "Profit after tax": [
        r"(?:profit for the period|profit after tax|net profit)[^\d]{0,70}([\d,]+(?:\.\d+)?)"
    ],
}
FINANCIAL_HINTS = [
    "revenue", "profit", "loss", "ebitda", "assets", "liabilities",
    "equity", "cash flow", "balance sheet", "financial year",
    "quarter ended", "annual report", "financial results",
]
TYPE_HINTS = {
    "Annual Report": ["annual report", "directors' report", "auditor's report"],
    "Quarterly Results": ["quarter ended", "financial results", "limited review"],
    "Investor Presentation": ["investor presentation", "earnings presentation"],
    "Earnings Transcript": ["earnings call transcript", "conference call transcript"],
}


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT, company TEXT, period TEXT, doc_type TEXT,
                pages INTEGER, characters INTEGER, revenue TEXT, pat TEXT,
                extraction_status TEXT, quality_score INTEGER, exceptions TEXT,
                source_hash TEXT, processed_at TEXT
            )
        """)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(documents)")}
        migrations = {
            "original_period": "TEXT",
            "company_detection_note": "TEXT",
            "source_path": "TEXT",
            "ticker": "TEXT",
            "validation_status": "TEXT",
            "validation_notes": "TEXT",
            "text_extraction_method": "TEXT",
            "batch_id": "TEXT",
            "quality_bucket": "TEXT",
            "readability_score": "INTEGER",
            "completeness_score": "INTEGER",
            "metadata_score": "INTEGER",
            "traceability_score": "INTEGER",
            "document_category": "TEXT",
            "source_origin": "TEXT",
            "source_url": "TEXT",
        }
        for col, typ in migrations.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {col} {typ}")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS batches (
                batch_id TEXT PRIMARY KEY,
                batch_name TEXT,
                company TEXT,
                created_at TEXT,
                document_count INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT, company TEXT, source_hash TEXT,
                outcome TEXT, reason TEXT, attempted_at TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_hash ON documents(source_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_company ON documents(company)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS enrichment_runs (
                run_id TEXT PRIMARY KEY, company TEXT, source_type TEXT,
                source_name TEXT, source_url TEXT, status TEXT, message TEXT,
                metrics_found INTEGER DEFAULT 0, created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS enrichment_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, company TEXT,
                metric TEXT, reported_value TEXT, normalized_value REAL,
                normalized_unit TEXT, currency TEXT, reporting_period TEXT,
                classification TEXT, source_type TEXT, source_name TEXT,
                source_url TEXT, source_document_id INTEGER, evidence TEXT,
                confidence TEXT, created_at TEXT
            )
        """)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(enrichment_metrics)").fetchall()}
        if "review_status" not in columns:
            conn.execute("ALTER TABLE enrichment_metrics ADD COLUMN review_status TEXT DEFAULT 'Pending review'")
        conn.execute("UPDATE enrichment_metrics SET review_status='Pending review' WHERE review_status IS NULL OR review_status=''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_enrichment_company ON enrichment_metrics(company)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS custom_metric_catalog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                category TEXT,
                unit TEXT,
                aliases TEXT,
                description TEXT,
                active INTEGER DEFAULT 1,
                created_at TEXT
            )
        """)
        # Backfill normalized Indian fiscal quarters for records already in the local DB.
        for row in conn.execute("SELECT id, filename, period, original_period FROM documents").fetchall():
            raw_period = row["original_period"] or row["period"] or ""
            normalized = normalize_reporting_period(raw_period, raw_period, row["filename"]) or "Not detected"
            if normalized != (row["period"] or "Not detected"):
                conn.execute(
                    "UPDATE documents SET original_period=COALESCE(original_period, ?), period=? WHERE id=?",
                    (raw_period, normalized, row["id"]),
                )


init_db()
def extract_pdf(data):
    with fitz.open(stream=data, filetype="pdf") as pdf:
        texts = [p.get_text("text") or "" for p in pdf]
        metadata = pdf.metadata or {}
        return "\n".join(texts), len(pdf), pdf.is_encrypted, metadata



DEEP_SEARCH_TERMS = {
    "Revenue": [r"revenue from operations", r"total revenue", r"revenue", r"turnover", r"sales"],
    "EBITDA": [r"\bEBITDA\b", r"operating earnings"],
    "EBITDA margin": [r"EBITDA margin", r"EBITDA as a percentage"],
    "Profit after tax (PAT)": [r"profit after tax", r"\bPAT\b", r"net profit", r"profit for the period"],
    "PAT margin": [r"PAT margin", r"net profit margin"],
    "EPS": [r"earnings per share", r"\bEPS\b"],
    "Gross margin": [r"gross margin", r"gross profit margin"],
    "Net debt": [r"net debt", r"net borrowings"],
    "Operating cash flow": [r"cash generated from operations", r"cash flow from operating activities", r"operating cash flow"],
    "Capital expenditure": [r"capital expenditure", r"\bcapex\b"],
    "R&D expenditure": [r"research and development expenditure", r"R&D expenditure", r"research spend"],
}

def deep_search_financial_documents(documents):
    """Context-aware full-text scan for financial metrics missed by first-pass extraction."""
    findings = []
    for _, doc in documents.iterrows():
        source_path = str(doc.get("source_path") or "")
        path = (BASE_DIR / source_path).resolve()
        try:
            if not path.is_relative_to(UPLOAD_DIR.resolve()) or not path.is_file():
                continue
            with fitz.open(path) as pdf:
                pages = [(page.get_text("text") or "") for page in pdf]
        except Exception:
            continue

        full_text = "\n".join(pages)
        inferred_period = normalize_reporting_period(full_text, None, str(doc.get("filename") or ""))
        # Half-year results cover two quarters. Use the publication/report date to
        # identify the latest quarter only when the document explicitly says Q2/H1.
        if inferred_period == "Not detected" or not inferred_period:
            half_year = re.search(r"\bH1\s*(?:FY)?\s*['’]?(20\d{2}|\d{2})\b", full_text, re.I)
            date_match = re.search(r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+(20\d{2})", full_text, re.I)
            if half_year and date_match:
                year = int(half_year.group(1))
                fy = year if year >= 100 else 2000 + year
                month_name = re.search(r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+20\d{2}", full_text, re.I)
                if month_name:
                    month = datetime.strptime(month_name.group(1), "%B").month
                    if month in (10, 11, 12):
                        inferred_period = f"FY{str(fy)[-2:]} Q2"
                    elif month in (7, 8, 9):
                        inferred_period = f"FY{str(fy)[-2:]} Q2"
                    elif month in (4, 5, 6):
                        inferred_period = f"FY{str(fy)[-2:]} Q1"
                    elif month in (1, 2, 3):
                        inferred_period = f"FY{str(fy)[-2:]} Q4"

        for page_no, page_text in enumerate(pages, start=1):
            lines = [re.sub(r"\s+", " ", line).strip() for line in page_text.splitlines() if line.strip()]
            for metric, patterns in DEEP_SEARCH_TERMS.items():
                for idx, line in enumerate(lines):
                    if not any(re.search(pattern, line, re.I) for pattern in patterns):
                        continue
                    context = " ".join(lines[idx:min(len(lines), idx+3)])
                    # Capture numeric values in the same line or adjacent context.
                    numeric = re.search(r"(?:₹|Rs\.?|INR)?\s*([-+]?\d[\d,]*(?:\.\d+)?)\s*(crore|cr\.?|lakh|million|billion|%)?", context, re.I)
                    if not numeric:
                        continue
                    value = numeric.group(1).replace(",", "")
                    unit = (numeric.group(2) or "").strip()
                    if not unit and not re.search(r"(?:₹|Rs\.?|INR)", context, re.I):
                        continue
                    findings.append({
                        "Company": str(doc.get("company") or ""),
                        "Document": str(doc.get("filename") or ""),
                        "Source document ID": int(doc.get("id", 0) or 0),
                        "Document period": str(doc.get("period") or "Not detected"),
                        "Inferred period": inferred_period or "Not detected",
                        "Metric candidate": metric,
                        "Value candidate": f"{value} {unit}".strip(),
                        "Page": page_no,
                        "Evidence": context[:420],
                    })
                    break
    if not findings:
        return pd.DataFrame(columns=["Company","Document","Document period","Inferred period","Metric candidate","Value candidate","Page","Evidence"])
    result = pd.DataFrame(findings).drop_duplicates(subset=["Document","Metric candidate","Page","Evidence"])
    return result


def save_deep_search_candidates(findings):
    """Persist deep-search findings as unreviewed metric candidates for all workspace views."""
    if findings is None or findings.empty:
        return 0
    run_id = "DS-" + datetime.now().strftime("%y%m%d-%H%M%S-%f")
    created_at = datetime.now().isoformat(timespec="seconds")
    saved = 0
    with db() as conn:
        companies = sorted(findings["Company"].dropna().astype(str).unique().tolist())
        company_label = ", ".join(companies)[:200]
        conn.execute(
            """INSERT INTO enrichment_runs
               (run_id, company, source_type, source_name, source_url, status, message, metrics_found, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, company_label, "PDF Deep Search", "Deep Search", None, "Completed",
             "Deep-search findings saved as pending-review candidates.", 0, created_at),
        )
        for _, row in findings.iterrows():
            raw_value = str(row.get("Value candidate") or "")
            number = re.search(r"-?\d[\d,]*(?:\.\d+)?", raw_value)
            if not number:
                continue
            normalized_value = float(number.group(0).replace(",", ""))
            unit_match = re.search(r"(crore|cr\.?|lakh|million|billion|%)", raw_value, re.I)
            unit = unit_match.group(1).lower() if unit_match else ""
            period = str(row.get("Inferred period") or row.get("Document period") or "Not detected")
            source_doc_id = int(row.get("Source document ID", 0) or 0) or None
            evidence = f"Page {row.get('Page')}: {row.get('Evidence', '')}"
            duplicate = conn.execute(
                """SELECT id FROM enrichment_metrics
                   WHERE company=? AND metric=? AND reporting_period=? AND source_document_id=?
                     AND source_type='PDF Deep Search' AND evidence=? LIMIT 1""",
                (str(row.get("Company") or ""), str(row.get("Metric candidate") or ""), period, source_doc_id, evidence),
            ).fetchone()
            if duplicate:
                continue
            conn.execute(
                """INSERT INTO enrichment_metrics
                   (run_id, company, metric, reported_value, normalized_value, normalized_unit,
                    currency, reporting_period, classification, source_type, source_name,
                    source_url, source_document_id, evidence, confidence, created_at, review_status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, str(row.get("Company") or ""), str(row.get("Metric candidate") or ""),
                 raw_value, normalized_value, unit, "INR" if re.search(r"(₹|Rs\.?|INR)", raw_value, re.I) else None,
                 period, "Financial metric candidate", "PDF Deep Search", str(row.get("Document") or ""),
                 None, source_doc_id, evidence, "Medium", created_at, "Pending review"),
            )
            saved += 1
        conn.execute("UPDATE enrichment_runs SET metrics_found=? WHERE run_id=?", (saved, run_id))
    return saved


def canonical_financial_metric(name):
    """Map source-specific labels to stable metric families without losing source labels."""
    value = re.sub(r"\s+", " ", str(name or "").strip().lower())
    if any(x in value for x in ("ebitda margin", "operating ebitda margin")):
        return "EBITDA margin"
    if "ebitda" in value:
        return "EBITDA"
    if any(x in value for x in ("pat margin", "profit after tax margin", "net profit margin")):
        return "PAT margin"
    if "pat before exceptional" in value or "profit before exceptional" in value:
        return "PAT before exceptional item"
    if any(x in value for x in ("pat after exceptional", "profit after exceptional")):
        return "Profit after tax (PAT)"
    if any(x in value for x in ("pat", "profit after tax", "profit for the period", "net profit")):
        return "Profit after tax (PAT)"
    if any(x in value for x in ("revenue", "turnover", "sales")):
        return "Revenue"
    if "earnings per share" in value or value == "eps":
        return "EPS"
    if "gross margin" in value:
        return "Gross margin"
    if "net debt" in value or "net borrowings" in value:
        return "Net debt"
    if "operating cash flow" in value or "cash generated from operations" in value or "cash flow from operating" in value:
        return "Operating cash flow"
    if "capital expenditure" in value or "capex" in value:
        return "Capital expenditure"
    if "research and development" in value or "r&d" in value:
        return "R&D expenditure"
    return str(name or "").strip()

def detect_type(text):
    low = text.lower()
    for name, hints in TYPE_HINTS.items():
        if any(h in low for h in hints):
            return name
    return "Other / Unclassified"


def find_field(text, patterns):
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            return (match.group(1) if match.lastindex else match.group(0)).strip()[:100]
    return None


def metric_confidence_score(row):
    """Transparent evidence-completeness heuristic; not a calibrated probability."""
    score = 35
    evidence = str(row.get("evidence") or "").strip()
    unit = str(row.get("normalized_unit") or "").strip().lower()
    period = str(row.get("reporting_period") or "").strip()
    value = row.get("normalized_value")
    if len(evidence) >= 100:
        score += 20
    elif len(evidence) >= 40:
        score += 10
    if pd.notna(value):
        score += 15
    if unit and unit not in ("reported unit", "none", "nan"):
        score += 15
    if period and period.lower() != "not detected":
        score += 15
    return min(100, score)


def confidence_label(score):
    if score >= 80:
        return "High"
    if score >= 60:
        return "Medium"
    return "Low"


def score_document(text, pages):
    """Return transparent component scores and diagnostics."""
    chars = len(text.strip())
    low = text.lower()
    words = re.findall(r"\b[\w'-]+\b", text)
    financial_hits = sum(1 for term in DOC_TERMS if term in low)
    hint_hits = sum(1 for term in FINANCIAL_HINTS if term in low)

    # Readability proxy: selectable text volume and average text per page.
    if pages <= 0 or chars == 0:
        readability = 0
    else:
        per_page = chars / pages
        readability = min(100, round((min(chars, 5000) / 5000) * 65 + min(per_page, 1200) / 1200 * 35))

    # Completeness proxy: presence of useful financial/document sections.
    completeness_checks = [
        financial_hits >= 1,
        any(x in low for x in ["revenue", "income", "turnover"]),
        any(x in low for x in ["profit", "loss", "ebitda"]),
        any(x in low for x in ["assets", "liabilities", "cash flow"]),
        any(x in low for x in ["quarter ended", "year ended", "fy20", "fy 20"]),
    ]
    completeness = round(sum(completeness_checks) / len(completeness_checks) * 100)

    # Metadata proxy: document type, reporting period and entity cues.
    doc_type = detect_type(text)
    period = find_field(text, FIELD_PATTERNS["Reporting period"])
    metadata_checks = [
        doc_type != "Other / Unclassified",
        period is not None,
        any(x in low for x in ["limited", "ltd", "inc.", "corporation", "company"]),
    ]
    metadata = round(sum(metadata_checks) / len(metadata_checks) * 100)

    # Traceability proxy: page count and selectable text available for page-level review.
    traceability = 100 if pages > 0 and chars >= 120 else (35 if pages > 0 else 0)

    # Weighted initial score; later stages can add enrichment and verified accuracy.
    overall = round(
        readability * 0.30
        + completeness * 0.30
        + metadata * 0.25
        + traceability * 0.15
    )

    # Generic PDFs are allowed. A non-financial PDF is not automatically junk.
    category = "Financial / Business" if financial_hits >= 2 or hint_hits >= 3 else "Other / Unclassified"
    if chars < 120:
        bucket = "Poor"
        notes = ["Very little selectable text; likely scanned, image-only or empty."]
    else:
        notes = []
        if completeness < 60:
            notes.append("Expected financial/business content indicators are incomplete.")
        if metadata < 67:
            notes.append("Document type, reporting period or entity metadata is missing.")
        if readability < 60:
            notes.append("Low extracted text volume relative to document length.")
        if category == "Other / Unclassified":
            notes.append("No strong financial/business content indicators; review document relevance.")
        bucket = "Good" if overall >= 80 else "Average" if overall >= 50 else "Poor"

    if not notes:
        notes = ["No major issues detected by the current rule-based checks."]
    return {
        "score": overall,
        "bucket": bucket,
        "readability": readability,
        "completeness": completeness,
        "metadata": metadata,
        "traceability": traceability,
        "category": category,
        "doc_type": doc_type,
        "period": period or "Not detected",
        "revenue": find_field(text, FIELD_PATTERNS["Revenue"]) or "Not detected",
        "pat": find_field(text, FIELD_PATTERNS["Profit after tax"]) or "Not detected",
        "characters": chars,
        "words": len(words),
        "notes": notes,
        "financial_hits": financial_hits,
    }


def log_attempt(filename, company, digest, outcome, reason):
    with db() as conn:
        conn.execute(
            """INSERT INTO document_attempts
            (filename, company, source_hash, outcome, reason, attempted_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (filename, company, digest, outcome, reason, datetime.now().isoformat(timespec="seconds")),
        )


def process_file(upload, company, batch_id, ticker=""):
    data = upload.getvalue()
    digest = hashlib.sha256(data).hexdigest()

    try:
        text, pages, encrypted, pdf_metadata = extract_pdf(data)
    except Exception as exc:
        msg = f"Could not read this PDF: {exc}"
        log_attempt(upload.name, company, digest, "Error", msg)
        return {"outcome": "Error", "message": msg}
    if encrypted:
        msg = "Password-protected PDF; could not inspect its contents."
        log_attempt(upload.name, company, digest, "Needs review", msg)
        return {"outcome": "Needs review", "message": msg}

    # Every batch is now explicitly associated with one company.
    storage_company = company

    # Run mismatch validation only when the user explicitly selected a company.
    # Auto-detect must reach the content-based resolver below.
    detected_company = None
    mismatch_message = ""
    if company != "Auto-detect":
        detected_company = detect_company_mismatch(upload.name, text, company)
        mismatch_message = (
            f"COMPANY MISMATCH: this document appears to belong to {detected_company}, "
            f"but the batch is assigned to {company}. The document was not added to this batch."
            if detected_company else ""
        )

    with db() as conn:
        dup = conn.execute("SELECT id FROM documents WHERE source_hash=?", (digest,)).fetchone()
    if dup:
        msg = f"Duplicate file: already stored as document #{dup['id']}."
        if mismatch_message:
            msg += " " + mismatch_message
        log_attempt(upload.name, company, digest, "Duplicate / mismatch" if detected_company else "Duplicate", msg)
        return {"outcome": "Company mismatch" if detected_company else "Duplicate", "message": msg}

    if detected_company:
        log_attempt(upload.name, company, digest, "Company mismatch", mismatch_message)
        return {"outcome": "Company mismatch", "message": mismatch_message}

    detected_company, detection_note = detect_company_from_content(upload.name, text, pdf_metadata)
    if company == "Auto-detect":
        # Keep ambiguous files in the repository so users can assign them manually.
        storage_company = detected_company or "Needs company assignment"
    else:
        # A user-selected collection is authoritative unless clear conflicting evidence exists.
        if detected_company and detected_company != company:
            mismatch_message = (
                f"Detected {detected_company} in the PDF, but upload was assigned to {company}. "
                "Choose the correct company or use Auto-detect."
            )
            log_attempt(upload.name, company, digest, "Company mismatch", mismatch_message)
            return {"outcome": "Company mismatch", "message": mismatch_message}
        storage_company = company

    result = score_document(text, pages)
    original_period = result["period"]
    metadata_period = " ".join(str(pdf_metadata.get(k) or "") for k in ("title", "subject", "creationDate", "modDate"))
    normalized_period = normalize_reporting_period(" ".join([text, metadata_period]), original_period, upload.name) or "Not detected"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(upload.name).name)
    stored = UPLOAD_DIR / f"{digest[:12]}_{safe}"
    stored.write_bytes(data)

    exceptions = "; ".join(result["notes"])
    with db() as conn:
        conn.execute("""
            INSERT INTO documents (
                filename, company, period, doc_type, pages, characters, revenue, pat,
                extraction_status, quality_score, exceptions, source_hash, processed_at,
                original_period, company_detection_note, source_path, ticker, validation_status, validation_notes,
                text_extraction_method, batch_id, quality_bucket, readability_score,
                completeness_score, metadata_score, traceability_score, document_category
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            upload.name, storage_company, normalized_period, result["doc_type"], pages,
            result["characters"], result["revenue"], result["pat"],
            "Processed", result["score"], exceptions, digest,
            datetime.now().isoformat(timespec="seconds"),
            original_period, detection_note,
            str(stored.relative_to(BASE_DIR)), ticker or None,
            "Passed heuristic company check", " ".join(result["notes"]),
            "Text extraction" if result["characters"] >= 120 else "OCR required",
            batch_id, result["bucket"], result["readability"], result["completeness"],
            result["metadata"], result["traceability"], result["category"],
        ))

        inserted_document_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Automatically scan newly uploaded company reports. Findings remain pending
    # review and are not treated as verified financial facts.
    auto_enrichment_message = ""
    if storage_company not in ("Auto-detect", "Needs company assignment"):
        try:
            _, auto_candidates = save_enrichment(
                storage_company, "Company document", upload.name, text,
                normalized_period, source_document_id=int(inserted_document_id)
            )
            auto_enrichment_message = (
                f" · {len(auto_candidates)} financial candidate(s) queued for review"
                if auto_candidates else
                " · no supported financial metric/value pairs detected yet"
            )
        except Exception as exc:
            auto_enrichment_message = f" · automatic financial scan could not complete: {exc}"
    period_label = normalized_period if normalized_period != "Not detected" else "Period not detected"
    company_label = storage_company
    message = (
        f"Company: {company_label} · "
        f"Reporting period: {period_label} · "
        f"Document type: {result['doc_type']} · "
        f"Quality score: {result['score']}/100"
        f"{auto_enrichment_message}"
    )
    return {
        "outcome": result["bucket"],
        "message": message,
        "company": company_label,
        "period": normalized_period,
        "doc_type": result["doc_type"],
        **result,
    }


METRIC_RULES = {
    "Revenue": [r"(?:revenue from operations|total revenue|revenue)"],
    "EBITDA": [r"\bEBITDA\b"],
    "EBITDA margin": [r"\bEBITDA\s+margin\b"],
    "Profit after tax (PAT)": [r"(?:profit after tax|\bPAT\b|net profit)"],
    "PAT margin": [r"\bPAT\s+margin\b"],
    "EPS": [r"(?:earnings per share|\bEPS\b)"],
    "Gross margin": [r"\bgross\s+margin\b"],
    "Net debt": [r"\bnet debt\b"],
    "Operating cash flow": [r"(?:cash generated from operations|operating cash flow)"],
    "Capital expenditure": [r"(?:capital expenditure|\bcapex\b)"],
    "R&D expenditure": [r"(?:research and development expenditure|R&D expenditure)"],
}

def load_custom_metric_rules():
    try:
        with db() as conn:
            rows = conn.execute("SELECT name, aliases FROM custom_metric_catalog WHERE active=1 ORDER BY name").fetchall()
        rules = {}
        for row in rows:
            aliases = [x.strip() for x in (row["aliases"] or "").split(",") if x.strip()]
            if aliases:
                rules[row["name"]] = [r"(?:" + "|".join(re.escape(x) for x in aliases) + r")"]
        return rules
    except Exception:
        return {}

def all_metric_rules():
    return {**METRIC_RULES, **load_custom_metric_rules()}
FINANCIAL_URL_HINTS = (
    "revenue", "ebitda", "profit", "pat", "eps", "financial results",
    "quarter ended", "annual report", "target price", "price target",
    "buy rating", "sell rating", "brokerage", "analyst", "margin",
    "cash flow", "capex", "guidance", "forecast", "earnings",
)

def _number_and_unit(text, start, end):
    snippet = text[start:min(len(text), end+180)]
    match = re.search(r"(?P<currency>₹|rs\.?|inr|usd|\$)?\s*(?P<number>\(?-?\d[\d,]*(?:\.\d+)?\)?)\s*(?P<unit>%|crores?|cr\.?|lakhs?|lacs?|millions?|mn|billions?|bn|thousands?)?", snippet, re.I)
    if not match:
        return None
    raw_num = match.group("number").replace(",", "")
    negative = raw_num.startswith("(") and raw_num.endswith(")")
    try:
        value = abs(float(raw_num.strip("()")))
    except ValueError:
        return None
    if negative:
        value = -value
    unit = (match.group("unit") or "").lower().rstrip(".")
    currency_token = (match.group("currency") or "").lower()
    currency = "INR" if currency_token in ("₹", "rs", "rs.", "inr") else ("USD" if currency_token in ("$", "usd") else None)
    scale = {"crore":1,"crores":1,"cr":1,"lakh":0.01,"lakhs":0.01,"lac":0.01,"lacs":0.01,
             "million":0.1,"millions":0.1,"mn":0.1,"billion":10,"billions":10,"bn":10,
             "thousand":0.0001,"thousands":0.0001}.get(unit)
    if scale is not None and currency == "INR":
        return raw_num, value*scale, "INR crore", currency
    if unit in ("%",):
        return raw_num, value, "%", currency
    return raw_num, None, unit or "reported unit", currency

def extract_financial_candidates(text, company, period, source_type, source_name, source_url=None, source_document_id=None):
    rows = []
    for metric, patterns in all_metric_rules().items():
        for pattern in patterns:
            for match in re.finditer(pattern, text or "", re.I):
                # Prefer the first nearby numeric value; only keep evidence when a value is found.
                start, end = match.span()
                value_info = _number_and_unit(text, end, min(len(text), end+180))
                if not value_info:
                    continue
                raw, normalized, normalized_unit, currency = value_info
                # Basic semantic unit guard: percentage metrics must carry %, while
                # absolute financial metrics must not be captured from a percentage.
                percentage_metrics = {"EBITDA margin", "PAT margin", "Gross margin"}
                if metric in percentage_metrics and normalized_unit != "%":
                    continue
                if metric not in percentage_metrics and normalized_unit == "%":
                    continue
                evidence = (text[max(0,start-100):min(len(text),end+180)]).replace("\n"," ").strip()[:420]
                rows.append({
                    "metric": metric, "reported_value": raw,
                    "normalized_value": normalized, "normalized_unit": normalized_unit,
                    "currency": currency, "reporting_period": period or "Not detected",
                    "classification": "Unclassified source claim — review before use",
                    "source_type": source_type, "source_name": source_name,
                    "source_url": source_url, "source_document_id": source_document_id,
                    "evidence": evidence, "confidence": "Heuristic candidate",
                })
                break
            if rows and rows[-1]["metric"] == metric:
                break
    return rows

def save_enrichment(company, source_type, source_name, source_text, period, source_url=None, source_document_id=None):
    candidates = extract_financial_candidates(source_text, company, period, source_type, source_name, source_url, source_document_id)
    run_id = "ENR-" + datetime.now().strftime("%y%m%d-%H%M%S-%f")
    status = "Completed" if candidates else "No metrics detected"
    message = f"{len(candidates)} metric candidates captured." if candidates else "No supported financial metric/value pairs were detected."
    now = datetime.now().isoformat(timespec="seconds")
    with db() as conn:
        conn.execute("INSERT INTO enrichment_runs(run_id,company,source_type,source_name,source_url,status,message,metrics_found,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (run_id,company,source_type,source_name,source_url,status,message,len(candidates),now))
        for item in candidates:
            conn.execute("""INSERT INTO enrichment_metrics(
                run_id,company,metric,reported_value,normalized_value,normalized_unit,currency,
                reporting_period,classification,source_type,source_name,source_url,
                source_document_id,evidence,confidence,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id,company,item["metric"],item["reported_value"],item["normalized_value"],
             item["normalized_unit"],item["currency"],item["reporting_period"],item["classification"],
             item["source_type"],item["source_name"],item["source_url"],item["source_document_id"],
             item["evidence"],item["confidence"],now))
    return run_id, candidates

class _ArticleTextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts=[]
        self.skip_depth=0
        self.skip_tags={"script","style","noscript","svg","nav","footer","header","aside"}
    def handle_starttag(self, tag, attrs):
        if tag in self.skip_tags: self.skip_depth += 1
    def handle_endtag(self, tag):
        if tag in self.skip_tags and self.skip_depth: self.skip_depth -= 1
    def handle_data(self, data):
        if not self.skip_depth:
            value=data.strip()
            if value: self.parts.append(value)

def _validate_public_url(url):
    parsed=urlparse((url or "").strip())
    if parsed.scheme not in ("http","https") or not parsed.hostname:
        raise ValueError("Enter a valid public http/https URL.")
    host=parsed.hostname.lower()
    if host in ("localhost",) or host.endswith((".local",".internal")):
        raise ValueError("Private or local URLs are not allowed.")
    try:
        addresses=socket.getaddrinfo(host,None)
        for item in addresses:
            ip=ipaddress.ip_address(item[4][0])
            if not ip.is_global:
                raise ValueError("This URL resolves to a private or non-public network address.")
    except socket.gaierror:
        raise ValueError("The URL host could not be resolved.")
    return parsed

class _SafeRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def fetch_article_text(url):
    _validate_public_url(url)
    opener=build_opener(_SafeRedirectHandler())
    request=Request(url,headers={"User-Agent":"DocQuality360/1.0 (article research reader)","Accept":"text/html,application/pdf;q=0.9,*/*;q=0.5"})
    with opener.open(request,timeout=12) as response:
        final_url=response.geturl()
        _validate_public_url(final_url)
        content_type=response.headers.get("Content-Type","").lower()
        payload=response.read(4*1024*1024+1)
    if len(payload)>4*1024*1024:
        raise ValueError("The source is larger than the 4 MB V1 retrieval limit.")
    if "pdf" in content_type or payload[:4]==b"%PDF":
        text, pages, encrypted, _metadata=extract_pdf(payload)
        if encrypted: raise ValueError("The linked PDF is password protected.")
        return text, final_url, "PDF"
    if "html" not in content_type and b"<html" not in payload[:1000].lower():
        raise ValueError("The URL did not return a readable HTML article or PDF.")
    parser=_ArticleTextParser()
    parser.feed(payload.decode("utf-8",errors="replace"))
    return " ".join(parser.parts), final_url, "Web article"

def reset_all_workspace_data():
    """Clear all user-generated workspace records and uploaded PDFs; retain schema and app code."""
    with db() as conn:
        for table in ("enrichment_metrics", "enrichment_runs", "document_attempts", "documents", "batches", "custom_metric_catalog"):
            conn.execute(f"DELETE FROM {table}")
        for table in ("documents", "document_attempts", "enrichment_metrics"):
            conn.execute(f"DELETE FROM sqlite_sequence WHERE name=?", (table,))
    for path in UPLOAD_DIR.iterdir():
        if path.is_file() or path.is_symlink():
            path.unlink()
        elif path.is_dir():
            import shutil
            shutil.rmtree(path)
    for key in list(st.session_state.keys()):
        if key.startswith(("enrichment_", "snapshot_", "overview_", "upload_", "workspace_")):
            del st.session_state[key]


def load_docs():
    with db() as conn:
        return pd.read_sql_query("SELECT * FROM documents ORDER BY id DESC", conn)


def load_batches():
    with db() as conn:
        return pd.read_sql_query("SELECT * FROM batches ORDER BY created_at DESC", conn)



def make_batch(files, company, batch_name, ticker="", progress_callback=None):
    batch_id = "B-" + datetime.now().strftime("%y%m%d-%H%M%S")
    with db() as conn:
        conn.execute(
            "INSERT INTO batches(batch_id,batch_name,company,created_at,document_count) VALUES(?,?,?,?,?)",
            (batch_id, batch_name, company, datetime.now().isoformat(timespec="seconds"), 0),
        )
    outcomes = []
    total = len(files)
    for index, file in enumerate(files, start=1):
        result = process_file(file, company, batch_id, ticker)
        outcomes.append((file.name, result))
        if progress_callback:
            progress_callback(index, total, file.name, result)
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM documents WHERE batch_id=?", (batch_id,)).fetchone()[0]
        conn.execute("UPDATE batches SET document_count=? WHERE batch_id=?", (count, batch_id))
    return batch_id, outcomes


# ============================================================
# UI
# ============================================================

st.sidebar.title("📊 DocQuality 360")
st.sidebar.caption("Document Quality & Intelligence Observability")
workspace_pages = [
    "Overview", "Company Snapshot", "Upload Documents", "Extraction Analytics", "Metadata & Enrichment",
    "Enrichment Centre", "Validation & Exceptions", "Company Comparison", "Document Explorer",
]
# Keep the selected workspace page in session state across every widget rerun.
if "workspace_page" not in st.session_state:
    st.session_state["workspace_page"] = "Overview"
navigation_target = st.session_state.pop("workspace_navigation_target", None)
if navigation_target in workspace_pages:
    st.session_state["workspace_page"] = navigation_target
page = st.sidebar.radio("Workspace", workspace_pages, key="workspace_page")
# Clear the one-time reset confirmation after the user navigates to another page.
if st.session_state.get("reset_all_data_done") and page != st.session_state.get("reset_completed_page", page):
    st.session_state.pop("reset_all_data_done", None)
    st.session_state.pop("reset_completed_page", None)
st.sidebar.divider()
st.sidebar.caption("POC · Rule-based baseline scoring")
with st.sidebar.expander("⚠️ Reset workspace data"):
    st.warning("Permanently deletes all uploaded PDFs, document records, processing attempts, batches, enrichment runs, extracted metrics, URL history and custom metric definitions from this local workspace.")
    reset_confirmation = st.text_input("Type RESET ALL DATA to confirm", key="reset_all_data_confirmation")
    if st.session_state.get("reset_all_data_done"):
        st.success("Workspace data has been cleared. The application and company configuration remain available.")
    if st.button("Delete all workspace data", type="primary", disabled=(reset_confirmation != "RESET ALL DATA" or st.session_state.get("reset_all_data_done", False)), use_container_width=True):
        reset_all_workspace_data()
        st.session_state["reset_all_data_done"] = True
        st.session_state["reset_completed_page"] = page
        st.rerun()

st.title("DocQuality 360")
st.caption("Measure the quality and readiness of document collections.")
if page != "Overview":
    if st.button("← Back to Overview", key="back_to_overview_global"):
        st.session_state["workspace_navigation_target"] = "Overview"
        st.rerun()

df = load_docs()

if page == "Overview":
    st.header("Company intelligence quality pipeline")
    st.caption("See how source documents become structured, normalized and decision-ready company information.")

    st.subheader("Get started")
    st.caption("A simple workflow for first-time users: upload source reports, enrich them, then review validation when that capability is released.")
    start_cols = st.columns(4)
    with start_cols[0]:
        st.markdown("**1 · Upload reports**")
        st.caption("Add company PDFs to your collection.")
        if st.button("📄 Upload documents", use_container_width=True):
            st.session_state["workspace_navigation_target"] = "Upload Documents"
            st.rerun()
    with start_cols[1]:
        st.markdown("**2 · Enrich information**")
        st.caption("Capture financial metric candidates from PDFs and matching URLs.")
        if st.button("✨ Enrich reports", use_container_width=True):
            st.session_state["workspace_navigation_target"] = "Enrichment Centre"
            st.rerun()
    with start_cols[2]:
        st.markdown("**3 · Company snapshot**")
        st.caption("Review financial metrics, trends and the rule-based company assessment.")
        if st.button("📈 Company snapshot", use_container_width=True):
            st.session_state["workspace_navigation_target"] = "Company Snapshot"
            st.rerun()
    with start_cols[3]:
        st.markdown("**4 · Validate quality**")
        st.caption("Review consistency and provenance checks. This module is planned.")
        st.button("🔒 Validate · WIP", disabled=True, use_container_width=True)
        st.caption("Read-only preview · coming soon")

    # Dashboard styling
    st.markdown("""
    <style>
    .dq-stage {border:1px solid #dbe4f0;border-radius:13px;padding:13px 14px;background:linear-gradient(145deg,#ffffff,#f5f8ff);min-height:118px}
    .dq-stage small {color:#526783 !important;font-weight:650;letter-spacing:.03em}
    .dq-stage h3 {margin:.25rem 0 .15rem 0;font-size:1.15rem;color:#17243A !important;font-weight:750}
    .dq-stage p {color:#526783 !important;font-size:.82rem;margin:0}
    .dq-score {border:1px solid #dbe4f0;border-radius:14px;padding:14px;background:#fff;min-height:132px}
    .dq-score .label {font-size:.86rem;color:#475569;font-weight:700}
    .dq-score .score {font-size:2rem;line-height:1.25;font-weight:800;color:#0f172a}
    .dq-score .hint {font-size:.78rem;color:#64748b}
    .dq-muted {color:#64748b;font-size:.82rem}
    </style>
    """, unsafe_allow_html=True)

    # Scope selector
    companies = ["All companies"] + sorted(df["company"].dropna().unique().tolist()) if not df.empty else ["All companies"]
    selected_company = st.selectbox("Company collection", companies, key="overview_company")
    overview_df = df if selected_company == "All companies" else df[df["company"] == selected_company]
    if not overview_df.empty:
        periods = ["All reporting periods"] + sorted([p for p in overview_df["period"].dropna().unique().tolist() if p and p != "Not detected"])
    else:
        periods = ["All reporting periods"]
    selected_period = st.selectbox("Reporting period", periods, key="overview_period")
    if selected_period != "All reporting periods":
        overview_df = overview_df[overview_df["period"] == selected_period]

    # Pipeline strip
    pipe = st.columns([1, .12, 1, .12, 1, .12, 1])
    pipeline = [
        ("01 · DOCUMENT INTAKE","Original PDFs","Financials · presentations · transcripts"),
        ("02 · EXTRACTION","V1 · Capture","Text · pages · key metric candidates"),
        ("03 · ENRICHMENT","V2 · Normalize","Currency · units · periods · entities"),
        ("04 · VALIDATION","V3 · Quality","Completeness · consistency · provenance"),
    ]
    for idx, (label, title, desc) in enumerate(pipeline):
        with pipe[idx*2]:
            st.markdown(f'<div class="dq-stage"><small>{label}</small><h3>{title}</h3><p>{desc}</p></div>', unsafe_allow_html=True)
        if idx < 3:
            with pipe[idx*2+1]:
                st.markdown("<div style='text-align:center;padding-top:36px;color:#64748b;font-size:1.4rem'>→</div>", unsafe_allow_html=True)

    st.markdown("")
    total = len(overview_df)
    if total:
        upload_score = pd.to_numeric(overview_df["quality_score"], errors="coerce").dropna().mean()
        chars = pd.to_numeric(overview_df["characters"], errors="coerce").fillna(0)
        pages = pd.to_numeric(overview_df["pages"], errors="coerce").fillna(0).clip(lower=1)
        chars_per_page = chars / pages
        # Transparent extraction proxy: text availability/density plus basic financial-field capture.
        text_signal = (chars_per_page.clip(0, 1800) / 1800) * 60
        revenue_found = overview_df["revenue"].fillna("").str.lower().ne("not detected").astype(int)
        pat_found = overview_df["pat"].fillna("").str.lower().ne("not detected").astype(int)
        extraction_proxy = (text_signal.mean() + revenue_found.mean()*20 + pat_found.mean()*20)
        extraction_proxy = max(0, min(100, extraction_proxy))
        upload_score = float(upload_score) if pd.notna(upload_score) else None
    else:
        upload_score = None
        extraction_proxy = None

    with db() as conn:
        enrichment_view = pd.read_sql_query(
            "SELECT DISTINCT company, reporting_period, metric FROM enrichment_metrics",
            conn,
        )
    metric_catalogue_size = max(len(all_metric_rules()), 1)
    if not enrichment_view.empty:
        enrichment_view = enrichment_view[enrichment_view["company"].isin(overview_df["company"].unique())]
        if selected_period != "All reporting periods":
            enrichment_view = enrichment_view[enrichment_view["reporting_period"] == selected_period]

    # Do not show a misleading portfolio score when some companies have no enrichment.
    # For a single company, show its own metric coverage. For All companies, require
    # every company in the current dashboard scope to have at least one saved metric.
    scope_companies = sorted({
        company for company in overview_df["company"].dropna().unique().tolist()
        if company not in ("Needs company assignment", "Auto-detect")
    }) if not overview_df.empty else []
    company_metric_counts = (
        enrichment_view.groupby("company")["metric"].nunique().to_dict()
        if not enrichment_view.empty else {}
    )
    enriched_scope_companies = [c for c in scope_companies if company_metric_counts.get(c, 0) > 0]
    all_scope_companies_enriched = bool(scope_companies) and len(enriched_scope_companies) == len(scope_companies)
    if selected_company == "All companies":
        if all_scope_companies_enriched:
            company_coverage = [min(100, round(company_metric_counts[c] / metric_catalogue_size * 100)) for c in scope_companies]
            enrichment_score = round(sum(company_coverage) / len(company_coverage))
            average_metrics = sum(company_metric_counts[c] for c in scope_companies) / len(scope_companies)
            enrichment_foot = f"Average {average_metrics:.1f} of {metric_catalogue_size} tracked metric types captured per company across {len(scope_companies)} companies. Measures coverage, not accuracy."
            enrichment_hint = "Average share of tracked metrics captured per company"
        else:
            enrichment_score = None
            enrichment_foot = f"{len(enriched_scope_companies)} of {len(scope_companies)} companies enriched · portfolio score shown when all are enriched"
            enrichment_hint = "Complete enrichment for every company to see portfolio score"
    else:
        selected_count = company_metric_counts.get(selected_company, 0)
        enrichment_score = min(100, round(selected_count / metric_catalogue_size * 100)) if selected_count else None
        enrichment_hint = "Tracked metric coverage for selected company"
        enrichment_foot = f"{selected_count} of {metric_catalogue_size} metric types captured · coverage, not accuracy" if selected_count else "No saved enrichment metrics for this company"

    # Stage diagnostics remain independent. The cumulative score adds earned
    # points from each completed stage instead of comparing unlike scores.
    stage_weights = {"Upload": 25.0, "Extraction": 25.0, "Enrichment": 25.0, "Validation": 25.0}
    stage_values = {
        "Upload": float(upload_score) if upload_score is not None else None,
        "Extraction": float(extraction_proxy) if extraction_proxy is not None else None,
        "Enrichment": float(enrichment_score) if enrichment_score is not None else None,
        "Validation": None,  # Validation rules are not implemented yet.
    }
    stage_descriptions = {
        "Upload": "Document readability & completeness",
        "Extraction": "Text availability + Revenue/PAT capture proxy",
        "Enrichment": enrichment_foot,
        "Validation": "WIP · consistency and provenance rules planned",
    }
    stage_labels = ["Upload", "Extraction", "Enrichment", "Validation"]
    cumulative_rows = []
    cumulative_points = 0.0
    cumulative_possible = 0.0
    for stage in stage_labels:
        value = stage_values[stage]
        if value is not None:
            cumulative_points += stage_weights[stage] * max(0.0, min(100.0, value)) / 100.0
            cumulative_possible += stage_weights[stage]
        cumulative_rows.append({
            "Stage": stage,
            "Cumulative points earned": round(cumulative_points, 1),
            "Stage diagnostic": value,
            "Stage weight": stage_weights[stage],
        })
    cumulative_readiness = round(cumulative_points)
    readiness_ceiling = round(cumulative_possible)

    st.metric(
        "Cumulative pipeline readiness",
        f"{cumulative_readiness}/100",
        help=f"{readiness_ceiling}/100 points are currently measurable. Validation is not yet implemented."
    )
    st.caption("This is the sum of weighted points earned at each completed stage. The four cards below are individual stage diagnostics, not additional cumulative scores.")
    score_cols = st.columns(4)
    score_cards = [
        ("Upload score", f"{upload_score:.0f}/100" if upload_score is not None else "—", "Stage diagnostic", "Document readability & completeness"),
        ("Extraction score", f"{extraction_proxy:.0f}/100" if extraction_proxy is not None else "—", "Stage diagnostic", "Prototype proxy, not verified extraction accuracy"),
        ("Enrichment score", f"{enrichment_score}/100" if enrichment_score is not None else "N/A", enrichment_hint, enrichment_foot),
        ("Validation score", "WIP", "Stage diagnostic", "Consistency & provenance checks planned"),
    ]
    for col, (label, value, hint, foot) in zip(score_cols, score_cards):
        with col:
            st.markdown(f'<div class="dq-score"><div class="label">{label}</div><div class="score" style="font-size:1.55rem">{value}</div><div class="hint">{hint}</div><div class="dq-muted">{foot}</div></div>', unsafe_allow_html=True)

    st.markdown("")
    chart_col, metrics_col = st.columns([2.15,1])
    with chart_col:
        st.subheader("Cumulative pipeline readiness")
        available_stages = [row for row in cumulative_rows if stage_values[row["Stage"]] is not None]
        if available_stages:
            stage_chart = pd.DataFrame(available_stages)
            stage_chart["Checkpoint"] = stage_chart["Stage"].map({
                "Upload": "After upload",
                "Extraction": "After extraction",
                "Enrichment": "After enrichment",
                "Validation": "After validation",
            })
            # Use the same whole-number rounding as the headline KPI so the
            # final chart label and displayed cumulative score always agree.
            stage_chart["Cumulative points earned"] = stage_chart["Cumulative points earned"].round().astype(int)
            fig = px.line(
                stage_chart, x="Checkpoint", y="Cumulative points earned",
                markers=True, range_y=[0,100], text="Cumulative points earned",
            )
            fig.update_traces(line=dict(width=4), marker=dict(size=12), textposition="top center")
            fig.update_layout(height=330, margin=dict(l=15,r=15,t=25,b=65), yaxis_title="Cumulative points / 100", xaxis_title="", showlegend=False)
            st.plotly_chart(fig, use_container_width=True)
            st.caption(
                "Each completed stage contributes up to 25 points. Earlier earned points are carried forward; "
                "new stages add their own contribution. Stage diagnostic scores remain visible separately. "
                "Validation contributes no points until validation rules are implemented."
            )
        else:
            st.info("Upload company documents to start measuring cumulative pipeline readiness.")

    with metrics_col:
        st.subheader("Collection snapshot")
        st.metric("Documents in view", total)
        st.metric("Companies represented", overview_df["company"].nunique() if total else 0)
        if total:
            revenue_n = int(overview_df["revenue"].fillna("").str.lower().ne("not detected").sum())
            pat_n = int(overview_df["pat"].fillna("").str.lower().ne("not detected").sum())
            st.metric("Revenue candidates", f"{revenue_n}/{total}")
            st.metric("PAT candidates", f"{pat_n}/{total}")
        else:
            st.metric("Revenue candidates", "—")
            st.metric("PAT candidates", "—")

    st.divider()
    left, middle, right = st.columns([1.15,1,1.35])
    with left:
        st.subheader("Tracked metrics for company analysis")
        metrics_catalogue = pd.DataFrame([
            ("Revenue", "₹ crore", "Core"),
            ("Revenue growth", "% YoY / QoQ", "Core"),
            ("EBITDA", "₹ crore", "Core"),
            ("EBITDA margin", "%", "Core"),
            ("Profit after tax (PAT)", "₹ crore", "Core"),
            ("PAT margin", "%", "Core"),
            ("EPS (basic / diluted)", "₹ per share", "Core"),
            ("Gross margin", "%", "Useful"),
            ("Net debt / (cash)", "₹ crore", "Useful"),
            ("Operating cash flow", "₹ crore", "Useful"),
            ("Capital expenditure", "₹ crore", "Useful"),
            ("R&D expenditure", "₹ crore", "Useful"),
        ], columns=["Metric","Canonical unit","Priority"])
        st.dataframe(metrics_catalogue, use_container_width=True, hide_index=True, height=340)
        st.caption("Initial metric catalogue for listed-company analysis. We can extend it for broker estimates, valuation and peer comparisons.")

    with middle:
        st.subheader("Company-wise document quality")
        if total:
            company_view = overview_df.groupby("company", as_index=False).agg(
                documents=("id","count"), average_score=("quality_score","mean")
            ).sort_values("average_score", ascending=False)
            company_view["average_score"] = company_view["average_score"].round(1)

            # Enrichment status is based on saved metric records, not merely uploaded documents.
            with db() as conn:
                enrichment_status = pd.read_sql_query("""
                    SELECT company,
                           COUNT(DISTINCT run_id) AS enrichment_runs,
                           COUNT(*) AS metrics_captured,
                           MAX(created_at) AS last_enriched
                    FROM enrichment_metrics
                    GROUP BY company
                """, conn)
            if not enrichment_status.empty:
                company_view = company_view.merge(enrichment_status, on="company", how="left")
            else:
                company_view["enrichment_runs"] = 0
                company_view["metrics_captured"] = 0
                company_view["last_enriched"] = None
            with db() as conn:
                confidence_rows = pd.read_sql_query("SELECT company, evidence, normalized_unit, normalized_value, reporting_period FROM enrichment_metrics", conn)
            if not confidence_rows.empty:
                confidence_rows["confidence_score"] = confidence_rows.apply(metric_confidence_score, axis=1)
                confidence_summary = confidence_rows.groupby("company", as_index=False).agg(
                    average_confidence=("confidence_score", "mean"),
                    low_confidence_candidates=("confidence_score", lambda x: int((x < 60).sum())),
                )
                company_view = company_view.merge(confidence_summary, on="company", how="left")
            else:
                company_view["average_confidence"] = None
                company_view["low_confidence_candidates"] = 0
            company_view["average_confidence"] = pd.to_numeric(company_view["average_confidence"], errors="coerce").round(0)
            company_view["low_confidence_candidates"] = company_view["low_confidence_candidates"].fillna(0).astype(int)
            company_view["confidence score"] = company_view["average_confidence"].apply(lambda x: f"{int(x)}/100" if pd.notna(x) else "N/A")
            company_view["low-confidence candidates"] = company_view["low_confidence_candidates"]
            company_view["enrichment_runs"] = company_view["enrichment_runs"].fillna(0).astype(int)
            company_view["metrics_captured"] = company_view["metrics_captured"].fillna(0).astype(int)
            company_view["enrichment_status"] = company_view.apply(
                lambda row: "Enriched" if row["metrics_captured"] > 0 else
                ("Not applicable" if row["company"] == "Needs company assignment" else "Not enriched"),
                axis=1,
            )
            company_view = company_view.rename(columns={
                "average_score": "average_score",
                "metrics_captured": "metrics captured",
                "enrichment_runs": "enrichment runs",
                "last_enriched": "last enriched",
                "enrichment_status": "enrichment status",
            })
            st.dataframe(company_view, use_container_width=True, hide_index=True, height=340)
        else:
            st.info("Company scorecards will appear after uploads.")

    with right:
        st.subheader("Recent documents")
        if total:
            recent_cols = [c for c in ["filename","company","doc_type","period","quality_score","quality_bucket"] if c in overview_df.columns]
            st.dataframe(overview_df[recent_cols].head(8), use_container_width=True, hide_index=True, height=340)
        else:
            st.info("Your recent PDFs will appear here after upload.")

    with st.expander("Metric normalization policy · how values will become comparable"):
        st.markdown("""
        - **Currency:** retain reported currency and convert to a common reporting currency (initially INR) using a dated FX rate; never overwrite the source value.
        - **Scale:** normalize lakh, crore, thousand, million and billion into canonical units.
        - **Period:** retain fiscal period, duration (quarter / half-year / full-year) and as-of date.
        - **Per-share values:** preserve currency and share basis; do not scale EPS as a company-level amount.
        - **Provenance:** store source document, page, reported label, original value, normalized value and extraction confidence.
        - **Comparability:** distinguish reported actuals, management guidance, broker estimates and consensus; never mix them silently.
        """)

    with st.expander("Platform architecture · V1 extraction → V2 enrichment → V3 validation"):
        st.markdown("""
        **V1 · Extraction:** read PDF text, detect tables / scanned pages, capture candidate financial values and retain page references.

        **V2 · Enrichment:** resolve company and metric aliases, map values to canonical metrics, normalize currency / scale / units, and attach reporting-period context.

        **V3 · Validation:** check required-field coverage, period alignment, arithmetic relationships, cross-document consistency and source traceability.

        These are target capabilities. The current POC only provides baseline PDF text extraction and heuristic document scoring.
        """)


elif page == "Company Snapshot":
    st.header("Company Snapshot")
    st.caption("A business-friendly view of reviewed financial information. Unreviewed parser candidates are kept separate and never drive the company assessment.")
    companies = sorted([c for c in df["company"].dropna().unique().tolist() if c not in ("Auto-detect", "Needs company assignment")]) if not df.empty else []
    with db() as conn:
        enriched_companies = pd.read_sql_query("SELECT DISTINCT company FROM enrichment_metrics ORDER BY company", conn)
    companies = sorted(set(companies + enriched_companies["company"].dropna().tolist()))
    if not companies:
        st.info("No company data is available yet. Upload documents and run enrichment first.")
    else:
        selected_snapshot_company = st.selectbox("Company", companies, key="snapshot_company")
        with db() as conn:
            snapshot_all = pd.read_sql_query("SELECT * FROM enrichment_metrics WHERE company=? ORDER BY created_at DESC, id DESC", conn, params=(selected_snapshot_company,))
        company_docs = df[df["company"] == selected_snapshot_company].copy() if not df.empty else pd.DataFrame()
        doc_periods = company_docs["period"].dropna().astype(str).tolist() if not company_docs.empty else []
        enrichment_periods = snapshot_all["reporting_period"].dropna().astype(str).tolist() if not snapshot_all.empty else []
        available_periods = sorted({p for p in doc_periods + enrichment_periods if p and p != "Not detected"}, reverse=True)
        period_options = ["All periods"] + available_periods
        snapshot_period = st.selectbox("Reporting period (optional)", period_options, key="snapshot_period")
        snapshot = snapshot_all if snapshot_period == "All periods" else snapshot_all[snapshot_all["reporting_period"] == snapshot_period]
        docs_view = company_docs if snapshot_period == "All periods" else company_docs[company_docs["period"].astype(str) == snapshot_period]

        # Always render the uploaded source layer independently of enrichment.
        st.subheader("Uploaded source documents")
        if docs_view.empty:
            st.info("No uploaded documents are tagged to this reporting period. Check the document period in Document Explorer.")
        else:
            source_cols = [c for c in [
                "filename", "period", "doc_type", "revenue", "pat",
                "extraction_status", "quality_bucket", "processed_at"
            ] if c in docs_view.columns]
            source_view = docs_view[source_cols].copy().rename(columns={
                "filename": "Source document",
                "period": "Reporting period",
                "doc_type": "Document type",
                "revenue": "Revenue captured at upload",
                "pat": "PAT captured at upload",
                "extraction_status": "Extraction status",
                "quality_bucket": "Document quality",
                "processed_at": "Uploaded / processed",
            })
            st.dataframe(source_view, use_container_width=True, hide_index=True)
            st.caption("These are original upload-stage results. They remain visible whether enrichment finds additional metrics or not.")

        def _snapshot_period_key(value):
            match = re.search(r"FY\s*(\d{2,4})\s*[- ]?\s*Q([1-4])|Q([1-4])\s*[- ]?\s*FY\s*(\d{2,4})", str(value), re.I)
            if not match:
                return None
            if match.group(1):
                fy, quarter = int(match.group(1)), int(match.group(2))
            else:
                quarter, fy = int(match.group(3)), int(match.group(4))
            return (fy if fy >= 100 else 2000 + fy, quarter)

        preliminary_score = None
        st.subheader("Initial Financial Health Score")
        st.caption("Calculated automatically from Revenue and PAT values captured during upload. Enrichment adds more reviewed metrics and can refine this same assessment.")
        if not company_docs.empty or not snapshot_all.empty:
            upload_rows = []
            for _, doc in company_docs.iterrows():
                period_text = str(doc.get("period") or "Not detected")
                period_key = _snapshot_period_key(period_text)
                if period_key is None:
                    continue
                for metric_name, field_name in (("Revenue", "revenue"), ("Profit after tax (PAT)", "pat")):
                    raw_value = doc.get(field_name)
                    if pd.notna(raw_value) and str(raw_value).strip() not in ("", "Not detected", "None"):
                        number = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(raw_value))
                        if number:
                            upload_rows.append({
                                "Metric": metric_name,
                                "Extracted value": str(raw_value),
                                "Period": period_text,
                                "_period_key": period_key,
                                "_numeric": float(number.group(0).replace(",", "")),
                                "_doc_id": int(doc.get("id", 0) or 0),
                                "Source document": str(doc.get("filename") or ""),
                            })

            # Deep Search/enrichment values supplement upload-stage extraction.
            # Pending candidates inform this provisional score only; the updated score
            # below remains restricted to Reviewed/Validated records.
            if not snapshot_all.empty:
                for _, metric_row in snapshot_all.iterrows():
                    metric_name = canonical_financial_metric(metric_row.get("metric"))
                    if metric_name not in ("Revenue", "Profit after tax (PAT)"):
                        continue
                    period_text = str(metric_row.get("reporting_period") or "")
                    period_key = _snapshot_period_key(period_text)
                    numeric_value = pd.to_numeric(metric_row.get("normalized_value"), errors="coerce")
                    if period_key is None or pd.isna(numeric_value):
                        continue
                    upload_rows.append({
                        "Metric": metric_name,
                        "Extracted value": str(metric_row.get("reported_value") or numeric_value),
                        "Period": period_text,
                        "_period_key": period_key,
                        "_numeric": float(numeric_value),
                        "_doc_id": 1000000000 + int(metric_row.get("id", 0) or 0),
                        "Source document": str(metric_row.get("source_name") or "Enrichment source"),
                        "_review_status": str(metric_row.get("review_status") or "Pending review"),
                    })

            if upload_rows:
                upload_df = pd.DataFrame(upload_rows)
                upload_df = upload_df.sort_values("_doc_id").drop_duplicates(subset=["Metric", "_period_key"], keep="last")
                display_upload = upload_df if snapshot_period == "All periods" else upload_df[upload_df["_period_key"] == _snapshot_period_key(snapshot_period)]
                if not display_upload.empty:
                    st.dataframe(display_upload[["Metric", "Extracted value", "Period", "Source document"]], use_container_width=True, hide_index=True)

                target_key = _snapshot_period_key(snapshot_period) if snapshot_period != "All periods" else (max(upload_df["_period_key"].tolist()) if not upload_df.empty else None)
                comparisons = []
                if target_key is not None:
                    for metric_name in ("Revenue", "Profit after tax (PAT)"):
                        metric_rows = upload_df[upload_df["Metric"] == metric_name].sort_values("_doc_id").drop_duplicates(subset=["_period_key"], keep="last")
                        values = {row["_period_key"]: row["_numeric"] for _, row in metric_rows.iterrows()}
                        current = values.get(target_key)
                        if current is None:
                            continue
                        prev_q = (target_key[0] - 1, 4) if target_key[1] == 1 else (target_key[0], target_key[1] - 1)
                        prev_y = (target_key[0] - 1, target_key[1])
                        for label, prior_key in (("QoQ", prev_q), ("YoY", prev_y)):
                            prior = values.get(prior_key)
                            if prior is None or prior == 0:
                                continue
                            change = (current - prior) / abs(prior) * 100
                            # Directional trend score; flat within 5% is neutral.
                            score = 50 if abs(change) <= 5 else (100 if change > 0 else 0)
                            comparisons.append({"Metric": metric_name, "Comparison": label, "Change": f"{change:+.1f}%", "_score": score})

                if comparisons:
                    preliminary_score = sum(row["_score"] for row in comparisons) / len(comparisons)
                    initial_label = "Strong financial health" if preliminary_score >= 80 else "Good financial health · some watchpoints" if preliminary_score >= 65 else "Average / mixed financial health" if preliminary_score >= 40 else "Weak financial health"
                    st.metric("Initial Financial Health Score", f"{preliminary_score:.0f}/100", delta=initial_label)
                    pending_used = upload_df.get("_review_status", pd.Series(dtype=str)).astype(str).str.contains("Pending", case=False).any()
                    score_basis = "includes pending Deep Search candidates; provisional until reviewed" if pending_used else "based on upload-stage and reviewed enrichment values"
                    st.caption(f"Based on {len(comparisons)} available Revenue/PAT comparisons for {snapshot_period if snapshot_period != 'All periods' else 'the latest available quarter'}; {score_basis}.")
                    st.dataframe(pd.DataFrame(comparisons)[["Metric", "Comparison", "Change"]], use_container_width=True, hide_index=True)
                else:
                    st.info("Not enough trend data available to calculate an initial Financial Health Score. A previous quarter or comparable prior-year quarter is required.")
            else:
                st.info("Documents are available, but upload-stage extraction did not capture usable Revenue or PAT values.")
        else:
            st.info("No uploaded documents are available for this company yet.")

        st.divider()
        st.subheader("Enriched and reviewed financial information")
        if snapshot.empty:
            if snapshot_all.empty:
                st.info("No enrichment observations are saved for this company yet. This does not affect the uploaded source documents shown above.")
            else:
                other_periods = sorted(snapshot_all["reporting_period"].dropna().astype(str).unique().tolist())
                st.info(
                    f"No enrichment observations match {snapshot_period}. "
                    f"There are {len(snapshot_all)} enrichment record(s) for this company in other or differently labelled periods: "
                    + (", ".join(other_periods) if other_periods else "period not identified")
                    + ". Original upload-stage data remains available above."
                )
                st.caption("Check the reporting-period labels and review status in the Enrichment Centre. A period mismatch does not remove the uploaded document data.")
        else:
            status = snapshot["review_status"].fillna("Pending review")
            reviewed = snapshot[status.isin(["Reviewed", "Validated"])].copy()
            pending = snapshot[~status.isin(["Reviewed", "Validated", "Rejected"])].copy()
            rejected = snapshot[status == "Rejected"].copy()

            st.subheader("Financial highlights")
            st.caption("Latest available values are shown even while pending review. Pending values are provisional and must not be treated as verified.")
            highlight_names = ["Revenue", "EBITDA", "EBITDA margin", "Profit after tax (PAT)", "EPS"]
            highlight_cols = st.columns(5)
            for col, metric_name in zip(highlight_cols, highlight_names):
                subset = snapshot[snapshot["metric"].apply(canonical_financial_metric) == metric_name].copy()
                with col:
                    st.markdown(f"**{metric_name}**")
                    if subset.empty:
                        st.markdown("—")
                        st.caption("No candidate found")
                    else:
                        subset["_period_key"] = subset["reporting_period"].apply(_snapshot_period_key)
                        if snapshot_period != "All periods":
                            requested_key = _snapshot_period_key(snapshot_period)
                            if requested_key is not None:
                                subset = subset[subset["_period_key"] == requested_key]
                        subset = subset.sort_values(["created_at", "id"], ascending=[False, False])
                        record = subset.iloc[0] if not subset.empty else None
                        if record is None:
                            st.markdown("—")
                            st.caption("No candidate for selected period")
                        else:
                            value = pd.to_numeric(pd.Series([record.get("normalized_value")]), errors="coerce").iloc[0]
                            unit = str(record.get("normalized_unit") or "").strip()
                            if unit.lower() in ("", "reported unit", "none", "nan"):
                                unit = str(record.get("currency") or "").strip()
                            if pd.notna(value):
                                st.markdown(f"**{value:,.4g} {unit}**".rstrip())
                            else:
                                st.markdown(f"**{record.get('reported_value') or '—'}**")
                            status_label = str(record.get("review_status") or "Pending review")
                            st.caption(f"{record.get('reporting_period') or 'Period unknown'} · {status_label}")

            st.subheader("Financial performance")
            if reviewed.empty:
                st.info("No values have been reviewed yet. Review candidates below before using them in the snapshot.")
            else:
                friendly = reviewed.drop_duplicates(subset=["metric","reporting_period"], keep="first").copy()
                friendly["Metric"] = friendly["metric"]
                friendly["Reported value"] = friendly.apply(lambda r: (f"{r['normalized_value']:g} {r['normalized_unit']}" if pd.notna(r["normalized_value"]) else str(r["reported_value"])), axis=1)
                friendly["Period"] = friendly["reporting_period"].replace({"Not detected":"Period not identified"})
                friendly["Source"] = friendly["source_name"]
                friendly["Review status"] = friendly["review_status"]
                friendly["Confidence score"] = friendly.apply(metric_confidence_score, axis=1).astype(int).astype(str) + "/100"
                st.dataframe(friendly[["Metric","Reported value","Period","Source","Review status","Confidence score"]], use_container_width=True, hide_index=True)
                with st.expander("Historical performance"):
                    st.dataframe(friendly[["Metric","Reported value","Period","Source"]], use_container_width=True, hide_index=True)

            st.divider()
            st.subheader("Financial data review")
            st.caption("Review available financial values and confidence. Missing units or periods are omitted; no source value is verified automatically.")
            review_rows = snapshot.copy()
            review_rows["Review status"] = review_rows["review_status"].fillna("Pending review")
            review_rows["Confidence score"] = review_rows.apply(metric_confidence_score, axis=1).astype(int).astype(str) + "/100"
            review_rows["Financial metric"] = review_rows["metric"]
            review_rows["Original reported value"] = review_rows["reported_value"].fillna("").astype(str)
            review_rows["Normalised value"] = review_rows.apply(
                lambda r: f"{float(r['normalized_value']):,.4g}" if pd.notna(pd.to_numeric(r["normalized_value"], errors="coerce")) else "",
                axis=1
            )
            review_rows["Unit / scale"] = review_rows.apply(
                lambda r: str(r.get("normalized_unit") or r.get("currency") or "Not identified"),
                axis=1
            )
            review_rows["Available value"] = review_rows.apply(
                lambda r: (f"{r['Normalised value']} {r['Unit / scale']}" if r["Normalised value"] else r["Original reported value"]),
                axis=1
            )
            review_rows["Validation flag"] = review_rows.apply(
                lambda r: "Check: value resembles a year" if (
                    pd.notna(pd.to_numeric(r.get("normalized_value"), errors="coerce"))
                    and 1900 <= float(r["normalized_value"]) <= 2100
                    and canonical_financial_metric(r["metric"]) in ("Revenue", "EBITDA", "Profit after tax (PAT)", "Operating cash flow", "Net debt")
                ) else ("Unit missing — verify source" if str(r.get("normalized_unit") or "").lower() in ("", "reported unit", "none", "nan") else ""),
                axis=1
            )
            review_rows["Reporting period"] = review_rows["reporting_period"].apply(lambda v: "" if pd.isna(v) or str(v).strip().lower() in ("", "not detected") else str(v))
            review_rows["Source"] = review_rows["source_name"]
            review_rows["Source type"] = review_rows["source_type"].apply(lambda v: "External URL · unverified" if v == "User URL" else "Uploaded document")
            st.dataframe(review_rows[["Financial metric","Original reported value","Normalised value","Unit / scale","Validation flag","Reporting period","Source","Source type","Confidence score","Review status"]], use_container_width=True, hide_index=True)
            st.caption("Confidence measures evidence completeness, not the probability that a value is correct. External URL content remains unverified until checked.")
            pending_ids = pending["id"].astype(int).tolist()
            if pending_ids:
                selected_id = st.selectbox("Choose a candidate to review", pending_ids, format_func=lambda x: f"{pending.loc[pending['id']==x,'metric'].iloc[0]} · {pending.loc[pending['id']==x,'reported_value'].iloc[0]}", key="snapshot_review_candidate")
                candidate = pending[pending["id"] == selected_id].iloc[0]
                st.write(f"**{candidate['metric']}** · **{candidate['reported_value']}**")
                st.caption(f"Review status: {candidate.get('review_status') or 'Pending review'} · Confidence is already shown in the financial metrics table.")
                if candidate["source_type"] == "User URL":
                    st.warning("External URL: publisher credibility, article accuracy and reported figures have not been independently verified. Check the original source before accepting this value.")
                    if candidate.get("source_url"): st.markdown(f"[Open original URL]({candidate['source_url']})")
                else:
                    st.caption(f"Source document: {candidate['source_name']}")
                c1,c2,c3 = st.columns(3)
                with c1:
                    if st.button("Mark reviewed", key="accept_metric_candidate"):
                        with db() as conn: conn.execute("UPDATE enrichment_metrics SET review_status='Reviewed', classification='User reviewed' WHERE id=?", (int(selected_id),))
                        st.rerun()
                with c2:
                    if st.button("Validate", key="validate_metric_candidate"):
                        with db() as conn: conn.execute("UPDATE enrichment_metrics SET review_status='Validated', classification='User validated' WHERE id=?", (int(selected_id),))
                        st.rerun()
                with c3:
                    if st.button("Reject", key="reject_metric_candidate"):
                        with db() as conn: conn.execute("UPDATE enrichment_metrics SET review_status='Rejected', classification='Rejected candidate' WHERE id=?", (int(selected_id),))
                        st.rerun()
            else:
                st.success("No pending candidates for this selection.")

            st.divider()
            st.subheader(f"{selected_snapshot_company} · Current Financial Profile Score")
            st.caption("Assesses the latest reviewed financial-condition metrics. It can be calculated from one reporting period; historical comparisons are not required. Pending candidates are not included.")
            profile_history = snapshot_all[snapshot_all["review_status"].fillna("Pending review").isin(["Reviewed", "Validated"])].copy()
            profile_history["_period_key"] = profile_history["reporting_period"].apply(_snapshot_period_key)
            profile_history["normalized_value"] = pd.to_numeric(profile_history["normalized_value"], errors="coerce")
            profile_history = profile_history.dropna(subset=["_period_key", "normalized_value"])
            profile_target = _snapshot_period_key(snapshot_period) if snapshot_period != "All periods" else (max(profile_history["_period_key"].tolist()) if not profile_history.empty else None)
            if profile_target is not None:
                profile_current = profile_history[profile_history["_period_key"] == profile_target].copy()
            else:
                profile_current = pd.DataFrame()
            profile_current["_canonical_metric"] = profile_current["metric"].apply(canonical_financial_metric) if not profile_current.empty else pd.Series(dtype=str)
            profile_rules = {
                "EBITDA margin": ("Profitability & margins", 30),
                "PAT margin": ("Profitability & margins", 30),
                "Gross margin": ("Profitability & margins", 15),
                "Operating cash flow": ("Cash generation", 15),
                "Net debt": ("Balance sheet", 10),
            }
            profile_scores = {}
            profile_evidence = []
            for metric_name, (dimension, weight) in profile_rules.items():
                metric_rows = profile_current[profile_current["_canonical_metric"] == metric_name]
                if metric_rows.empty:
                    continue
                current_value = float(metric_rows.sort_values(["created_at", "id"]).iloc[-1]["normalized_value"])
                if metric_name == "EBITDA margin":
                    metric_score = 100 if current_value >= 20 else 70 if current_value >= 12 else 40 if current_value >= 6 else 15
                    unit_label = "%"
                elif metric_name == "PAT margin":
                    metric_score = 100 if current_value >= 10 else 70 if current_value >= 5 else 40 if current_value >= 0 else 0
                    unit_label = "%"
                elif metric_name == "Gross margin":
                    metric_score = 100 if current_value >= 40 else 70 if current_value >= 25 else 40 if current_value >= 10 else 15
                    unit_label = "%"
                elif metric_name == "Operating cash flow":
                    metric_score = 100 if current_value > 0 else 0
                    unit_label = str(metric_rows.iloc[-1].get("normalized_unit") or "")
                else:
                    metric_score = 70 if current_value <= 0 else 40
                    unit_label = str(metric_rows.iloc[-1].get("normalized_unit") or "")
                profile_scores.setdefault(dimension, []).append(metric_score)
                profile_evidence.append({"Metric": metric_name, "Current value": f"{current_value:g} {unit_label}".strip(), "Profile score": f"{metric_score}/100"})
            profile_weight = sum({"Profitability & margins": 60, "Cash generation": 15, "Balance sheet": 10}.get(name, 0) for name in profile_scores)
            if profile_evidence and profile_weight >= 15:
                profile_dimension_values = {name: sum(vals) / len(vals) for name, vals in profile_scores.items()}
                profile_score = sum(profile_dimension_values[name] * {"Profitability & margins": 60, "Cash generation": 15, "Balance sheet": 10}[name] for name in profile_dimension_values) / profile_weight
                st.metric("Current Financial Profile Score", f"{profile_score:.0f}/100")
                st.caption(f"Based on {len(profile_evidence)} reviewed current-period metric(s) for FY{profile_target[0] % 100:02d} Q{profile_target[1]}. Coverage: {profile_weight}/85 available profile weight. This is a current-condition indicator, not a growth/trend score.")
                st.dataframe(pd.DataFrame(profile_evidence), use_container_width=True, hide_index=True)
            else:
                pending_profile = snapshot_all[
                    snapshot_all["review_status"].fillna("Pending review").isin(["Pending review", "Pending"])
                    & snapshot_all["metric"].apply(canonical_financial_metric).isin(list(profile_rules.keys()))
                ] if not snapshot_all.empty else pd.DataFrame()
                if not pending_profile.empty:
                    st.info(f"{len(pending_profile)} potentially useful current-profile candidate(s) are awaiting review. Review them to make a current financial profile score available.")
                else:
                    st.info("A current financial profile score needs at least one reviewed margin, operating cash-flow or net-debt observation with a recognised reporting period. Revenue or PAT amounts alone are not enough to judge financial condition.")

            st.divider()
            st.subheader(f"{selected_snapshot_company} · Financial Trend Score")
            st.caption("Uses reviewed or validated enrichment metrics and requires comparable historical periods. This is separate from the Current Financial Profile Score above, which can be calculated from one period.")

            reviewed_history = snapshot_all[snapshot_all["review_status"].fillna("Pending review").isin(["Reviewed", "Validated"])].copy()
            target_period = snapshot_period
            if target_period == "All periods":
                candidates = reviewed_history["reporting_period"].dropna().astype(str).tolist()
                target_period = max(candidates) if candidates else None
            target_key = _snapshot_period_key(target_period) if target_period else None

            if reviewed_history.empty or target_key is None:
                st.info("No reviewed enrichment metrics with a recognised reporting period are available for trend analysis yet. The Current Financial Profile Score above may still be available from a single period.")
            else:
                reviewed_history["_period_key"] = reviewed_history["reporting_period"].apply(_snapshot_period_key)
                reviewed_history["normalized_value"] = pd.to_numeric(reviewed_history["normalized_value"], errors="coerce")
                reviewed_history = reviewed_history.dropna(subset=["_period_key", "normalized_value"])
                reviewed_history = reviewed_history[reviewed_history["_period_key"] <= target_key].copy()
                metric_config = {
                    "Revenue": ("Revenue", 20, True),
                    "EBITDA": ("Profitability & margins", 25, True),
                    "Profit after tax (PAT)": ("Profitability & margins", 25, True),
                    "EBITDA margin": ("Profitability & margins", 25, True),
                    "PAT margin": ("Profitability & margins", 25, True),
                    "Gross margin": ("Profitability & margins", 25, True),
                    "Operating cash flow": ("Operating cash flow", 20, True),
                    "Net debt": ("Net debt trend", 15, False),
                    "EPS": ("EPS trend", 10, True),
                    "R&D expenditure": ("R&D context", 10, None),
                }
                reviewed_history["_canonical_metric"] = reviewed_history["metric"].apply(canonical_financial_metric)
                dimension_scores = {}
                enriched_comparisons = []
                for metric_name, (dimension, weight, positive_direction) in metric_config.items():
                    rows = reviewed_history[reviewed_history["_canonical_metric"] == metric_name].copy()
                    rows = rows.sort_values(["created_at", "id"]).drop_duplicates(subset=["_period_key"], keep="last")
                    values = {row["_period_key"]: row["normalized_value"] for _, row in rows.iterrows()}
                    current = values.get(target_key)
                    if current is None:
                        continue

                    # A financial health assessment combines absolute condition (where
                    # meaningful) with direction of change. It is not just a growth score.
                    level_score = None
                    if metric_name == "EBITDA margin":
                        level_score = 100 if current >= 20 else 70 if current >= 12 else 40 if current >= 6 else 15
                    elif metric_name == "PAT margin":
                        level_score = 100 if current >= 10 else 70 if current >= 5 else 40 if current >= 0 else 0
                    elif metric_name == "Operating cash flow":
                        level_score = 100 if current > 0 else 0
                    elif metric_name == "Net debt":
                        level_score = 70 if current <= 0 else 40
                    if level_score is not None:
                        dimension_scores.setdefault(dimension, []).append(level_score)
                        enriched_comparisons.append({"Metric": metric_name, "Comparison": "Current level", "Change": f"{current:g}", "Trend score": f"{level_score}/100"})

                    prev_q = (target_key[0] - 1, 4) if target_key[1] == 1 else (target_key[0], target_key[1] - 1)
                    prev_y = (target_key[0] - 1, target_key[1])
                    trend_scores = []
                    for label, prior_key in (("QoQ", prev_q), ("YoY", prev_y)):
                        prior = values.get(prior_key)
                        if prior is None or prior == 0:
                            continue
                        change = (current - prior) / abs(prior) * 100
                        if positive_direction is None:
                            score = 50
                        else:
                            score = 50 if abs(change) <= 5 else (100 if (change > 0) == positive_direction else 0)
                        trend_scores.append(score)
                        enriched_comparisons.append({"Metric": metric_name, "Comparison": label, "Change": f"{change:+.1f}%", "Trend score": f"{score}/100"})
                    if trend_scores:
                        dimension_scores.setdefault(dimension, []).append(sum(trend_scores) / len(trend_scores))

                weights = {"Revenue": 20, "Profitability & margins": 25, "Operating cash flow": 20, "Net debt trend": 15, "EPS trend": 10, "R&D context": 10}
                available_weight = sum(weights[name] for name in dimension_scores)
                if available_weight < 40:
                    st.info("Not enough reviewed trend or financial-condition data to calculate an updated Financial Health Score. Review more metrics or add comparable periods. The initial upload-stage score remains available above.")
                else:
                    dimension_values = {name: sum(values) / len(values) for name, values in dimension_scores.items()}
                    updated_score = sum(dimension_values[name] * weights[name] for name in dimension_values) / available_weight
                    updated_label = "Strong financial health" if updated_score >= 80 else "Good financial health · some watchpoints" if updated_score >= 65 else "Average / mixed financial health" if updated_score >= 40 else "Weak financial health"
                    score_delta = f"{updated_score - preliminary_score:+.0f} points vs initial" if preliminary_score is not None else updated_label
                    st.metric("Updated Financial Health Score", f"{updated_score:.0f}/100", delta=score_delta)
                    st.caption(f"Reviewed financial-condition and trend coverage: {available_weight}% of weighted dimensions for {target_period}. Missing dimensions are excluded and available weights are rescaled.")
                    if enriched_comparisons:
                        st.dataframe(pd.DataFrame(enriched_comparisons), use_container_width=True, hide_index=True)
                    st.dataframe(pd.DataFrame([{"Financial health dimension": name, "Score": f"{value:.0f}/100"} for name, value in dimension_values.items()]), use_container_width=True, hide_index=True)
                    st.caption("The score combines trend direction with absolute margin/cash-flow condition where meaningful. It is an experimental analytical indicator, not an investment recommendation. Confirm units and source context.")



elif page == "Upload Documents":
    st.header("Build a document collection")
    st.write("Select a company and upload its PDFs. Every upload is grouped into a company-specific batch so you can compare document quality across companies and reporting periods.")

    tab1, tab2 = st.tabs(["Bulk document upload", "Add your own company"])

    with tab1:
        st.subheader("Upload a document batch")
        collection = st.selectbox(
            "Select the company for this batch",
            ["Auto-detect from PDF"] + TRACKED_COMPANIES,
            key="tracked_company",
        )
        batch_name = st.text_input("Batch name", placeholder="e.g. Mixed quality test batch", key="company_batch")
        uploads = st.file_uploader(
            "Drop or select multiple PDF documents",
            type=["pdf"], accept_multiple_files=True, key="company_upload",
            help="Auto-detect checks company names in the filename and PDF text. For best results, upload text-searchable PDFs; scanned PDFs may need OCR.",
        )
        if st.button("Process document batch", type="primary", key="process_company_batch", disabled=not uploads):
            assigned_collection = "Auto-detect" if collection == "Auto-detect from PDF" else collection
            bid, outcomes = make_batch(uploads, assigned_collection, batch_name or "Untitled batch")
            st.success(f"Batch {bid} processed.")
            for filename, result in outcomes:
                if result["outcome"] == "Good":
                    st.success(f"{filename}: {result['message']}")
                elif result["outcome"] in ("Average", "Poor", "Duplicate", "Needs review", "Company mismatch"):
                    st.warning(f"{filename}: {result['message']}")
                else:
                    st.error(f"{filename}: {result['message']}")
            st.info("Open Quality Dashboard to filter this batch or compare document combinations.")

    with tab2:
        st.subheader("Add your own company")
        st.write("Enter the company name first, then upload its public disclosures. The company will be added to your repository automatically.")
        own_company = st.text_input("Company name", placeholder="e.g. Dr. Reddy's Laboratories", key="own_company").strip()
        own_ticker = st.text_input("Exchange / ticker (optional)", placeholder="e.g. NSE: DRREDDY", key="own_ticker").strip()
        own_batch = st.text_input("Collection / batch name", placeholder="e.g. Dr Reddy FY26 disclosures", key="own_batch")
        own_files = st.file_uploader(
            "Upload company PDF documents", type=["pdf"], accept_multiple_files=True, key="own_files"
        )
        st.caption("This POC evaluates the uploaded PDFs. It does not yet verify listing status or fetch filings automatically.")
        if st.button("Add company & process documents", type="primary", key="add_company", disabled=(len(own_company) < 2 or not own_files)):
            bid, outcomes = make_batch(own_files, own_company, own_batch or f"{own_company} document batch", own_ticker)
            st.success(f"{own_company} added to the repository. Batch {bid} processed.")
            for filename, result in outcomes:
                if result["outcome"] == "Good":
                    st.success(f"{filename}: {result['message']}")
                elif result["outcome"] in ("Average", "Poor", "Duplicate", "Needs review", "Company mismatch"):
                    st.warning(f"{filename}: {result['message']}")
                else:
                    st.error(f"{filename}: {result['message']}")
            st.info("You can now find this company in Company Comparison.")

    st.divider()
    st.subheader("Existing collections")
    batches = load_batches()
    if batches.empty:
        st.info("No batches uploaded yet.")
    else:
        st.dataframe(batches, use_container_width=True, hide_index=True)

elif page == "Extraction Analytics":
    st.header("Extraction & document quality analytics")
    st.caption("Current extraction signals are derived from extracted text and page counts. OCR confidence, true table extraction and page-level coverage are not instrumented yet.")
    if df.empty:
        st.info("Upload a document batch to start exploring quality scores.")
    else:
        batch_values = ["All batches"] + sorted(df["batch_id"].dropna().unique().tolist(), reverse=True)
        chosen_batch = st.selectbox("Select document batch", batch_values)
        view = df if chosen_batch == "All batches" else df[df["batch_id"] == chosen_batch]

        companies = ["All companies"] + sorted(view["company"].dropna().unique().tolist())
        chosen_company = st.selectbox("Filter by company", companies)
        if chosen_company != "All companies":
            view = view[view["company"] == chosen_company]

        buckets = ["Good", "Average", "Poor"]
        selected_buckets = st.multiselect("Include quality buckets", buckets, default=buckets)
        view = view[view["quality_bucket"].isin(selected_buckets)]

        st.caption(f"Showing {len(view)} documents. Change the batch, company or bucket filters to explore different combinations.")
        total = len(view)
        if total:
            st.subheader("Extraction signals")
            signal_cols = st.columns(3)
            signal_cols[0].metric("Pages processed", int(pd.to_numeric(view["pages"], errors="coerce").fillna(0).sum()))
            signal_cols[1].metric("Extracted characters", f"{int(pd.to_numeric(view['characters'], errors='coerce').fillna(0).sum()):,}")
            avg_chars = pd.to_numeric(view["characters"], errors="coerce").div(pd.to_numeric(view["pages"], errors="coerce").replace(0, pd.NA)).mean()
            signal_cols[2].metric("Avg. characters / page", f"{avg_chars:,.0f}" if pd.notna(avg_chars) else "—")
        avg = round(view["quality_score"].mean(), 1) if total else 0
        good = int((view["quality_bucket"] == "Good").sum())
        average = int((view["quality_bucket"] == "Average").sum())
        poor = int((view["quality_bucket"] == "Poor").sum())

        a,b,c,d = st.columns(4)
        a.metric("Documents selected", total)
        b.metric("Average quality score", f"{avg}/100")
        c.metric("Good quality", good)
        d.metric("Average / Poor", f"{average} / {poor}")

        if total:
            left, right = st.columns(2)
            with left:
                st.subheader("Quality bucket distribution")
                counts = view["quality_bucket"].value_counts().reindex(buckets, fill_value=0).rename_axis("Bucket").reset_index(name="Documents")
                fig = px.bar(counts, x="Bucket", y="Documents", color="Bucket", category_orders={"Bucket": buckets})
                st.plotly_chart(fig, use_container_width=True)
            with right:
                st.subheader("Quality dimensions")
                dims = pd.DataFrame({
                    "Dimension": ["Readability", "Completeness", "Metadata", "Traceability"],
                    "Score": [
                        view["readability_score"].mean(),
                        view["completeness_score"].mean(),
                        view["metadata_score"].mean(),
                        view["traceability_score"].mean(),
                    ],
                })
                fig = px.bar(dims, x="Dimension", y="Score", range_y=[0,100])
                st.plotly_chart(fig, use_container_width=True)

            st.subheader("Selected documents")
            display = view[["id","filename","company","doc_type","period","quality_score","quality_bucket","document_category"]].copy()
            st.dataframe(display, use_container_width=True, hide_index=True)
            st.download_button("Export selected document scores (CSV)", display.to_csv(index=False), "docquality_selected_scores.csv", "text/csv")

            st.divider()
            st.subheader("Deep search · Find missed financial data")
            st.caption("Searches the full text of selected PDFs for financial values that the first-pass extraction may have missed. It uses metric synonyms, nearby numerical context and reporting-period clues, then shows page-level evidence for review.")
            if st.button("🔎 Deep search documents", key="deep_search_documents"):
                with st.spinner("Scanning full document text and matching financial context..."):
                    st.session_state["deep_search_results"] = deep_search_financial_documents(view)
                    st.session_state["deep_search_batch"] = chosen_batch
                    st.session_state["deep_search_company"] = chosen_company
                    saved_count = save_deep_search_candidates(st.session_state["deep_search_results"])
                    st.session_state["deep_search_saved_count"] = saved_count
                    st.session_state["deep_search_refresh_notice"] = True
                st.rerun()
            deep_results = st.session_state.get("deep_search_results")
            if st.session_state.pop("deep_search_refresh_notice", False):
                st.success(f"Workspace refreshed. {st.session_state.get('deep_search_saved_count', 0)} new metric candidates saved for review. Company Snapshot, enrichment coverage and performance views will now use the updated records.")
            if isinstance(deep_results, pd.DataFrame):
                if not deep_results.empty:
                    st.success(f"Found {len(deep_results)} potential financial data points. These are candidates, not validated facts.")
                    st.dataframe(deep_results, use_container_width=True, hide_index=True)
                    st.download_button("Download deep-search findings (CSV)", deep_results.to_csv(index=False), "docquality_deep_search_findings.csv", "text/csv")
                else:
                    st.info("No additional metric candidates were found in the selected documents. Try broadening the batch or company filters.")

        else:
            st.warning("No documents match the selected filters. Try selecting more buckets or another batch.")

elif page == "Metadata & Enrichment":
    st.header("Metadata & enrichment")
    st.caption("Coverage of fields currently detected by the POC. Detection is heuristic and is not a verified extraction-accuracy measure.")
    if df.empty:
        st.info("Upload documents to view metadata coverage.")
    else:
        total = len(df)
        meta_cols = st.columns(4)
        period_found = int((df["period"].fillna("").str.lower() != "not detected").sum())
        type_found = int((df["doc_type"].fillna("") != "Other / Unclassified").sum())
        revenue_found = int((df["revenue"].fillna("").str.lower() != "not detected").sum())
        pat_found = int((df["pat"].fillna("").str.lower() != "not detected").sum())
        meta_cols[0].metric("Reporting period detected", f"{period_found}/{total}")
        meta_cols[1].metric("Document type classified", f"{type_found}/{total}")
        meta_cols[2].metric("Revenue candidate found", f"{revenue_found}/{total}")
        meta_cols[3].metric("PAT candidate found", f"{pat_found}/{total}")
        coverage = pd.DataFrame({
            "Field": ["Reporting period", "Document type", "Revenue candidate", "PAT candidate"],
            "Documents with value": [period_found, type_found, revenue_found, pat_found],
        })
        st.plotly_chart(px.bar(coverage, x="Field", y="Documents with value"), use_container_width=True)
        st.subheader("Metadata review queue")
        st.dataframe(df[["filename","company","period","doc_type","revenue","pat"]], use_container_width=True, hide_index=True)

elif page == "Validation & Exceptions":
    st.header("Validation & exceptions")
    st.caption("Issues currently recorded by the POC: heuristic document flags, duplicate attempts, unreadable PDFs and company mismatches.")
    if df.empty:
        st.info("No processed documents to validate yet.")
    else:
        exception_docs = df[df["exceptions"].fillna("").str.strip() != ""]
        a,b,c = st.columns(3)
        a.metric("Documents with recorded notes", len(exception_docs))
        a.metric("Poor quality documents", int((df["quality_bucket"] == "Poor").sum()))
        try:
            with db() as conn:
                attempts = pd.read_sql_query("SELECT filename, company, outcome, reason, attempted_at FROM document_attempts ORDER BY id DESC", conn)
        except Exception:
            attempts = pd.DataFrame()
        c.metric("Upload attempts", len(attempts))
        st.subheader("Document-level findings")
        if exception_docs.empty:
            st.success("No document-level notes recorded.")
        else:
            st.dataframe(exception_docs[["filename","company","quality_score","quality_bucket","exceptions"]], use_container_width=True, hide_index=True)
        st.subheader("Upload and processing attempts")
        if attempts.empty:
            st.info("No failed, duplicate or review attempts have been logged.")
        else:
            st.dataframe(attempts, use_container_width=True, hide_index=True)
        st.info("Financial reconciliation, cross-document consistency, signatures and page-level provenance are not yet implemented; they should be added as explicit validation rules rather than inferred from these baseline flags.")


elif page == "Enrichment Centre":
    st.header("Enrichment Centre")
    st.caption("V1: deterministic extraction and normalization from uploaded company reports, plus user-supplied public URLs. No LLM/API calls are made in this release.")
    nav_col, _ = st.columns([1, 3])
    with nav_col:
        if st.button("← Back to Overview", key="enrichment_back_overview"):
            st.session_state["workspace_navigation_target"] = "Overview"
            st.rerun()
    st.subheader("Metric catalogue")
    st.caption("Add custom fields to the standard 11 metrics. New fields become available to the V1 text-pattern parser after you add aliases.")
    with st.expander("＋ Add a custom financial / operating metric", expanded=False):
        with st.form("custom_metric_form", clear_on_submit=True):
            custom_name = st.text_input("Metric name", placeholder="e.g. Order book")
            custom_category = st.selectbox("Category", ["Financial performance", "Balance sheet", "Business operations", "R&D / Pipeline", "Valuation", "Other"])
            custom_unit = st.text_input("Canonical unit", placeholder="e.g. ₹ crore, %, units")
            custom_aliases = st.text_input("Extraction terms / aliases (comma-separated)", placeholder="Order book, outstanding orders")
            custom_description = st.text_input("Description (optional)")
            add_metric = st.form_submit_button("Add metric")
        if add_metric:
            if not custom_name.strip() or not custom_aliases.strip():
                st.error("Enter a metric name and at least one extraction term.")
            else:
                try:
                    with db() as conn:
                        conn.execute(
                            "INSERT INTO custom_metric_catalog(name,category,unit,aliases,description,active,created_at) VALUES(?,?,?,?,?,1,?)",
                            (custom_name.strip(), custom_category, custom_unit.strip(), custom_aliases.strip(), custom_description.strip(), datetime.now().isoformat(timespec="seconds")),
                        )
                    st.success(f"Added '{custom_name.strip()}'. It will be included in future enrichment runs.")
                    st.rerun()
                except sqlite3.IntegrityError:
                    st.error("A metric with that name already exists.")
    with db() as conn:
        custom_catalog = pd.read_sql_query("SELECT id,name,category,unit,aliases,description,active FROM custom_metric_catalog ORDER BY name", conn)
    if not custom_catalog.empty:
        st.dataframe(custom_catalog, use_container_width=True, hide_index=True)
        deactivate_id = st.selectbox("Deactivate a custom metric", custom_catalog[custom_catalog["active"] == 1]["id"].tolist(), format_func=lambda x: custom_catalog.loc[custom_catalog["id"] == x, "name"].iloc[0], key="deactivate_custom_metric") if (custom_catalog["active"] == 1).any() else None
        if deactivate_id and st.button("Deactivate selected metric", key="deactivate_metric_button"):
            with db() as conn:
                conn.execute("UPDATE custom_metric_catalog SET active=0 WHERE id=?", (int(deactivate_id),))
            st.success("Metric deactivated. Existing extracted records are retained.")
            st.rerun()

    completed_notice = st.session_state.pop("enrichment_completion_notice", None)
    if completed_notice:
        st.success(completed_notice["message"])
        notice_cols = st.columns(2)
        notice_cols[0].metric("Enrichment score", f"{completed_notice['score']}/100")
        notice_cols[1].metric("Distinct metrics captured", completed_notice["metric_count"])
        st.caption("Coverage score = distinct tracked metric types found ÷ total tracked metric types. It measures coverage, not extraction correctness.")
    if df.empty:
        st.info("Upload company PDFs first. Enrichment runs against documents already stored in this workspace.")
    else:
        eligible = df[~df["company"].isin(["Needs company assignment","Auto-detect"])]
        companies = sorted(eligible["company"].dropna().unique().tolist())
        general_option = "General collection (auto-detect)"
        company_options = [general_option] + companies
        company = st.selectbox("Company to enrich", company_options, key="enrich_company")
        is_general_collection = company == general_option
        company_docs = eligible if is_general_collection else eligible[eligible["company"] == company]
        periods = ["All periods"] + sorted([p for p in company_docs["period"].dropna().unique() if p and p != "Not detected"])
        period_choice = st.selectbox("Reporting period", periods, key="enrich_period")
        selected_docs = company_docs if period_choice == "All periods" else company_docs[company_docs["period"] == period_choice]
        st.write(f"**Internal documents available:** {len(selected_docs)}")
        st.caption("The V1 parser captures candidate financial values from text and retains evidence snippets. It does not yet perform OCR, robust table extraction or ground-truth accuracy scoring.")

        with st.expander("＋ Add more documents", expanded=False):
            additional_files = st.file_uploader(
                "Upload additional PDF documents",
                type=["pdf"], accept_multiple_files=True, key="enrichment_additional_files",
                help="These files are added to the selected company's document collection and become available for enrichment.",
            )
            default_batch_name = (
                "General collection upload" if is_general_collection
                else f"{company} enrichment additions"
            )
            additional_batch_name = st.text_input(
                "Batch name (optional)", value=default_batch_name,
                key=f"enrichment_additional_batch_{'general' if is_general_collection else _norm_text(company).replace(' ', '_')}",
            )
            if is_general_collection:
                st.caption("General collection uses the existing company-detection logic: filename and PDF text are checked to assign each document to a recognized company. Unmatched or ambiguous documents are kept for manual assignment.")
            if st.button("Add documents", key="enrichment_add_documents", disabled=not additional_files):
                progress_bar = st.progress(0, text="Starting document processing…")
                current_file = st.empty()

                def update_enrichment_upload_progress(index, total, filename, result):
                    progress_bar.progress(index / max(total, 1), text=f"Processed {index} of {total} documents")
                    current_file.caption(f"Latest: {filename} · {result.get('outcome', 'Unknown')}")

                batch_id, outcomes = make_batch(
                    additional_files,
                    "Auto-detect" if is_general_collection else company,
                    additional_batch_name or default_batch_name,
                    progress_callback=update_enrichment_upload_progress,
                )
                with db() as conn:
                    conn.execute(
                        "UPDATE documents SET source_origin='Enrichment Centre PDF' WHERE batch_id=?",
                        (batch_id,)
                    )
                added = sum(1 for _, result in outcomes if result.get("outcome") in ("Good", "Average", "Poor"))
                st.session_state["enrichment_upload_result"] = {
                    "batch_id": batch_id,
                    "outcomes": outcomes,
                    "added": added,
                    "total": len(outcomes),
                }
                st.rerun()

        upload_result = st.session_state.pop("enrichment_upload_result", None)
        if upload_result:
            st.success(
                f"Batch {upload_result['batch_id']} processed: "
                f"{upload_result['added']} of {upload_result['total']} PDF(s) successfully added."
            )
            for filename, result in upload_result["outcomes"]:
                outcome = result.get("outcome", "Error")
                message = result.get("message", "No processing details were returned.")
                if outcome in ("Good", "Average", "Poor"):
                    detected_company = result.get("company")
                    detected_period = result.get("period")
                    details = []
                    if detected_company and detected_company not in ("Auto-detect", "Needs company assignment"):
                        details.append(f"Company: {detected_company}")
                    if detected_period and detected_period != "Not detected":
                        details.append(f"Reporting period: {detected_period}")
                    if details:
                        message = " · ".join(details) + f" · {message}"
                if outcome == "Good":
                    st.success(f"{filename}: {message}")
                elif outcome in ("Average", "Poor", "Duplicate", "Needs review", "Company mismatch"):
                    st.warning(f"{filename}: {message}")
                else:
                    st.error(f"{filename}: {message}")
            st.info("The company collection has been refreshed. Newly added documents are now available in the internal enrichment workflow.")

        if st.button("Enrich uploaded reports", type="primary", disabled=selected_docs.empty):
            total_candidates=0
            run_ids=[]
            captured_metric_names=set()
            progress=st.progress(0)
            for idx, (_, doc) in enumerate(selected_docs.iterrows(), start=1):
                source_path=doc.get("source_path")
                full_path=(BASE_DIR / source_path) if isinstance(source_path,str) and source_path else None
                if not full_path or not full_path.exists():
                    continue
                try:
                    text, pages, encrypted, pdf_metadata=extract_pdf(full_path.read_bytes())
                    if encrypted: continue
                    document_company = doc["company"] if is_general_collection else company
                    enrichment_period = normalize_reporting_period(" ".join([text, " ".join(str(pdf_metadata.get(k) or "") for k in ("title","subject","creationDate","modDate"))]), doc["period"], doc["filename"]) or doc["period"]
                    run_id, candidates=save_enrichment(document_company,"Company document",doc["filename"],text,enrichment_period,source_document_id=int(doc["id"]))
                    total_candidates += len(candidates)
                    captured_metric_names.update(item["metric"] for item in candidates)
                    run_ids.append(run_id)
                except Exception as exc:
                    st.warning(f"Could not enrich {doc['filename']}: {exc}")
                progress.progress(idx/max(len(selected_docs),1))
            metric_count = len(captured_metric_names)
            completion_score = min(100, round(metric_count / max(len(METRIC_RULES), 1) * 100))
            completion_scope = "the general collection" if is_general_collection else company
            completion_message = f"Internal enrichment complete for {completion_scope}: {total_candidates} metric candidates captured across {len(run_ids)} document runs."
            st.session_state["enrichment_completion_notice"] = {
                "message": completion_message,
                "score": completion_score,
                "metric_count": metric_count,
            }
            st.rerun()

        st.divider()
        st.subheader("Add an exact URL")
        if is_general_collection:
            st.info("Select a specific company above to enrich an external URL. General collection mode is for uploading mixed-company PDFs and automatically assigning each document.")
        else:
            st.caption("The URL is screened for company identity and financial relevance, but is treated as an unverified lead—not an authoritative source. Extracted values remain pending review. V1 does not call an LLM.")
            article_url=st.text_input("Public article, announcement or research PDF URL",placeholder="https://...")
        if not is_general_collection and st.button("Validate URL and enrich", key="enrich_url"):
            if not article_url.strip():
                st.error("Paste a URL first.")
            else:
                try:
                    article_text, final_url, source_kind=fetch_article_text(article_url.strip())
                    normalized_article=_norm_text(article_text)
                    aliases=COMPANY_ALIASES.get(company,[company])
                    company_match=any(re.search(r"(?<![a-z0-9])"+re.escape(_norm_text(alias))+r"(?![a-z0-9])",normalized_article) for alias in aliases if _norm_text(alias))
                    financial_hits=[term for term in FINANCIAL_URL_HINTS if term in normalized_article]
                    detected_company = company if company_match else detect_company_from_content(final_url, article_text)
                    period = normalize_reporting_period(article_text, None, final_url) or "Not detected"
                    st.markdown("**URL source assessment**")
                    st.write(f"**Company match:** {'Yes' if company_match else 'No'}")
                    st.write(f"**Company identified in source:** {detected_company or 'Not identified'}")
                    st.write(f"**Reporting period:** {period}")
                    if not company_match:
                        st.error(f"Rejected: the retrieved page does not contain a recognizable {company} reference. No metric extraction was run.")
                        st.metric("Enrichment value added", "0/100")
                    elif len(article_text.strip())<500 or len(financial_hits)<3:
                        st.error("Rejected: the page does not contain enough relevant financial or company-analysis content. No metric extraction was run.")
                        st.metric("Enrichment value added", "0/100")
                    else:
                        run_id,candidates=save_enrichment(company,"User URL",final_url,article_text,period,source_url=final_url)
                        # Register accepted external sources in the same document repository.
                        # A URL is a source record (not a local PDF); metric candidates
                        # retain their run/source linkage separately.
                        with db() as conn:
                            existing_source = conn.execute(
                                "SELECT id FROM documents WHERE source_url=? LIMIT 1", (final_url,)
                            ).fetchone()
                            if existing_source:
                                source_document_id = int(existing_source["id"])
                                conn.execute(
                                    "UPDATE documents SET company=?, period=?, doc_type=?, source_origin=? WHERE id=?",
                                    (company, period, f"External {source_kind}", "Enrichment Centre URL", source_document_id)
                                )
                            else:
                                conn.execute("""
                                    INSERT INTO documents (
                                        filename, company, period, doc_type, pages, characters,
                                        revenue, pat, extraction_status, quality_score, exceptions,
                                        source_hash, processed_at, original_period, source_path,
                                        batch_id, quality_bucket, document_category, source_origin, source_url
                                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                """, (
                                    final_url, company, period, f"External {source_kind}", None,
                                    len(article_text), "Not detected", "Not detected", "Source captured",
                                    None, "External source; figures remain unverified pending review",
                                    None, datetime.now().isoformat(timespec="seconds"), period, None,
                                    None, "External source", "Financial / Business",
                                    "Enrichment Centre URL", final_url
                                ))
                        distinct_metrics = len({item["metric"] for item in candidates})
                        value_score = min(100, 20 + (20 if period != "Not detected" else 0) + min(distinct_metrics, 6) * 10)
                        st.success(f"Accepted {source_kind}: {len(candidates)} metric candidates captured.")
                        score_col, count_col = st.columns(2)
                        score_col.metric("Enrichment value added · heuristic", f"{value_score}/100")
                        count_col.metric("Distinct metrics captured", distinct_metrics)
                        st.warning("This URL passed basic relevance checks only. Publisher credibility, article accuracy and reported figures have not been independently verified. Every extracted candidate remains Pending review until you approve it.")
                        st.caption("The score measures potentially relevant information captured, not source reliability, factual accuracy or investment value.")
                        if not candidates:
                            st.warning("The source passed the company/content gate, but no supported metric/value pairs were found.")
                except Exception as exc:
                    st.error(f"URL rejected or could not be read: {exc}")

        with db() as conn:
            if is_general_collection:
                metric_rows=pd.read_sql_query("SELECT * FROM enrichment_metrics ORDER BY id DESC",conn)
                run_rows=pd.read_sql_query("SELECT * FROM enrichment_runs ORDER BY created_at DESC",conn)
            else:
                metric_rows=pd.read_sql_query("SELECT * FROM enrichment_metrics WHERE company=? ORDER BY id DESC",conn,params=(company,))
                run_rows=pd.read_sql_query("SELECT * FROM enrichment_runs WHERE company=? ORDER BY created_at DESC",conn,params=(company,))
        st.divider()
        st.subheader("Recent enrichment sources")
        st.caption("This history shows which uploaded documents and external URLs have been used for this collection." if is_general_collection else "This history shows which uploaded documents and external URLs have been used for this company.")
        if run_rows.empty:
            st.info("No sources have been enriched yet.")
        else:
            recent_sources = run_rows[["source_type","source_name","source_url","status","metrics_found","created_at"]].copy()
            recent_sources = recent_sources.rename(columns={
                "source_type":"Source type", "source_name":"Document / URL",
                "source_url":"External URL", "status":"Status",
                "metrics_found":"Metric candidates", "created_at":"Enriched at",
            })
            st.dataframe(recent_sources.head(20), use_container_width=True, hide_index=True)
            for _, source_row in recent_sources.head(10).iterrows():
                if pd.notna(source_row["External URL"]) and str(source_row["External URL"]).strip():
                    st.markdown(f"- [{source_row['Document / URL']}]({source_row['External URL']}) · {source_row['Status']} · {source_row['Metric candidates']} candidates")

        st.divider()
        st.subheader("Enriched financial candidates")
        if metric_rows.empty:
            st.info("No enrichment records yet. Run internal enrichment or add a matching public URL.")
        else:
            show_cols=["metric","reported_value","normalized_value","normalized_unit","reporting_period","classification","source_name","confidence"]
            st.dataframe(metric_rows[show_cols],use_container_width=True,hide_index=True)
            with st.expander("Evidence and source traceability"):
                selected_metric=st.selectbox("Inspect extracted candidate",metric_rows.index,key="evidence_metric",format_func=lambda i:f"{metric_rows.loc[i,'metric']} · {metric_rows.loc[i,'source_name']}")
                evidence_row=metric_rows.loc[selected_metric]
                st.write(f"**Evidence:** {evidence_row['evidence']}")
                if evidence_row.get("source_url"): st.markdown(f"[Open source URL]({evidence_row['source_url']})")
        with st.expander("Enrichment run history"):
            st.dataframe(run_rows[["run_id","source_type","source_name","status","metrics_found","created_at"]],use_container_width=True,hide_index=True)

elif page == "Company Comparison":
    st.header("Company document quality comparison")
    if df.empty:
        st.info("Upload company-specific document batches to compare companies.")
    else:
        companies = sorted([c for c in df["company"].dropna().unique() if c != "Needs company assignment"])
        if not companies:
            st.info("No company-specific documents yet. Upload documents using a tracked company or Add your own company.")
        else:
            selected = st.multiselect("Choose companies to compare", companies, default=companies[:min(5,len(companies))])
            subset = df[df["company"].isin(selected)] if selected else df.iloc[0:0]
            if not subset.empty:
                summary = subset.groupby("company", as_index=False).agg(
                    documents=("id","count"),
                    average_score=("quality_score","mean"),
                    good=("quality_bucket",lambda x: (x=="Good").sum()),
                    average=("quality_bucket",lambda x: (x=="Average").sum()),
                    poor=("quality_bucket",lambda x: (x=="Poor").sum()),
                )
                summary["average_score"] = summary["average_score"].round(1)
                st.subheader("Company scorecard")
                st.dataframe(summary.sort_values("average_score", ascending=False), use_container_width=True, hide_index=True)
                fig = px.bar(summary.sort_values("average_score", ascending=False), x="company", y="average_score", color="company", range_y=[0,100], title="Average document quality by company")
                st.plotly_chart(fig, use_container_width=True)
                fig2 = px.bar(summary, x="company", y=["good","average","poor"], barmode="stack", title="Document quality mix by company")
                st.plotly_chart(fig2, use_container_width=True)
                st.caption("Company comparisons are based on documents currently uploaded. For a fair comparison, upload similar document types and reporting periods for each company.")
            else:
                st.info("Select at least one company with uploaded documents.")

else:  # Document Explorer
    st.header("Document repository")
    if df.empty:
        st.info("No documents uploaded yet.")
    else:
        company_filter = ["All companies"] + sorted(df["company"].dropna().unique().tolist())
        selected_company = st.selectbox("Company", company_filter)
        view = df if selected_company == "All companies" else df[df["company"] == selected_company]
        repository_cols = ["id","filename","company","source_origin","batch_id","doc_type","period","quality_score","quality_bucket","document_category"]
        repository_view = view.copy()
        if "source_origin" not in repository_view.columns:
            repository_view["source_origin"] = "Document upload"
        repository_view["source_origin"] = repository_view["source_origin"].fillna("Document upload")
        if "source_url" in repository_view.columns:
            repository_view["filename"] = repository_view.apply(
                lambda row: row["filename"] if not row.get("source_url") else row["filename"],
                axis=1
            )
        repository_cols = [c for c in repository_cols if c in repository_view.columns]
        st.dataframe(
            repository_view[repository_cols],
            use_container_width=True, hide_index=True,
        )
        doc_id = st.selectbox("Inspect a document", view["id"].tolist(), format_func=lambda x: f"#{x} · {view.loc[view.id==x,'filename'].iloc[0]}")
        row = view[view["id"] == doc_id].iloc[0]
        st.divider()
        st.subheader(row["filename"])
        x,y,z = st.columns(3)
        x.metric("Quality score", f"{row['quality_score']}/100")
        y.metric("Quality bucket", row["quality_bucket"])
        z.metric("Pages", row["pages"])
        dims = pd.DataFrame([
            {"Dimension":"Readability","Score":row["readability_score"]},
            {"Dimension":"Completeness","Score":row["completeness_score"]},
            {"Dimension":"Metadata","Score":row["metadata_score"]},
            {"Dimension":"Traceability","Score":row["traceability_score"]},
        ])
        st.plotly_chart(px.bar(dims, x="Dimension", y="Score", range_y=[0,100]), use_container_width=True)
        st.subheader("Company assignment")
        st.caption("Correct the detected company if needed. This changes the repository assignment; it does not alter the source PDF.")
        current_companies = sorted(set(TRACKED_COMPANIES + df["company"].dropna().astype(str).tolist()))
        if row["company"] not in current_companies:
            current_companies.append(row["company"])
        new_company = st.selectbox(
            "Assign this document to",
            current_companies,
            index=current_companies.index(row["company"]) if row["company"] in current_companies else 0,
            key=f"assign_company_{doc_id}",
        )
        if st.button("Save company assignment", key=f"save_company_{doc_id}"):
            with db() as conn:
                conn.execute("UPDATE documents SET company=? WHERE id=?", (new_company, int(doc_id)))
            st.success(f"Document assigned to {new_company}. Refreshing the view…")
            st.rerun()

        st.subheader("Reporting period")
        st.write(f"**Normalized period:** {row['period']}")
        original_period_value = row.get("original_period")
        if original_period_value:
            st.caption(f"Original detected text: {original_period_value}")

        st.write("Company:", row["company"])
        st.write("Document type:", row["doc_type"])
        st.write("Reporting period:", row["period"])
        st.write("Category:", row["document_category"])
        st.write("Revenue detected:", row["revenue"])
        st.write("PAT detected:", row["pat"])
        st.write("Issues:", row["exceptions"])
        st.caption(row.get("validation_notes") or "")
        source_path = row.get("source_path")
        if isinstance(source_path, str) and source_path and (BASE_DIR / source_path).exists():
            st.download_button("Download original PDF", (BASE_DIR / source_path).read_bytes(), row["filename"], "application/pdf")

st.sidebar.divider()
st.sidebar.caption("DocQuality 360 · Batch-based quality evaluation POC")
