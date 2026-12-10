import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

import fitz
import pandas as pd
import plotly.express as px
import streamlit as st

from period_utils import period_from_header as indian_period_from_header
from financial_document_engine import (
    classify_scope as engine_classify_scope,
    classify_statement as engine_classify_statement,
    detect_business_segment,
    detect_business_segments,
    detect_currency_unit,
    scale_to_millions,
)

try:
    import pdfplumber
except Exception:
    pdfplumber = None

try:
    import pytesseract
    from PIL import Image
except Exception:
    pytesseract = None
    Image = None


# ============================================================
# DOCQUALITY 360 — focused rebuild
# Modules: Upload & Extract | Company Snapshot
# ============================================================

st.set_page_config(page_title="DocQuality 360", page_icon="📊", layout="wide")

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UPLOADS = DATA / "uploads"
DB_PATH = ROOT / "docquality.db"
UPLOADS.mkdir(parents=True, exist_ok=True)

METRICS = {
    "Revenue": ["revenue from operations", "total revenue", "revenue", "turnover", "sales"],
    "Other Operating Revenue": ["other operating revenues", "other operating revenue"],
    "Total Income": ["total income"],
    "Other Income": ["other income"],
    "Cost of Materials Consumed": ["cost of materials consumed", "materials consumed"],
    "Purchases of Stock-in-Trade": ["purchases of stock in trade", "purchase of stock in trade"],
    "Changes in Inventories": ["changes in inventories", "change in inventories"],
    "Employee Benefits Expense": ["employee benefits expense", "employee benefit expense"],
    "Other Expenses": ["other expenses", "other expense"],
    "Total Expenses": ["total expenses", "total expenditure"],
    "EBITDA": ["ebitda", "operating earnings"],
    "EBITDA Margin": ["ebitda margin"],
    "Profit Before Tax": ["profit before tax", "profit/(loss) before tax", "profit / (loss) before tax"],
    "Profit After Tax": ["profit after tax", "net profit after tax", "profit for the period", "profit for the year"],
    "Exceptional Items": ["exceptional items", "exceptional item"],
    "Tax Expense": ["tax expense", "income tax expense"],
    "Finance Costs": ["finance costs", "finance cost"],
    "Depreciation & Amortisation": ["depreciation and amortisation", "depreciation amortisation", "depreciation amortisation and impairment"],
    "EPS": ["earnings per share", "basic eps", "diluted eps", "earnings per equity share"],
    "Gross Margin": ["gross margin", "gross profit margin"],
    "Gross Profit": ["gross profit"],
    "PAT Margin": ["pat margin", "net profit margin"],
    "Net Debt": ["net debt", "net borrowings"],
    "Total Assets": ["total assets"],
    "Non-current Assets": ["non current assets", "non-current assets"],
    "Current Assets": ["current assets"],
    "Inventories": ["inventories", "inventory"],
    "Trade Receivables": ["trade receivables", "sundry debtors"],
    "Cash & Cash Equivalents": ["cash and cash equivalents", "cash equivalents"],
    "Total Equity": ["total equity", "total shareholders equity"],
    "Share Capital": ["share capital", "paid up equity share capital"],
    "Reserves": ["reserves and surplus", "other equity"],
    "Total Liabilities": ["total liabilities"],
    "Current Liabilities": ["current liabilities"],
    "Non-current Liabilities": ["non current liabilities", "non-current liabilities"],
    "Trade Payables": ["trade payables", "sundry creditors"],
    "Borrowings": ["borrowings", "total debt"],
    "Current Borrowings": ["current borrowings"],
    "Non-current Borrowings": ["non current borrowings", "noncurrent borrowings"],
    "Operating Cash Flow": ["cash flow from operating activities", "cash generated from operations", "operating cash flow"],
    "Investing Cash Flow": ["cash flow from investing activities", "net cash used in investing activities"],
    "Financing Cash Flow": ["cash flow from financing activities", "net cash from financing activities"],
    "Capital Expenditure": ["capital expenditure", "capex", "payments for purchase of property plant and equipment"],
    "R&D Expenditure": ["research and development expenditure", "r&d expenditure", "research spend"],
}
COMPANY_HINTS = {
    "Sun Pharma": ["sun pharma", "sun pharmaceutical", "sun pharmaceutical industries"],
    "Divi's Laboratories": ["divi's laboratories", "divis laboratories", "divi's labs", "divis labs"],
    "Laurus Labs": ["laurus labs", "laurus laboratories"],
    "Syngene International": ["syngene international", "syngene"],
    "Sai Life Sciences": ["sai life sciences", "sai life"],
    "Solara Active Pharma Sciences Limited": ["solara active pharma sciences", "solara"],
}

DOC_TYPES = [
    "Annual Report", "Quarterly Results", "Investor Presentation",
    "Earnings Transcript", "Press Release", "Financial Statements",
    "Other / Not sure",
]


def configured_admin_delete_password():
    """Read the destructive-action password from deployment secrets, never source code."""
    try:
        value = st.secrets.get("ADMIN_DELETE_PASSWORD")
        if value:
            return str(value)
    except Exception:
        pass
    return os.environ.get("ADMIN_DELETE_PASSWORD", "")


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                stored_path TEXT,
                company TEXT,
                fiscal_year TEXT,
                quarter TEXT,
                reporting_period TEXT,
                doc_type TEXT,
                pages INTEGER,
                characters INTEGER,
                extraction_method TEXT,
                company_evidence TEXT,
                period_evidence TEXT,
                metadata_json TEXT,
                extracted_text TEXT,
                tables_json TEXT,
                extraction_score INTEGER,
                enrichment_status TEXT NOT NULL DEFAULT 'Extracted',
                source_hash TEXT UNIQUE,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS financial_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL,
                company TEXT NOT NULL,
                metric TEXT NOT NULL,
                reported_value TEXT,
                numeric_value REAL,
                unit TEXT,
                currency TEXT,
                reporting_period TEXT,
                page_number INTEGER,
                evidence TEXT,
                confidence TEXT,
                review_status TEXT DEFAULT 'Pending review',
                statement_scope TEXT DEFAULT 'Unknown',
                statement_type TEXT DEFAULT 'Other',
                business_segment TEXT DEFAULT 'Unknown',
                created_at TEXT,
                FOREIGN KEY(document_id) REFERENCES documents(id)
            )
        """)
        # Existing workspaces may contain the previous documents schema.
        # Add new columns in place; never drop the user's prior document records.
        document_columns = {row["name"] for row in conn.execute("PRAGMA table_info(documents)")}
        migrations = {
            "stored_path": "TEXT", "fiscal_year": "TEXT", "quarter": "TEXT",
            "reporting_period": "TEXT", "extraction_method": "TEXT",
            "company_evidence": "TEXT", "period_evidence": "TEXT",
            "metadata_json": "TEXT", "extracted_text": "TEXT", "tables_json": "TEXT",
            "extraction_score": "INTEGER", "enrichment_status": "TEXT NOT NULL DEFAULT 'Extracted'", "source_hash": "TEXT", "created_at": "TEXT",
        }
        for column, column_type in migrations.items():
            if column not in document_columns:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {column} {column_type}")
        fact_columns = {row["name"] for row in conn.execute("PRAGMA table_info(financial_facts)")}
        for column, column_type in {
            "statement_scope": "TEXT DEFAULT 'Unknown'",
            "statement_type": "TEXT DEFAULT 'Other'",
            "business_segment": "TEXT DEFAULT 'Unknown'",
        }.items():
            if column not in fact_columns:
                conn.execute(f"ALTER TABLE financial_facts ADD COLUMN {column} {column_type}")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS canonical_metric_dictionary (
                canonical_metric TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                description TEXT,
                aliases_json TEXT NOT NULL DEFAULT '[]'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS enriched_financial_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                raw_fact_id INTEGER NOT NULL UNIQUE,
                canonical_metric TEXT NOT NULL,
                mapping_status TEXT NOT NULL DEFAULT 'Suggested',
                mapping_method TEXT NOT NULL DEFAULT 'Manual',
                approved_at TEXT,
                created_at TEXT,
                FOREIGN KEY(raw_fact_id) REFERENCES financial_facts(id) ON DELETE CASCADE,
                FOREIGN KEY(canonical_metric) REFERENCES canonical_metric_dictionary(canonical_metric)
            )
        """)
        enriched_columns = {row["name"] for row in conn.execute("PRAGMA table_info(enriched_financial_facts)")}
        for column, column_type in {
            "normalized_value": "REAL", "normalized_unit": "TEXT", "source_currency": "TEXT",
            "inr_value": "REAL", "fx_rate": "REAL", "fx_rate_date": "TEXT",
            "fx_source": "TEXT", "validation_flags": "TEXT", "enriched_at": "TEXT"
        }.items():
            if column not in enriched_columns:
                conn.execute(f"ALTER TABLE enriched_financial_facts ADD COLUMN {column} {column_type}")
        canonical_seed = [
            ("Revenue", "Income Statement", "Revenue from ordinary business operations.", ["revenue from operations", "total revenue", "revenue", "turnover", "sales"]),
            ("Other Operating Revenue", "Income Statement", "Operating revenue other than core customer-contract revenue.", ["other operating revenues"]),
            ("Total Income", "Income Statement", "Total income including other income; distinct from revenue.", ["total income"]),
            ("Other Income", "Income Statement", "Non-operating and other income.", ["other income"]),
            ("EBITDA", "Income Statement", "Earnings before interest, tax, depreciation and amortisation.", ["ebitda", "operating earnings"]),
            ("Profit Before Tax", "Income Statement", "Profit before income tax.", ["profit before tax", "profit/(loss) before tax"]),
            ("Profit After Tax", "Income Statement", "Profit after tax attributable to the relevant reporting scope.", ["profit after tax", "net profit after tax", "profit for the period", "profit for the year"]),
            ("EPS", "Per Share", "Earnings per share; preserve basic/diluted distinction in source facts.", ["earnings per share", "basic eps", "diluted eps", "earnings per equity share"]),
            ("Finance Costs", "Income Statement", "Borrowing and finance-related costs.", ["finance costs"]),
            ("Depreciation & Amortisation", "Income Statement", "Depreciation and amortisation expense.", ["depreciation and amortisation", "depreciation amortisation"]),
            ("Total Assets", "Balance Sheet", "Total assets.", ["total assets"]),
            ("Current Assets", "Balance Sheet", "Current assets.", ["current assets"]),
            ("Total Equity", "Balance Sheet", "Total equity.", ["total equity"]),
            ("Total Liabilities", "Balance Sheet", "Total liabilities.", ["total liabilities"]),
            ("Current Liabilities", "Balance Sheet", "Current liabilities.", ["current liabilities"]),
            ("Borrowings", "Balance Sheet", "Borrowings; current and non-current components should remain separately identifiable.", ["borrowings", "total debt"]),
            ("Current Borrowings", "Balance Sheet", "Current borrowings.", ["current borrowings"]),
            ("Non-current Borrowings", "Balance Sheet", "Non-current borrowings.", ["non current borrowings", "noncurrent borrowings"]),
            ("Cash & Cash Equivalents", "Balance Sheet", "Cash and cash equivalents.", ["cash and cash equivalents", "cash equivalents"]),
            ("Cost of Materials Consumed", "Income Statement", "Raw materials consumed.", ["cost of materials consumed"]),
            ("Purchases of Stock-in-Trade", "Income Statement", "Purchases of stock-in-trade.", ["purchases of stock in trade"]),
            ("Changes in Inventories", "Income Statement", "Change in inventory recognised in expenses.", ["changes in inventories"]),
            ("Employee Benefits Expense", "Income Statement", "Employee benefit expense.", ["employee benefits expense"]),
            ("Other Expenses", "Income Statement", "Other operating and administrative expenses.", ["other expenses"]),
            ("Total Expenses", "Income Statement", "Total expenses.", ["total expenses"]),
            ("Exceptional Items", "Income Statement", "Exceptional gains or losses.", ["exceptional items"]),
            ("Tax Expense", "Income Statement", "Income tax expense or credit.", ["tax expense"]),
            ("Gross Profit", "Income Statement", "Gross profit amount, distinct from gross margin percentage.", ["gross profit"]),
            ("Inventories", "Balance Sheet", "Inventory assets.", ["inventories", "inventory"]),
            ("Trade Receivables", "Balance Sheet", "Trade receivables.", ["trade receivables"]),
            ("Trade Payables", "Balance Sheet", "Trade payables.", ["trade payables"]),
            ("Share Capital", "Balance Sheet", "Paid-up share capital.", ["share capital"]),
            ("Reserves", "Balance Sheet", "Reserves and other equity.", ["reserves and surplus", "other equity"]),
            ("Non-current Assets", "Balance Sheet", "Non-current assets.", ["non current assets"]),
            ("Non-current Liabilities", "Balance Sheet", "Non-current liabilities.", ["non current liabilities"]),
            ("Investing Cash Flow", "Cash Flow", "Net cash from investing activities.", ["cash flow from investing activities"]),
            ("Financing Cash Flow", "Cash Flow", "Net cash from financing activities.", ["cash flow from financing activities"]),
            ("Operating Cash Flow", "Cash Flow", "Net cash generated from operating activities.", ["operating cash flow", "cash flow from operating activities", "net cash generated from operating activities"]),
            ("Cash Generated from Operations", "Cash Flow", "Cash generated from operations before working capital/tax distinctions.", ["cash generated from operations"]),
            ("Capital Expenditure", "Cash Flow", "Capital expenditure / purchase of property, plant and equipment.", ["capital expenditure", "capex", "payments for purchase of property plant and equipment"]),
            ("R&D Expenditure", "Income Statement", "Research and development expenditure.", ["research and development expenditure", "r&d expenditure", "research spend"]),
            ("EBITDA Margin", "Ratio", "EBITDA as a percentage of revenue.", ["ebitda margin"]),
            ("PAT Margin", "Ratio", "Profit after tax as a percentage of revenue.", ["pat margin", "net profit margin"]),
            ("Gross Margin", "Ratio", "Gross profit as a percentage of revenue.", ["gross margin", "gross profit margin"]),
            ("Unmapped", "Review", "Source metric could not be mapped automatically.", [])
        ]
        for metric_name, category, description, aliases in canonical_seed:
            conn.execute(
                "INSERT OR IGNORE INTO canonical_metric_dictionary (canonical_metric, category, description, aliases_json) VALUES (?,?,?,?)",
                (metric_name, category, description, json.dumps(aliases))
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_company ON documents(company)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_company_period ON financial_facts(company, reporting_period)")

        # Canonicalize period labels and enforce one fact per document/metric/period.
        conn.execute("DROP INDEX IF EXISTS uq_fact_document_metric_period")
        fact_rows = conn.execute(
            "SELECT id, document_id, metric, reporting_period, confidence, statement_scope, statement_type, business_segment FROM financial_facts ORDER BY id"
        ).fetchall()
        def _period_key(value):
            label = re.sub(r"\s+", " ", str(value or "").strip().upper())
            label = re.sub(r"[-_]+", " ", label)
            label = re.sub(r"\s+", " ", label)
            q = re.search(r"\bQ([1-4])\s*FY\s*(\d{2,4})\b", label)
            if q:
                quarter, year = q.groups()
                return f"Q{quarter} FY{str(int(year) % 100).zfill(2)}"
            q = re.search(r"\bFY\s*(\d{2,4})\s*Q([1-4])\b", label)
            if q:
                year, quarter = q.groups()
                return f"Q{quarter} FY{str(int(year) % 100).zfill(2)}"
            h = re.search(r"\bH1\s*FY\s*(\d{2,4})\b|\bFY\s*(\d{2,4})\s*H1\b", label)
            if h:
                year = next(x for x in h.groups() if x)
                return f"H1 FY{str(int(year) % 100).zfill(2)}"
            fy = re.search(r"\bFY\s*(\d{2,4})\b", label)
            if fy:
                return f"FY{str(int(fy.group(1)) % 100).zfill(2)}"
            return label
        grouped = {}
        for row in fact_rows:
            canonical = _period_key(row["reporting_period"])
            conn.execute("UPDATE financial_facts SET reporting_period=? WHERE id=?", (canonical, row["id"]))
            grouped.setdefault((row["document_id"], row["metric"], canonical, row["statement_scope"] or "Unknown", row["statement_type"] or "Other", row["business_segment"] or "Unknown"), []).append(row)
        rank = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
        for duplicates in grouped.values():
            if len(duplicates) > 1:
                winner = max(duplicates, key=lambda row: (rank.get(str(row["confidence"] or "").upper(), 0), -row["id"]))
                values = {row["id"] for row in duplicates}
                numeric_values = conn.execute(
                    f"SELECT DISTINCT numeric_value FROM financial_facts WHERE id IN ({','.join('?' for _ in values)})",
                    tuple(values)
                ).fetchall()
                if len(numeric_values) > 1:
                    conn.execute(
                        "UPDATE financial_facts SET review_status='Needs review', confidence='Low' WHERE id=?",
                        (winner["id"],)
                    )
                conn.executemany(
                    "DELETE FROM financial_facts WHERE id=?",
                    [(row["id"],) for row in duplicates if row["id"] != winner["id"]]
                )
        conn.execute("DROP INDEX IF EXISTS uq_fact_document_metric_period")
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_fact_document_metric_period_scope_statement
            ON financial_facts(document_id, metric, reporting_period, statement_scope, statement_type, business_segment)
        """)


init_db()


def clean_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalized(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def safe_filename(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name)


def canonical_reporting_period(value):
    """Normalize Indian financial period labels to stable canonical labels."""
    label = re.sub(r"\s+", " ", str(value or "").strip().upper())
    label = re.sub(r"[-_]+", " ", label)
    label = re.sub(r"\s+", " ", label)
    match = re.search(r"\bQ([1-4])\s*FY\s*(\d{2,4})\b", label)
    if match:
        quarter, year = match.groups()
        return f"Q{quarter} FY{str(int(year) % 100).zfill(2)}"
    match = re.search(r"\bFY\s*(\d{2,4})\s*Q([1-4])\b", label)
    if match:
        year, quarter = match.groups()
        return f"Q{quarter} FY{str(int(year) % 100).zfill(2)}"
    for half in ("H1", "H2"):
        match = re.search(rf"\b{half}\s*FY\s*(\d{2,4})\b|\bFY\s*(\d{2,4})\s*{half}\b", label)
        if match:
            year = next(x for x in match.groups() if x)
            return f"{half} FY{str(int(year) % 100).zfill(2)}"
    match = re.search(r"\b9M\s*FY\s*(\d{2,4})\b|\bFY\s*(\d{2,4})\s*9M\b", label)
    if match:
        year = next(x for x in match.groups() if x)
        return f"9M FY{str(int(year) % 100).zfill(2)}"
    match = re.search(r"\bFY\s*(\d{2,4})\b", label)
    if match:
        return f"FY{str(int(match.group(1)) % 100).zfill(2)}"
    return label


def extract_pdf(data):
    """Native text + page geometry + OCR fallback + layout-aware table extraction."""
    page_results = []
    table_results = []
    methods = set()
    metadata = {}
    with fitz.open(stream=data, filetype="pdf") as pdf:
        metadata = pdf.metadata or {}
        total_pages = len(pdf)
        for page_index, page in enumerate(pdf):
            page_no = page_index + 1
            native = page.get_text("text", sort=True) or ""
            blocks = page.get_text("blocks", sort=True) or []
            block_text = "\n".join(str(b[4]) for b in blocks if len(b) > 4 and str(b[4]).strip())
            page_text = native.strip() or block_text.strip()
            method = "Native text" if len(page_text) >= 40 else "No usable native text"

            # OCR is applied only when the native text layer is absent or very sparse.
            if len(page_text) < 40 and pytesseract is not None and Image is not None:
                try:
                    pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                    image = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    ocr_text = pytesseract.image_to_string(image, config="--psm 3")
                    if len(ocr_text.strip()) > len(page_text):
                        page_text = ocr_text.strip()
                        method = "OCR"
                except Exception:
                    pass

            methods.add(method)
            # Reconstruct visual rows by baseline, not PyMuPDF block/line IDs.
            # Financial tables often store each numeric column in a separate PDF
            # text block; grouping by block ID therefore separates labels from values.
            positioned_words = []
            for word in page.get_text("words", sort=True) or []:
                if len(word) >= 8:
                    positioned_words.append({
                        "text": str(word[4]), "x0": float(word[0]), "x1": float(word[2]),
                        "y0": float(word[1]), "y1": float(word[3]),
                        "yc": (float(word[1]) + float(word[3])) / 2,
                    })
            positioned_words.sort(key=lambda w: (w["yc"], w["x0"]))
            layout_groups = []
            for word in positioned_words:
                # A 3-point baseline tolerance accommodates font/baseline variance
                # while keeping adjacent statement rows separate.
                if not layout_groups or abs(word["yc"] - layout_groups[-1]["yc"]) > 3.0:
                    layout_groups.append({"yc": word["yc"], "words": [word]})
                else:
                    group = layout_groups[-1]
                    group["words"].append(word)
                    group["yc"] = sum(w["yc"] for w in group["words"]) / len(group["words"])
            layout_lines = []
            for group in layout_groups:
                line_words = sorted(group["words"], key=lambda w: w["x0"])
                layout_lines.append({"text": " ".join(w["text"] for w in line_words), "words": line_words})
            page_results.append({
                "page": page_no, "text": page_text, "method": method, "layout_lines": layout_lines
            })

    # pdfplumber keeps row/column relationships where tables are detectable.
    if pdfplumber is not None:
        try:
            import io
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                for page_index, page in enumerate(pdf.pages):
                    for table_index, table in enumerate(page.extract_tables() or []):
                        rows = []
                        for row in table:
                            vals = [clean_text(v) for v in (row or [])]
                            if any(vals):
                                rows.append(vals)
                        if rows:
                            table_results.append({
                                "page": page_index + 1,
                                "table_index": table_index + 1,
                                "rows": rows,
                                "page_context": page.extract_text() or "",
                            })
        except Exception:
            pass

    full_text = "\n\n".join(
        f"[PAGE {p['page']}]\n{p['text']}" for p in page_results if p["text"]
    )
    return {
        "text": full_text,
        "pages": total_pages,
        "metadata": metadata,
        "page_results": page_results,
        "tables": table_results,
        "methods": sorted(methods),
    }


def company_candidates(filename, metadata, pages):
    """Score company identity using filename, PDF metadata, first pages and full text."""
    filename_text = normalized(Path(filename).stem)
    meta_text = normalized(" ".join(str(metadata.get(k) or "") for k in
                                    ["title", "subject", "author", "keywords"]))
    opening = normalized("\n".join(p["text"] for p in pages[:3]))
    body = normalized("\n".join(p["text"] for p in pages))
    names = list(COMPANY_HINTS.items())
    # Include previously confirmed user-created companies in the candidate catalogue.
    try:
        with db() as conn:
            existing = conn.execute("SELECT DISTINCT company FROM documents WHERE company IS NOT NULL").fetchall()
        for row in existing:
            name = clean_text(row["company"])
            if name and name not in [x[0] for x in names]:
                names.append((name, [name]))
    except Exception:
        pass

    results = []
    for company, aliases in names:
        score = 0
        evidence = []
        for alias in set(aliases + [company]):
            term = normalized(alias)
            if len(term) < 4:
                continue
            pattern = r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])"
            counts = [
                len(re.findall(pattern, filename_text)),
                len(re.findall(pattern, meta_text)),
                len(re.findall(pattern, opening)),
                len(re.findall(pattern, body)),
            ]
            weights = [30, 25, 20, 4]
            score += sum(min(c, 3) * w for c, w in zip(counts, weights))
            for count, label in zip(counts, ["filename", "PDF metadata", "opening pages", "full document"]):
                if count and label not in evidence:
                    evidence.append(label)
        if score:
            results.append({"company": company, "score": score, "evidence": evidence})
    # Fallback for a new company not yet present in the alias catalogue.
    # Prefer an explicit company-name label, then a legal entity suffix in the opening pages.
    if not results:
        opening_raw = "\n".join(p["text"] for p in pages[:4])
        metadata_raw = " ".join(str(metadata.get(k) or "") for k in ["title", "subject", "author"])
        candidates = []
        explicit = re.search(
            r"(?:company name|name of the company|corporate name)\s*[:：-]\s*([A-Z][A-Za-z0-9&.,'() -]{2,90})",
            opening_raw, re.I
        )
        if explicit:
            candidates.append(clean_text(explicit.group(1)).splitlines()[0][:90])
        legal = re.search(
            r"\b([A-Z][A-Za-z0-9&.,'() -]{2,75}?(?:Limited|Ltd\.?|Inc\.?|Corporation|Corp\.?|PLC|LLP))\b",
            opening_raw
        )
        if legal:
            candidates.append(clean_text(legal.group(1)))
        for candidate in candidates:
            candidate = re.sub(r"\s+", " ", candidate).strip(" .,:;-")
            if len(candidate) >= 4:
                results.append({"company": candidate, "score": 22, "evidence": ["opening pages; generic legal-entity match"]})
                break
        if not results and clean_text(metadata_raw):
            title_candidate = clean_text(metadata_raw)[:90]
            if len(title_candidate) >= 4:
                results.append({"company": title_candidate, "score": 8, "evidence": ["PDF metadata; low-confidence title hint"]})
    return sorted(results, key=lambda x: x["score"], reverse=True)


def period_candidates(filename, metadata, pages):
    """Find period candidates across filename, PDF metadata, headings and all page text."""
    # A statement heading on the opening pages is more authoritative than a
    # filename, which may be stale or incorrectly named (e.g. Q2FY26 vs Sep-2026).
    sources = [
        # Explicit filename period is authoritative; the first page and table
        # headers are the next-best evidence, followed by metadata/body references.
        ("Filename", Path(filename).stem, 10000),
        ("First page / table header", (pages[0].get("text") or "") if pages else "", 500),
        ("PDF metadata", " ".join(str(metadata.get(k) or "") for k in ["title", "subject", "keywords"]), 100),
        ("Document text", "\n".join(p["text"] for p in pages[:3]), 10),
    ]
    found = []
    for page in pages[:3]:
        for line in (page.get("text") or "").splitlines():
            if re.search(r"\b(quarter|three months)\b", line, re.I) and re.search(r"\bended\b", line, re.I):
                # Indian results headings often say "three months and six months ended".
                # The document identity is the standalone quarter; cumulative YTD
                # periods are assigned later from each table column header.
                quarter_line = line
                # Normalize ordinal-quarter + cumulative-period headings. For
                # document identity, derive the standalone quarter from the
                # quarter-end date, not the half-year duration in the same heading.
                quarter_line = re.sub(
                    r"\\b(?:first|1st|second|2nd|third|3rd|fourth|4th)\\s+quarter\\b",
                    "quarter", quarter_line, flags=re.I
                )
                quarter_line = re.sub(
                    r"\\b(?:three months|quarter)\\s+and\\s+(?:six months|half[- ]year)\\b",
                    "quarter", quarter_line, flags=re.I
                )
                detected = indian_period_from_header(quarter_line, None)
                if detected and re.match(r"Q[1-4]\s+FY", detected):
                    found.append({
                        "period": detected,
                        "source": "Opening statement heading",
                        "weight": 500,
                        "evidence": clean_text(line),
                    })
    patterns = [
        (r"\bFY\s*(20\d{2})\s*[-/]?\s*Q\s*([1-4])\b", "fyq"),
        (r"\bQ\s*([1-4])\s*[-/]?\s*FY\s*(\d{2,4})\b", "qfy"),
        (r"\bFY\s*(20\d{2})\s*[-/]\s*(\d{2,4})\b", "fy_range"),
        (r"\bFY\s*(20\d{2})\b", "fy"),
        (r"\bFY\s*(\d{2})\s*[-/]?\s*Q\s*([1-4])\b", "short_fyq"),
        (r"\bquarter ended\s+(\d{1,2})\s+([A-Za-z]{3,9})\s+(20\d{2})\b", "date1"),
        (r"\bperiod ended\s+([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(20\d{2})\b", "date2"),
    ]
    months = {m.lower(): i for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June",
         "July", "August", "September", "October", "November", "December"], 1)}
    months.update({k[:3]: v for k, v in list(months.items())})

    for source_name, source_text, weight in sources:
        for pattern, kind in patterns:
            for match in re.finditer(pattern, source_text, flags=re.I):
                g = match.groups()
                label = None
                if kind == "fyq":
                    label = f"FY{g[0][-2:]} Q{g[1]}"
                elif kind == "qfy":
                    label = f"Q{g[0]} FY{str(int(g[1]) % 100).zfill(2)}"
                elif kind == "short_fyq":
                    label = f"FY{g[0]} Q{g[1]}"
                elif kind == "fy":
                    label = f"FY {g[0]}"
                elif kind == "fy_range":
                    end = g[1]
                    end_year = int(end) if len(end) == 4 else (int(g[0]) // 100) * 100 + int(end)
                    label = f"FY {end_year}"
                elif kind in ("date1", "date2"):
                    month_token = g[1] if kind == "date1" else g[0]
                    year = int(g[2])
                    month = months.get(month_token.lower()[:3])
                    if month:
                        quarter = ((month - 4) % 12) // 3 + 1
                        fy_end = year + 1 if month >= 4 else year
                        label = f"FY{str(fy_end)[-2:]} Q{quarter}"
                if label:
                    found.append({"period": label, "source": source_name, "weight": weight,
                                  "evidence": clean_text(match.group(0))})
    # Keep unique period labels, accumulating independent source support.
    merged = {}
    for item in found:
        key = item["period"]
        if key not in merged:
            merged[key] = {"period": key, "score": 0, "sources": [], "evidence": []}
        merged[key]["score"] += item["weight"]
        if item["source"] not in merged[key]["sources"]:
            merged[key]["sources"].append(item["source"])
        if item["evidence"] not in merged[key]["evidence"]:
            merged[key]["evidence"].append(item["evidence"])
    return sorted(merged.values(), key=lambda x: x["score"], reverse=True)


def detect_doc_type(filename, text):
    sample = (Path(filename).stem + " " + (text or "")[:12000]).lower()
    rules = [
        ("Annual Report", ["annual report", "directors' report", "independent auditor"]),
        ("Quarterly Results", ["quarterly results", "financial results", "quarter ended"]),
        ("Investor Presentation", ["investor presentation", "earnings presentation"]),
        ("Earnings Transcript", ["earnings call transcript", "conference call transcript"]),
        ("Press Release", ["press release", "media release"]),
        ("Financial Statements", ["statement of profit and loss", "balance sheet", "cash flow statement"]),
    ]
    for doc_type, terms in rules:
        if sum(term in sample for term in terms) >= 1:
            return doc_type
    return "Other / Not sure"


def parse_number(value):
    raw = clean_text(value).replace(",", "").replace("₹", "").replace("$", "")
    # Indian financial PDFs sometimes split a single number across adjacent
    # tokens: "2 617.06" -> 2617.06. Do not extract the first number from a
    # cell containing several values (e.g. "538.0 (84.2) 4,952.1").
    raw = re.sub(r"(?<=\d)\s+(?=\d)", "", raw).strip()
    if raw in {"", "-", "—", "–"}:
        return None
    if not re.fullmatch(r"(?:\(?-?\d+(?:\.\d+)?\)?|\(?-?\d+(?:\.\d+)?\)?%)", raw):
        return None
    try:
        return float(raw.replace("(", "-").replace(")", "").replace("%", ""))
    except ValueError:
        return None


def extract_financial_facts(page_results, tables, reporting_period):
    """Reconstruct financial facts from table rows and their column headers."""
    facts = []
    seen = set()

    def period_from_header(header, fallback):
        # Use date + duration semantics; filename/document period is only fallback.
        return indian_period_from_header(header, fallback)

    def classify_statement_context(context, metric=None):
        return engine_classify_scope(context), engine_classify_statement(context, metric)

    def add(metric, value, page, evidence, confidence, period, unit=None, currency=None,
            statement_scope="Unknown", statement_type="Other", business_segment="Unknown"):
        raw = clean_text(value)
        numeric = parse_number(raw)
        if numeric is None:
            return
        ev = clean_text(evidence)
        detected_currency, detected_unit = detect_currency_unit(ev)
        inferred_currency = currency or detected_currency
        inferred_unit = unit or detected_unit
        canonical_period = canonical_reporting_period(period or reporting_period)
        key = (metric, canonical_period, statement_scope, statement_type, business_segment)
        if key in seen:
            existing = next((item for item in facts
                             if (item["metric"], item["period"], item.get("statement_scope", "Unknown"), item.get("statement_type", "Other"), item.get("business_segment", "Unknown")) == key), None)
            if existing and abs(existing["numeric_value"] - numeric) > 0.000001:
                # Coordinate-aware row reconstruction is more reliable than a
                # flattened table when column headers span multiple rows.
                if ev.startswith("Layout row:") and not existing["evidence"].startswith("Layout row:"):
                    existing.update({
                        "reported_value": raw, "numeric_value": numeric,
                        "unit": inferred_unit or existing["unit"],
                        "currency": inferred_currency or existing["currency"],
                        "page": page, "evidence": ev[:600],
                        "confidence": "Medium", "review_status": "Pending review",
                    })
                elif not existing["evidence"].startswith("Layout row:"):
                    existing["review_status"] = "Needs review"
                    existing["confidence"] = "Low"
                    existing["evidence"] = (
                        existing["evidence"] + f" | Conflicting value also extracted: {raw} ({ev[:180]})"
                    )[:600]
            return
        seen.add(key)
        facts.append({
            "metric": metric, "reported_value": raw, "numeric_value": numeric,
            "unit": inferred_unit, "currency": inferred_currency,
            "period": canonical_period, "page": page,
            "evidence": ev[:600], "confidence": confidence,
            "statement_scope": statement_scope, "statement_type": statement_type,
            "business_segment": business_segment,
            "review_status": "Pending review",
        })

    def metric_for(label):
        n = normalized(label)
        # Indian financial statements commonly prefix rows with section numerals
        # (I, V, VII, XII, XVII). Remove the marker before matching the metric.
        n = re.sub(r"^(?:i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii|xiii|xiv|xv|xvi|xvii|xviii|xix|xx)\s+", "", n)
        # PDF extraction sometimes renders EPS row markers as "al Basic EPS"
        # and "bl Diluted EPS". Strip only these known prefixes.
        n = re.sub(r"^(?:a|al|b|bl) (?=(?:basic|diluted) eps)", "", n)
        # Keep statement sections distinct: non-current rows must not be
        # classified as current balance-sheet metrics by substring matching.
        if n.startswith(("non current assets", "non current liabilities")):
            return None
        if n.startswith(("non current borrowings", "noncurrent borrowings")):
            return "Non-current Borrowings"
        # A row mentioning associates' net profit before tax is not PBT.
        if n.startswith("profit") and "before share of" in n:
            return None
        if n.startswith(("profit", "loss")) and "before tax" in n:
            return "Profit Before Tax"
        if n.startswith(("profit after tax", "net profit after tax", "net profit loss after tax",
                         "net profit loss after taxes", "profit for the period",
                         "profit for the year")):
            return "Profit After Tax"
        # EPS is often printed as a short standalone row label in investor presentations.
        if n.startswith(("eps ", "eps(", "eps (")) or n == "eps":
            return "EPS"
        # Specific labels must win before broad aliases.
        rules = [
            ("Revenue", ["revenue from operations", "total revenue", "revenue"]),
            ("Total Income", ["total income"]),
            ("Profit Before Tax", ["profit before tax", "profit/(loss) before tax", "profit / (loss) before tax"]),
            ("Profit After Tax", ["net profit/(loss) after tax", "net profit / (loss) after tax", "profit after tax", "profit for the period"]),
            ("EPS", ["basic eps", "diluted eps", "earnings per equity share"]),
            ("Operating Cash Flow", ["net cash generated from operating activities", "net cash from operating activities"]),
            ("Depreciation & Amortisation", ["depreciation amortisation and impairment charge", "depreciation and amortisation", "depreciation amortisation"]),
            ("Cash Generated from Operations", ["cash generated from operations"]),
            ("EBITDA", ["ebitda"]),
            ("Finance Costs", ["finance costs"]),
            ("Total Assets", ["total assets"]),
            ("Current Assets", ["current assets"]),
            ("Total Equity", ["total equity"]),
            ("Total Liabilities", ["total liabilities"]),
            ("Current Liabilities", ["current liabilities"]),
            ("Current Borrowings", ["current borrowings"]),
            ("Non-current Borrowings", ["non current borrowings", "noncurrent borrowings"]),
            ("Borrowings", ["borrowings", "total debt"]),
            ("Cash & Cash Equivalents", ["cash cash equivalents", "cash equivalents"]),
            ("Capital Expenditure", ["payments for purchase of property plant and equipment"]),
        ]
        for metric, aliases in rules:
            if any(n.startswith(normalized(x)) for x in aliases):
                return metric
        for metric, aliases in METRICS.items():
            if any(n.startswith(normalized(x)) for x in aliases):
                return metric
        return None

    # Parse each detected table as a matrix. Header rows establish period per value column.
    for table in tables:
        rows = table.get("rows", [])
        if not rows:
            continue
        page = table.get("page", 1)
        # Keep all stacked header rows (e.g. "Three months ended" on one row
        # and Sep 30, 2025 / Sep 30, 2024 on the next) until the first metric row.
        header_rows = []
        for candidate_row in rows[:5]:
            candidate_label = clean_text(candidate_row[0]) if candidate_row else ""
            if metric_for(candidate_label):
                break
            header_rows.append(candidate_row)
        if not header_rows:
            header_rows = rows[:1]
        width = max((len(r) for r in rows), default=0)
        headers = []
        for col in range(width):
            headers.append(" ".join(clean_text(r[col]) for r in header_rows if col < len(r) and clean_text(r[col])))
        unit_context = " ".join(
            [clean_text(table.get("page_context", ""))] +
            [clean_text(cell) for row in rows[:5] for cell in row if cell]
        )
        table_currency, table_unit = detect_currency_unit(unit_context)
        table_scope, table_statement = classify_statement_context(unit_context)
        table_segments = detect_business_segments(unit_context)
        table_segment = table_segments[0] if len(table_segments) == 1 else "Unknown"

        expanded_rows = []
        for original_row in rows:
            if len(original_row) > 1 and any("\n" in str(cell or "") for cell in original_row):
                split_cells = [str(cell or "").splitlines() for cell in original_row]
                height = max(len(cell_lines) for cell_lines in split_cells)
                for line_index in range(height):
                    expanded_rows.append([cell_lines[line_index].strip() if line_index < len(cell_lines) else "" for cell_lines in split_cells])
            else:
                expanded_rows.append(original_row)
        for row_index, row in enumerate(expanded_rows):
            if not row:
                continue
            label = clean_text(row[0])
            metric = metric_for(label)
            if not metric or normalized(label) in ("particulars", "expenses", "assets", "liabilities"):
                continue
            # Skip header rows; only numeric cells in the value columns become facts.
            if row_index < 2 and not re.search(r"\d", label):
                continue
            for col_index, cell in enumerate(row[1:], start=1):
                cell_text = clean_text(cell)
                # A single table cell must represent exactly one numeric fact.
                # Reject footnote-only markers and cells that contain several
                # neighbouring column values instead of silently taking value 1.
                if not cell_text or cell_text in {"(1)", "(2)", "(3)", "(4)", "(5)", "(6)", "(7)", "(8)", "(9)"} or parse_number(cell_text) is None:
                    continue
                header = headers[col_index] if col_index < len(headers) else ""
                period_header = header
                # Cash-flow statements in interim results commonly show
                # "For the period ended" values, which are cumulative YTD,
                # not standalone quarterly cash flows.
                if table_statement == "Cash Flow" and re.search(r"\bperiod ended\b", header, re.I):
                    period_header = re.sub(r"\bperiod ended\b", "year to date period ended", header, flags=re.I)
                period = period_from_header(period_header, reporting_period)
                if period == reporting_period and not header:
                    period = reporting_period
                evidence = f"{label} | {cell} | Column: {header} | Table unit: {table_unit or 'not detected'}"
                row_unit = "INR/share" if metric == "EPS" else table_unit
                row_currency = "INR" if metric == "EPS" else table_currency
                effective_statement = classify_statement_context(unit_context, metric)[1]
                column_segment = detect_business_segment(header)
                if column_segment == "Unknown":
                    column_segment = table_segment
                add(metric, cell, page, evidence, "High", period, row_unit, row_currency,
                    table_scope, effective_statement, column_segment)

    # Coordinate-based line fallback for tables that pdfplumber collapses into a single cell.
    # Use PyMuPDF word coordinates to group text into visual rows and retain x-position order.
    for page_data in page_results:
        page_no = page_data["page"]
        layout_lines = page_data.get("layout_lines") or []
        lines = [clean_text(x.get("text", "")) for x in layout_lines]
        if not lines:
            lines = [clean_text(x) for x in page_data["text"].splitlines()]
        page_context = " ".join([page_data.get("text", "")] + lines[:15])
        page_currency, page_unit = detect_currency_unit(page_context)
        page_scope, page_statement = classify_statement_context(page_context)
        page_intro = normalized("\n".join((page_data.get("text") or "").splitlines()[:24]))
        page_segment = detect_business_segment(page_intro)
        page_is_cashflow = "cash flow from operating activities" in page_context.lower()
        existing_metric_periods = {(f["metric"], f["period"]) for f in facts if f["page"] == page_no}

        # Build period anchors from date-bearing visual header rows. The x-position
        # lets us associate comparative values with the correct date column.
        period_anchors = []
        for visual_line in layout_lines:
            words = sorted(visual_line.get("words", []), key=lambda w: w["x0"])
            if not words:
                continue
            # Give every date in a multi-date header its own horizontal anchor.
            pieces, spans, cursor = [], [], 0
            for word in words:
                token = clean_text(word.get("text", ""))
                if not token:
                    continue
                if pieces:
                    cursor += 1
                start, end = cursor, cursor + len(token)
                pieces.append(token)
                spans.append((start, end, word))
                cursor = end
            joined = " ".join(pieces)
            date_pattern = re.compile(
                r"\b(?:(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|"
                r"Dec(?:ember)?)\s+\d{1,2},?\s+20\d{2}|"
                r"\d{1,2}\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|"
                r"Dec(?:ember)?)[,\s]+20\d{2}|\d{1,2}[./-]\d{1,2}[./-]20\d{2})\b", re.I
            )
            for date_match in date_pattern.finditer(joined):
                matched_words = [w for start, end, w in spans
                                 if start < date_match.end() and end > date_match.start()]
                if not matched_words:
                    continue
                date_text = date_match.group(0)
                date_y = sum(w["y0"] + w["y1"] for w in matched_words) / (2 * len(matched_words))
                date_x = (min(w["x0"] for w in matched_words) + max(w["x1"] for w in matched_words)) / 2
                duration_candidates = []
                duration_re = re.compile(
                    r"\b(three months|3 months|six months|6 months|nine months|9 months|"
                    r"year to date|year-to-date|year ended|twelve months|12 months|"
                    r"half year|half-year|annual|quarter ended|period ended|as at)\b",
                    re.I
                )
                for candidate in layout_lines:
                    candidate_words = candidate.get("words", [])
                    if not candidate_words or not duration_re.search(candidate.get("text", "")):
                        continue
                    candidate_y = sum(w["y0"] + w["y1"] for w in candidate_words) / (2 * len(candidate_words))
                    if abs(candidate_y - date_y) <= 30:
                        candidate_x = (min(w["x0"] for w in candidate_words) + max(w["x1"] for w in candidate_words)) / 2
                        duration_candidates.append((abs(candidate_x - date_x), candidate.get("text", "")))
                nearest_duration = min(duration_candidates, key=lambda item: item[0])[1] if duration_candidates else ""
                if page_is_cashflow and re.search(r"\bperiod ended\b", nearest_duration, re.I):
                    nearest_duration = re.sub(r"\bperiod ended\b", "year to date period ended", nearest_duration, flags=re.I)
                header_context = " ".join([nearest_duration, date_text])
                detected_period = period_from_header(header_context, None)
                if detected_period:
                    center = (min(w["x0"] for w in matched_words) + max(w["x1"] for w in matched_words)) / 2
                    period_anchors.append((center, detected_period))

        balance_section = ""
        for visual_line in layout_lines:
            line_text = clean_text(visual_line.get("text", ""))
            normalized_line = normalized(line_text)
            if "non current liabilities" in normalized_line or "non current liabilities" in normalized_line.replace("-", " "):
                balance_section = "noncurrent"
            elif "current liabilities" in normalized_line and "non current liabilities" not in normalized_line:
                balance_section = "current"
            # Layout fallback must only accept a financial row label at the
            # beginning of a visual line. Substring matching turns auditor
            # narrative such as "... total revenue of Rs..." into fake facts.
            lower_line = line_text.lower()
            if re.search(r"\b(as at|year[- ]to[- ]date|respectively|included in|reflects|whose|subsidiaries|auditors|for the quarter)\b", lower_line):
                continue
            metric = metric_for(line_text)
            # Cash-flow reconciliation rows repeat P&L labels (for example,
            # finance costs and pre-associate profit). They are adjustments,
            # not additional P&L facts, so do not merge them into the same key.
            if page_is_cashflow and metric in {
                "Finance Costs", "Profit Before Tax", "Profit After Tax",
                "Revenue", "Total Income", "EPS", "EBITDA",
                "Total Assets", "Current Assets", "Total Equity", "Total Liabilities",
                "Current Liabilities", "Current Borrowings", "Non-current Borrowings",
                "Borrowings", "Cash & Cash Equivalents"
            }:
                continue
            if metric == "Borrowings":
                if balance_section == "noncurrent":
                    metric = "Non-current Borrowings"
                elif balance_section == "current":
                    metric = "Current Borrowings"
            if not metric:
                continue
            words = sorted(visual_line.get("words", []), key=lambda w: w.get("x0", 0))
            # Skip narrative paragraphs and note disclosures. A layout fact
            # must be a recognised financial statement row, not a sentence that
            # happens to mention a metric name.
            layout_label = re.sub(
                r"^(?:i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii|xiii|xiv|xv|xvi|xvii|xviii|xix|xx)\s+",
                "", normalized(line_text)
            )
            if not re.match(r"^(?:revenue|total revenue|total income|gross margin|gross margins|ebitda|ebitda margin|ebitda margins|profit|loss|net profit|basic eps|diluted eps|earnings per (?:equity )?share|finance costs|depreciation|total assets|current assets|total equity|total liabilities|current liabilities|borrowings|cash and cash equivalents|net cash|cash generated)", layout_label):
                continue
            raw_tokens = []
            for word in words:
                token = clean_text(word.get("text", ""))
                if re.fullmatch(r"\(?-?\d[\d,]*(?:\.\d+)?\)?", token):
                    raw_tokens.append((float(word["x0"] + word["x1"]) / 2, token))
            # PDF text layout sometimes splits a thousands-group across adjacent words.
            value_words = []
            index = 0
            while index < len(raw_tokens):
                x_center, token = raw_tokens[index]
                if (index + 1 < len(raw_tokens)
                        and re.fullmatch(r"\d{1,3}", token)
                        and re.fullmatch(r"\d{3}(?:\.\d+)?", raw_tokens[index + 1][1])):
                    next_center, next_token = raw_tokens[index + 1]
                    value_words.append(((x_center + next_center) / 2, token + next_token))
                    index += 2
                else:
                    value_words.append((x_center, token))
                    index += 1
            if not value_words:
                continue
            # Standard Indian quarterly-results P&L tables commonly contain six
            # value columns: current quarter, previous quarter, comparable prior-year
            # quarter, current YTD, prior-year YTD, and previous FY. Coordinate
            # anchors can collapse multi-row headers to a bare date and incorrectly
            # label quarter values as FY27/FY26. For this well-defined six-column
            # layout, preserve the column order and derive the period sequence from
            # the document's confirmed quarter.
            six_column_periods = None
            period_match = re.fullmatch(r"Q([1-4])\s+FY(\d{2})", str(reporting_period or "").strip(), re.I)
            # Common Indian earnings-presentation layout: Q current, Q previous,
            # QoQ %, prior-year Q, YoY %, current H1, prior-year H1, YoY %.
            # Percentage-change columns are not financial-period facts.
            if period_match and not page_is_cashflow and len(value_words) in (5, 8):
                quarter_num, fy_num = int(period_match.group(1)), int(period_match.group(2))
                q_prev = f"Q{quarter_num - 1} FY{fy_num:02d}" if quarter_num > 1 else f"Q{quarter_num} FY{(fy_num - 1) % 100:02d}"
                q_prior = f"Q{quarter_num} FY{(fy_num - 1) % 100:02d}"
                h1_current = f"H1 FY{fy_num:02d}"
                h1_prior = f"H1 FY{(fy_num - 1) % 100:02d}"
                periods_five = [reporting_period, q_prev, q_prior, h1_current, h1_prior]
                if len(value_words) == 5:
                    six_column_periods = periods_five
                else:
                    six_column_periods = [reporting_period, q_prev, None, q_prior, None, h1_current, h1_prior, None]
            if len(value_words) == 6 and period_match and not page_is_cashflow:
                quarter_num, fy_num = int(period_match.group(1)), int(period_match.group(2))
                prior_fy = f"FY{(fy_num - 1) % 100:02d}"
                prior_quarter = f"Q{quarter_num - 1} FY{fy_num:02d}" if quarter_num > 1 else None
                prior_year_quarter = f"Q{quarter_num} {prior_fy}"
                ytd_label = {1: "Q1", 2: "H1", 3: "9M", 4: "FY"}[quarter_num]
                prior_ytd_label = {1: "Q1", 2: "H1", 3: "9M", 4: "FY"}[quarter_num]
                current_ytd = f"{ytd_label} FY{fy_num:02d}"
                prior_ytd = f"{prior_ytd_label} {prior_fy}"
                six_column_periods = [
                    reporting_period, prior_quarter or reporting_period,
                    prior_year_quarter, current_ytd, prior_ytd, prior_fy
                ]
            for value_index, (x_center, token) in enumerate(value_words):
                if six_column_periods:
                    period = six_column_periods[value_index]
                    if period is None:
                        continue
                elif x_center is not None and period_anchors:
                    nearest = min(period_anchors, key=lambda anchor: abs(anchor[0] - x_center))
                    period = nearest[1]
                else:
                    period = reporting_period if len(value_words) == 1 and not page_is_cashflow else None
                if period:
                    row_unit = "INR/share" if metric == "EPS" else page_unit
                    row_currency = "INR" if metric == "EPS" else page_currency
                    add(metric, token, page_no, "Layout row: " + line_text,
                        "Medium" if period_anchors else "Low",
                        period, row_unit, row_currency, page_scope, page_statement, page_segment)

    return facts


def extraction_score(company, period, pages, text, tables, facts):
    """Measure core-metric coverage, not merely whether one fact was found."""
    expected = {"Revenue", "EBITDA", "Profit After Tax", "EPS", "Gross Margin"}
    found = {str(f.get("metric") or "") for f in facts}
    matched = expected & found
    parts = {
        "Company identified": 15 if company else 0,
        "Reporting period identified": 15 if period else 0,
        "Readable content": 15 if len(text.strip()) >= 500 else (5 if text.strip() else 0),
        "Layout / tables captured": 10 if tables else 0,
        "Core metric coverage": round(45 * len(matched) / len(expected)),
    }
    return min(100, sum(parts.values())), {
        **parts, "Expected core metrics": len(expected),
        "Core metrics found": len(matched),
        "Core coverage percent": round(100 * len(matched) / len(expected)),
        "Missing core metrics": sorted(expected - found),
    }


def save_document(upload, analysis, company, fiscal_year, quarter, reporting_period, doc_type):
    digest = hashlib.sha256(upload.getvalue()).hexdigest()
    with db() as conn:
        existing = conn.execute("SELECT id FROM documents WHERE source_hash=?", (digest,)).fetchone()
        if existing:
            return int(existing["id"]), True
        stored = UPLOADS / f"{digest[:16]}_{safe_filename(upload.name)}"
        stored.write_bytes(upload.getvalue())
        score, _ = extraction_score(company, reporting_period, analysis["page_results"],
                                    analysis["text"], analysis["tables"], analysis["facts"])
        cur = conn.execute("""
            INSERT INTO documents (
                filename, stored_path, company, fiscal_year, quarter, reporting_period,
                doc_type, pages, characters, extraction_method, company_evidence,
                period_evidence, metadata_json, extracted_text, tables_json,
                extraction_score, source_hash, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            upload.name, str(stored.relative_to(ROOT)), company, fiscal_year, quarter,
            reporting_period, doc_type, analysis["pages"], len(analysis["text"]),
            ", ".join(analysis["methods"]), analysis["company_evidence"],
            analysis["period_evidence"], json.dumps(analysis["metadata"], default=str),
            analysis["text"], json.dumps(analysis["tables"], ensure_ascii=False),
            score, digest, datetime.now().isoformat(timespec="seconds")
        ))
        doc_id = cur.lastrowid
        for fact in analysis["facts"]:
            conn.execute("""
                INSERT OR IGNORE INTO financial_facts (
                    document_id, company, metric, reported_value, numeric_value,
                    unit, currency, reporting_period, page_number, evidence,
                    confidence, review_status, statement_scope, statement_type, business_segment, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                doc_id, company, fact["metric"], fact["reported_value"],
                fact["numeric_value"], fact["unit"], fact["currency"],
                fact.get("period") or reporting_period, fact["page"], fact["evidence"],
                fact["confidence"], fact.get("review_status", "Pending review"),
                fact.get("statement_scope", "Unknown"), fact.get("statement_type", "Other"),
                fact.get("business_segment", "Unknown"),
                datetime.now().isoformat(timespec="seconds")
            ))
        return int(doc_id), False


def load_documents():
    with db() as conn:
        return pd.read_sql_query("SELECT * FROM documents ORDER BY created_at DESC", conn)


def build_metric_alias_lookup(conn):
    lookup = {}
    for row in conn.execute("SELECT canonical_metric, aliases_json FROM canonical_metric_dictionary"):
        canonical = row["canonical_metric"]
        lookup[normalized(canonical)] = canonical
        for alias in json.loads(row["aliases_json"] or "[]"):
            lookup[normalized(alias)] = canonical
    return lookup


def normalize_financial_value(value, unit, metric):
    """Normalize monetary values to millions only when the source scale is explicit."""
    if value is None or pd.isna(value):
        return None, None, "Missing numeric value"
    label = normalized(unit)
    metric_label = normalized(metric)
    if "margin" in metric_label or "%" in str(unit or "") or "percent" in label:
        return float(value), "%", None
    if metric_label == "eps" or "per share" in label:
        return float(value), unit or "per share", None
    if any(token in label for token in ["share", "units", "number"]):
        return float(value), unit, None
    normalized_value = scale_to_millions(float(value), unit)
    if normalized_value is None:
        return None, "Millions", "Monetary scale not explicit; needs validation"
    return normalized_value, "Millions", None


def build_enrichment_summary(company, processed, issues):
    """Summarise the completed run for the persistent UI confirmation."""
    with db() as conn:
        summary = conn.execute(
            """SELECT
                   COUNT(*) AS facts_total,
                   SUM(CASE WHEN e.canonical_metric <> 'Unmapped' THEN 1 ELSE 0 END) AS mapped,
                   SUM(CASE WHEN e.normalized_value IS NOT NULL THEN 1 ELSE 0 END) AS normalized,
                   SUM(CASE WHEN e.inr_value IS NOT NULL THEN 1 ELSE 0 END) AS inr_ready,
                   SUM(CASE WHEN COALESCE(e.validation_flags, '[]') NOT IN ('[]', '') THEN 1 ELSE 0 END) AS flagged,
                   SUM(CASE WHEN e.validation_flags LIKE '%Historical FX rate required%' THEN 1 ELSE 0 END) AS fx_pending
               FROM financial_facts f
               JOIN documents d ON d.id=f.document_id
               LEFT JOIN enriched_financial_facts e ON e.raw_fact_id=f.id
               WHERE d.company=?""", (company,)
        ).fetchone()
        document_count = conn.execute("SELECT COUNT(*) FROM documents WHERE company=?", (company,)).fetchone()[0]
    total = int(summary["facts_total"] or 0)
    return {
        "company": company, "documents": int(document_count or 0),
        "facts_total": total, "mapped": int(summary["mapped"] or 0),
        "normalized": int(summary["normalized"] or 0),
        "inr_ready": int(summary["inr_ready"] or 0),
        "flagged": int(summary["flagged"] or 0),
        "fx_pending": int(summary["fx_pending"] or 0),
        "status": ("No financial facts found" if total == 0 else ("Already enriched" if processed == 0 else "Enriched")),
        "facts_processed": int(processed or 0)
    }


def enrich_company(company):
    """Build the derived layer once per raw fact; source facts are never modified."""
    now = datetime.now().isoformat(timespec="seconds")
    processed = 0
    issues = 0
    with db() as conn:
        alias_lookup = build_metric_alias_lookup(conn)
        documents = conn.execute("SELECT id FROM documents WHERE company=?", (company,)).fetchall()
        for document in documents:
            doc_issues = 0
            all_fact_count = conn.execute(
                "SELECT COUNT(*) FROM financial_facts WHERE document_id=?", (document["id"],)
            ).fetchone()[0]
            facts = conn.execute(
                """SELECT f.id, f.metric, f.numeric_value, f.unit, f.currency
                   FROM financial_facts f
                   LEFT JOIN enriched_financial_facts e ON e.raw_fact_id=f.id
                   WHERE f.document_id=? AND e.raw_fact_id IS NULL
                   ORDER BY f.id""",
                (document["id"],)
            ).fetchall()
            # Previously enriched facts are never recomputed; keep validation flags intact.
            if not facts:
                conn.execute(
                    "UPDATE documents SET enrichment_status=? WHERE id=?",
                    ("Enriched" if all_fact_count else "Extracted", document["id"])
                )
                continue
            for fact in facts:
                flags = []
                canonical = alias_lookup.get(normalized(fact["metric"]))
                if not canonical:
                    flags.append("Unmapped metric")
                    canonical = "Unmapped"
                value, normalized_unit, unit_issue = normalize_financial_value(
                    fact["numeric_value"], fact["unit"], fact["metric"]
                )
                if unit_issue:
                    flags.append(unit_issue)
                currency = clean_text(fact["currency"]).upper() or None
                inr_value = None
                if currency == "INR" and value is not None:
                    inr_value = value
                elif currency and currency != "INR":
                    flags.append("Historical FX rate required; INR equivalent not calculated")
                elif value is not None:
                    flags.append("Source currency not identified")
                status = "Needs validation" if flags else "Auto-mapped"
                conn.execute(
                    """INSERT INTO enriched_financial_facts
                       (raw_fact_id, canonical_metric, mapping_status, mapping_method,
                        normalized_value, normalized_unit, source_currency, inr_value,
                        fx_rate, fx_rate_date, fx_source, validation_flags, enriched_at, created_at)
                       VALUES (?, ?, ?, 'Deterministic alias', ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?)
                       ON CONFLICT(raw_fact_id) DO UPDATE SET
                         canonical_metric=excluded.canonical_metric,
                         mapping_status=excluded.mapping_status,
                         mapping_method=excluded.mapping_method,
                         normalized_value=excluded.normalized_value,
                         normalized_unit=excluded.normalized_unit,
                         source_currency=excluded.source_currency,
                         inr_value=excluded.inr_value,
                         fx_rate=excluded.fx_rate,
                         fx_rate_date=excluded.fx_rate_date,
                         fx_source=excluded.fx_source,
                         validation_flags=excluded.validation_flags,
                         enriched_at=excluded.enriched_at""",
                    (fact["id"], canonical, status, value, normalized_unit, currency,
                     inr_value, json.dumps(flags), now, now)
                )
                processed += 1
                if flags:
                    issues += 1
                    doc_issues += 1
            # Enrichment completion and validation findings are separate statuses.
            conn.execute(
                "UPDATE documents SET enrichment_status=? WHERE id=?",
                ("Enriched" if all_fact_count else "Extracted", document["id"])
            )
    return processed, issues


def company_health_status(metric, value):
    """Illustrative starter bands only; replace with sector-specific approved policy."""
    if pd.isna(value):
        return "Not available"
    bands = {
        "EBITDA Margin": (10, 20, True),
        "PAT Margin": (5, 10, True),
        "Gross Margin": (25, 40, True),
    }
    if metric not in bands:
        return "Trend required"
    amber, green, higher_is_better = bands[metric]
    if higher_is_better:
        return "Green" if value >= green else ("Amber" if value >= amber else "Red")
    return "Trend required"


def period_sort_key(value):
    """Sort normalized Indian fiscal periods chronologically."""
    label = canonical_reporting_period(value)
    match = re.search(r"Q([1-4])\s+FY(\d{2})", label)
    if match:
        q, year = match.groups()
        return 2000 + int(year), int(q) * 2
    match = re.search(r"H1\s+FY(\d{2})", label)
    if match:
        return 2000 + int(match.group(1)), 5
    match = re.search(r"9M\s+FY(\d{2})", label)
    if match:
        return 2000 + int(match.group(1)), 7
    match = re.search(r"H2\s+FY(\d{2})", label)
    if match:
        return 2000 + int(match.group(1)), 8
    match = re.search(r"FY(\d{2})", label)
    if match:
        return 2000 + int(match.group(1)), 9
    return 0, 0


def fact_value(frame, metric, period):
    """Return the best statement-aligned fact for an exact metric/period pair."""
    rows = frame[(frame["metric"] == metric) &
                 (frame["reporting_period"] == period)].copy()
    # Statement-type tags are retained as provenance, but are not used as a
    # hard filter: page-level classification can see multiple sections on one
    # page and may mislabel an otherwise valid table row.
    if rows.empty:
        return None
    # Scope is an internal tie-breaker only. Prefer consolidated facts;
    # fall back to Unknown, then Standalone when no consolidated candidate exists.
    if "statement_scope" in rows.columns:
        scope = rows["statement_scope"].fillna("Unknown")
        preferred = next((name for name in ["Consolidated", "Unknown", "Standalone"]
                          if (scope == name).any()), None)
        if preferred:
            rows = rows[scope == preferred].copy()
    # Prefer evidence whose column semantics match the selected period.
    # This prevents a YTD column accidentally tagged as a quarter from
    # competing equally with the true three-month quarter column.
    def evidence_rank(row):
        ev = str(row.get("evidence") or "").lower()
        period_label = canonical_reporting_period(period)
        if re.match(r"Q[1-4] FY", period_label):
            if "three months ended" in ev or "three-month period" in ev:
                return 5
            if re.search(r"year[- ]to[- ]date", ev) or "six months ended" in ev or "six-month" in ev:
                return 0
        elif period_label.startswith("H1 "):
            if re.search(r"year[- ]to[- ]date", ev) or "six months ended" in ev or "six-month" in ev:
                return 5
            if "three months ended" in ev:
                return 1
        elif period_label.startswith("FY"):
            if "year ended" in ev or "twelve months" in ev or "audited" in ev:
                return 5
        return 2

    rows["evidence_rank"] = rows.apply(evidence_rank, axis=1)
    best_rank = rows["evidence_rank"].max()
    if best_rank > 0:
        ranked = rows[rows["evidence_rank"] == best_rank].copy()
    else:
        ranked = rows.copy()
    # Snapshot v1 is intentionally coverage-first: use the strongest
    # extracted candidate even when it is flagged for review or conflicts
    # with another candidate. Enrichment/audit will later reconcile versions.
    ranked["confidence_rank"] = ranked["confidence"].map(
        {"High": 3, "Medium": 2, "Low": 1}).fillna(0)
    ranked["review_rank"] = ranked["review_status"].map(
        {"Approved": 3, "Pending review": 2, "Needs review": 1}).fillna(0)
    ranked["numeric_value"] = pd.to_numeric(ranked["numeric_value"], errors="coerce")
    ranked = ranked.dropna(subset=["numeric_value"])
    if ranked.empty:
        return None
    ranked = ranked.sort_values(
        ["evidence_rank", "confidence_rank", "review_rank"],
        ascending=[False, False, False], kind="stable")
    return float(ranked.iloc[0]["numeric_value"])


def company_financial_model(facts):
    """Build a period-aligned view and derived ratios without inventing missing inputs."""
    frame = facts.copy()
    frame["reporting_period"] = frame["reporting_period"].apply(canonical_reporting_period)
    frame["numeric_value"] = pd.to_numeric(frame["numeric_value"], errors="coerce")
    frame["period_key"] = frame["reporting_period"].apply(period_sort_key)
    periods = sorted(frame["reporting_period"].dropna().unique(),
                     key=period_sort_key, reverse=True)
    model = {}
    for period in periods:
        row = {}
        for metric in frame["metric"].dropna().unique():
            row[metric] = fact_value(frame, metric, period)
        revenue = row.get("Revenue")
        pat = row.get("Profit After Tax")
        pbt = row.get("Profit Before Tax")
        finance_costs = row.get("Finance Costs")
        depreciation = row.get("Depreciation & Amortisation")
        ebitda = row.get("EBITDA")
        # EBITDA is derived only when all inputs belong to the same reporting
        # period. Do not mix H1 cash-flow adjustments with quarterly P&L facts.
        if ebitda is None and pbt is not None and finance_costs is not None and depreciation is not None:
            ebitda = pbt + finance_costs + depreciation
            row["EBITDA (derived)"] = ebitda
        if revenue not in (None, 0):
            row["PAT Margin (derived)"] = (pat / revenue * 100) if pat is not None else None
            row["PBT Margin (derived)"] = (pbt / revenue * 100) if pbt is not None else None
            row["EBITDA Margin (derived)"] = (ebitda / revenue * 100) if ebitda is not None else None
            row["Finance Cost / Revenue (derived)"] = (finance_costs / revenue * 100) if finance_costs is not None else None
        else:
            row["PAT Margin (derived)"] = None
            row["PBT Margin (derived)"] = None
            row["EBITDA Margin (derived)"] = None
            row["Finance Cost / Revenue (derived)"] = None
        borrowings = row.get("Borrowings")
        current_borrowings = row.get("Current Borrowings")
        noncurrent_borrowings = row.get("Non-current Borrowings")
        if borrowings is None and (current_borrowings is not None or noncurrent_borrowings is not None):
            borrowings = (current_borrowings or 0) + (noncurrent_borrowings or 0)
            row["Borrowings (derived)"] = borrowings
        cash = row.get("Cash & Cash Equivalents")
        row["Net Debt (derived)"] = (borrowings - cash) if borrowings is not None and cash is not None else None
        current_assets = row.get("Current Assets")
        current_liabilities = row.get("Current Liabilities")
        row["Current Ratio (derived)"] = (
            current_assets / current_liabilities
            if current_assets is not None and current_liabilities not in (None, 0) else None
        )
        total_equity = row.get("Total Equity")
        row["Debt / Equity (derived)"] = (
            borrowings / total_equity
            if borrowings is not None and total_equity not in (None, 0) else None
        )
        operating_cash = row.get("Operating Cash Flow")
        row["Operating Cash Flow / PAT (derived)"] = (
            operating_cash / pat if operating_cash is not None and pat not in (None, 0) else None
        )
        model[period] = row
    return model, periods


def comparable_period(period, periods):
    """Find the same fiscal quarter/year-ago period when it exists."""
    match = re.search(r"Q([1-4])\s+FY(\d{2})", period)
    if match:
        quarter, year = match.groups()
        target = f"Q{quarter} FY{(int(year) - 1) % 100:02d}"
        return target if target in periods else None
    match = re.search(r"FY(\d{2})", period)
    if match and period.startswith("FY"):
        target = f"FY{(int(match.group(1)) - 1) % 100:02d}"
        return target if target in periods else None
    return None


def trend_status(current, previous, higher_is_better=True):
    if current is None or previous is None:
        return "Not available"
    if higher_is_better:
        if current > previous:
            return "Improving"
        if current < previous:
            return "Deteriorating"
        return "Stable"
    if current < previous:
        return "Improving"
    if current > previous:
        return "Deteriorating"
    return "Stable"


# ============================================================
# UI
# ============================================================

st.title("📊 DocQuality 360")
st.caption("Document intelligence for reliable company financial information.")

# Start each new browser session on Home, while preserving in-session navigation.
if "workspace_v2_initialized" not in st.session_state:
    st.session_state["workspace_v2"] = "Home"
    st.session_state["workspace_v2_initialized"] = True

# Apply navigation requests before the sidebar widget is instantiated.
if "pending_workspace_v2" in st.session_state:
    st.session_state["workspace_v2"] = st.session_state.pop("pending_workspace_v2")

# Icon-led workspace navigation. The selected destination remains in session state.
workspace_items = [
    ("Home", ":material/home:"),
    ("Upload & Extract", ":material/upload_file:"),
    ("Enrich & Update", ":material/auto_fix_high:"),
    ("Validate", ":material/fact_check:"),
    ("Intelligent Outcomes", ":material/auto_awesome:"),
    ("Company Snapshot", ":material/monitoring:"),
]
st.sidebar.markdown("#### Workspace")
for _label, _icon in workspace_items:
    if st.sidebar.button(
        _label, key=f"workspace_nav_{_label.lower().replace(' ', '_').replace('&', 'and')}",
        icon=_icon, type="primary" if st.session_state.get("workspace_v2", "Home") == _label else "secondary",
        use_container_width=True
    ):
        st.session_state["pending_workspace_v2"] = _label
        st.rerun()

module = st.session_state.get("workspace_v2", "Home")

st.sidebar.divider()
st.sidebar.markdown("#### Business Workflow")
st.sidebar.caption("DOCUMENT-TO-INTELLIGENCE LIFECYCLE")
st.sidebar.markdown(
    """
    <div style="font-size:0.88rem; line-height:1.35;">
      <div style="margin:0.65rem 0;"><span style="color:#60A5FA;">▣</span> <b>Document Intake</b><br>
      <span style="color:#AAB8CA;font-size:0.78rem;">Upload &amp; Extract · Upload financial reports</span></div>
      <div style="margin:0.65rem 0;"><span style="color:#60A5FA;">⌕</span> <b>Data Extraction</b><br>
      <span style="color:#AAB8CA;font-size:0.78rem;">Upload &amp; Extract · Capture facts and evidence</span></div>
      <div style="margin:0.65rem 0;"><span style="color:#60A5FA;">⛭</span> <b>Data Enrichment</b><br>
      <span style="color:#AAB8CA;font-size:0.78rem;">Enrich &amp; Update · Map and normalize metrics</span></div>
      <div style="margin:0.65rem 0;"><span style="color:#FBBF24;">◉</span> <b>Quality Review</b><br>
      <span style="color:#AAB8CA;font-size:0.78rem;">Validate · Inspect exceptions and evidence</span><br>
      <span style="color:#FBBF24;font-size:0.68rem;font-weight:700;letter-spacing:.04em;">IN DEVELOPMENT</span></div>
      <div style="margin:0.65rem 0;"><span style="color:#FBBF24;">✧</span> <b>Publish Intelligence</b><br>
      <span style="color:#AAB8CA;font-size:0.78rem;">Intelligent Outcomes · Explore insights</span><br>
      <span style="color:#FBBF24;font-size:0.68rem;font-weight:700;letter-spacing:.04em;">IN DEVELOPMENT</span></div>
    </div>
    """,
    unsafe_allow_html=True
)

# Persistent Home shortcut on every non-Home workspace.
if module != "Home":
    _nav_spacer, _home_action = st.columns([8, 1])
    with _home_action:
        if st.button("⌂ Home", key="global_home_button", use_container_width=True):
            st.session_state["pending_workspace_v2"] = "Home"
            st.rerun()

if module == "Upload & Extract":
    st.header("Upload & Extract")
    st.write("Upload a PDF. The system examines its filename, embedded metadata, every page of text, scanned page images and table layout before proposing the company and reporting period.")

    # Start a clean upload session without touching documents already committed
    # to the repository. Rotating the widget key clears Streamlit's uploader.
    st.session_state.setdefault("upload_widget_version", 0)
    reset_col, hint_col = st.columns([1, 4])
    with reset_col:
        if st.button("＋ New upload", key="start_new_upload", use_container_width=True):
            st.session_state["upload_widget_version"] += 1
            st.session_state.pop("scan_results", None)
            st.session_state.pop("upload_signature", None)
            st.rerun()
    with hint_col:
        st.caption("Start over with a fresh PDF selection. Previously committed documents are not deleted.")

    uploads = st.file_uploader(
        "Upload one financial PDF at a time", type=["pdf"], accept_multiple_files=False,
        key=f"financial_pdf_upload_{st.session_state['upload_widget_version']}"
    )
    uploads = [uploads] if uploads else []
    upload_notice = st.session_state.pop("upload_commit_notice", None)
    if upload_notice:
        st.success(upload_notice + " You can now select the next PDF.")

    # A Streamlit file_uploader change does not automatically invalidate arbitrary
    # session_state. Without this guard, the previous scan preview can remain visible
    # beside a newly selected PDF until the user scans again.
    upload_signature = hashlib.sha256(
        json.dumps(
            [(upload.name, hashlib.sha256(upload.getvalue()).hexdigest()) for upload in (uploads or [])],
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    previous_signature = st.session_state.get("upload_signature")
    if previous_signature != upload_signature:
        st.session_state.pop("scan_results", None)
        st.session_state["upload_signature"] = upload_signature

    # Check the exact file hash as soon as a file is selected, before scanning.
    duplicate_record = None
    if uploads:
        selected_hash = hashlib.sha256(uploads[0].getvalue()).hexdigest()
        with db() as conn:
            duplicate_record = conn.execute(
                "SELECT id, filename, company, reporting_period FROM documents WHERE source_hash=?",
                (selected_hash,)
            ).fetchone()
        if duplicate_record:
            st.error(
                f"Duplicate PDF: already stored as document #{duplicate_record['id']} "
                f"({duplicate_record['company']} · {duplicate_record['reporting_period']}). "
                "Remove this file or use Reprocess on the existing document."
            )
            st.session_state.pop("scan_results", None)
        else:
            st.success("New PDF — no exact duplicate found in the repository.")

    if uploads:
        if st.button("Scan documents", type="primary", use_container_width=True, disabled=duplicate_record is not None):
            st.session_state["scan_results"] = []
            progress = st.progress(0)
            for index, upload in enumerate(uploads):
                try:
                    upload_bytes = upload.getvalue()
                    scan_key = hashlib.sha256(upload.name.encode("utf-8") + upload_bytes).hexdigest()[:16]
                    raw = extract_pdf(upload_bytes)
                    companies = company_candidates(upload.name, raw["metadata"], raw["page_results"])
                    periods = period_candidates(upload.name, raw["metadata"], raw["page_results"])
                    company = companies[0]["company"] if companies and companies[0]["score"] >= 20 else ""
                    period = periods[0]["period"] if periods else ""
                    facts = extract_financial_facts(raw["page_results"], raw["tables"], period)
                    score, score_parts = extraction_score(company, period, raw["page_results"], raw["text"], raw["tables"], facts)
                    raw.update({
                        "filename": upload.name, "upload": upload, "scan_key": scan_key,
                        "company_candidates": companies, "period_candidates": periods,
                        "suggested_company": company, "suggested_period": period,
                        "suggested_doc_type": detect_doc_type(upload.name, raw["text"]),
                        "facts": facts, "score": score, "score_parts": score_parts,
                        "company_evidence": "; ".join(companies[0]["evidence"]) if company else "Not confidently identified",
                        "period_evidence": "; ".join(periods[0]["evidence"]) if period else "Not confidently identified",
                    })
                    st.session_state["scan_results"].append(raw)
                except Exception as exc:
                    st.error(f"Could not scan {upload.name}: {exc}")
                progress.progress((index + 1) / len(uploads))

    results = st.session_state.get("scan_results", [])
    if results:
        st.divider()
        st.subheader("Review identification before committing")
        st.caption("Company and reporting period are the two critical identity fields. Review the evidence and correct either field before saving.")
        for i, item in enumerate(results):
            with st.container(border=True):
                st.markdown(f"**{item['filename']}**")
                c1, c2, c3 = st.columns(3)
                c1.metric("Pages", item["pages"])
                c2.metric("Characters extracted", f"{len(item['text']):,}")
                c3.metric("Initial extraction score", f"{item['score']}/100")
                st.caption("Extraction methods: " + (", ".join(item["methods"]) or "None"))
                left, right = st.columns(2)
                company_options = list(dict.fromkeys(
                    [x["company"] for x in item["company_candidates"]] +
                    [item["suggested_company"]] if item["suggested_company"] else
                    [x["company"] for x in item["company_candidates"]]
                ))
                company_default = item["suggested_company"]
                company_value = left.text_input(
                    "Company name — confirm carefully", value=company_default,
                    key=f"company_{item['scan_key']}", help="Edit the detected company or enter a new company name."
                )
                period_options = [x["period"] for x in item["period_candidates"]]
                filename_periods = [
                    candidate for candidate in item["period_candidates"]
                    if "Filename" in candidate.get("sources", [])
                ]
                body_periods = [
                    candidate for candidate in item["period_candidates"]
                    if any(source in candidate.get("sources", []) for source in ["Opening statement heading", "Document text"])
                ]
                filename_period = filename_periods[0]["period"] if filename_periods else None
                body_period = body_periods[0]["period"] if body_periods else None
                if filename_period and body_period and filename_period != body_period:
                    st.warning(
                        f"Reporting-period conflict: filename indicates **{filename_period}**, "
                        f"while PDF content suggests **{body_period}**. Verify the results heading before committing."
                    )
                period_value = right.text_input(
                    "Reporting period — confirm carefully", value=item["suggested_period"],
                    key=f"period_{item['scan_key']}", help="Examples: Q2FY27, Q2 FY27, FY27 Q2."
                )
                fiscal_year = ""
                quarter = ""
                qmatch = re.search(r"\bFY\s*(\d{2,4})\s*Q([1-4])\b", period_value, re.I)
                if qmatch:
                    fiscal_year = "20" + qmatch.group(1) if len(qmatch.group(1)) == 2 else qmatch.group(1)
                    quarter = "Q" + qmatch.group(2)
                else:
                    fmatch = re.search(r"\bFY\s*(20\d{2})\b", period_value, re.I)
                    if fmatch:
                        fiscal_year = fmatch.group(1)
                doc_type = st.selectbox(
                    "Document type", DOC_TYPES,
                    index=DOC_TYPES.index(item["suggested_doc_type"]) if item["suggested_doc_type"] in DOC_TYPES else len(DOC_TYPES)-1,
                    key=f"type_{item['scan_key']}"
                )
                with st.expander("Identification evidence and extraction preview"):
                    st.write("**Company evidence:**", item["company_evidence"])
                    if item["company_candidates"]:
                        st.dataframe(pd.DataFrame(item["company_candidates"]), use_container_width=True, hide_index=True)
                    st.write("**Period evidence:**", item["period_evidence"])
                    if item["period_candidates"]:
                        st.dataframe(pd.DataFrame(item["period_candidates"]), use_container_width=True, hide_index=True)
                    st.write("**Extracted tables:**", len(item["tables"]))
                    for table in item["tables"][:5]:
                        st.caption(f"Page {table['page']} · Table {table['table_index']}")
                        st.dataframe(pd.DataFrame(table["rows"]), use_container_width=True, hide_index=True)
                    st.write("**Financial candidates:**")
                    if item["facts"]:
                        st.dataframe(pd.DataFrame(item["facts"]), use_container_width=True, hide_index=True)
                    else:
                        st.info("No supported financial value candidates found in this pass.")
                    with st.expander("View extracted text"):
                        st.text(item["text"][:30000] or "No text extracted.")

                if st.button("Commit this document", key=f"commit_{item['scan_key']}", type="primary",
                             disabled=not clean_text(company_value) or not clean_text(period_value)):
                    item["company_confirmed"] = clean_text(company_value)
                    item["period_confirmed"] = clean_text(period_value)
                    item["fiscal_year_confirmed"] = fiscal_year
                    item["quarter_confirmed"] = quarter
                    item["doc_type_confirmed"] = doc_type
                    item["facts"] = extract_financial_facts(item["page_results"], item["tables"], clean_text(period_value))
                    doc_id, duplicate = save_document(
                        item["upload"], item, item["company_confirmed"],
                        fiscal_year, quarter, clean_text(period_value), doc_type
                    )
                    with db() as conn:
                        saved_fact_count = conn.execute(
                            "SELECT COUNT(*) FROM financial_facts WHERE document_id=?",
                            (doc_id,)
                        ).fetchone()[0]
                    if duplicate:
                        st.warning(
                            f"Duplicate detected: existing document #{doc_id}. "
                            f"It already contains {saved_fact_count:,} extracted financial records; "
                            "no new document or facts were created."
                        )
                    else:
                        st.success(
                            f"Upload successful — document #{doc_id} committed. "
                            f"{saved_fact_count:,} financial records saved."
                        )
                    item["committed"] = True
                    # Preserve the actual result and record count across the uploader reset.
                    st.session_state["upload_commit_notice"] = (
                        f"Duplicate PDF — existing document #{doc_id}; "
                        f"{saved_fact_count:,} financial records already stored."
                        if duplicate else
                        f"Successfully committed document #{doc_id}: "
                        f"{saved_fact_count:,} financial records processed and saved."
                    )
                    st.session_state["upload_widget_version"] += 1
                    st.session_state.pop("scan_results", None)
                    st.session_state.pop("upload_signature", None)
                    st.rerun()

                if item.get("committed"):
                    st.success("Committed to document repository.")

    st.divider()
    st.subheader("Document repository")
    docs = load_documents()
    if docs.empty:
        st.info("No documents committed yet.")
    else:
        display_cols = ["filename", "company", "reporting_period", "doc_type", "pages", "extraction_method", "extraction_score", "created_at"]
        st.dataframe(docs[display_cols], use_container_width=True, hide_index=True)
        selected_id = st.selectbox("Inspect committed document", docs["id"].tolist(),
                                   format_func=lambda x: f"#{x} · {docs.loc[docs.id == x, 'filename'].iloc[0]}")
        selected = docs[docs["id"] == selected_id].iloc[0]
        st.caption(f"Company: {selected['company']} · Period: {selected['reporting_period']} · Evidence: {selected['company_evidence']} / {selected['period_evidence']}")
        with db() as conn:
            fact_df = pd.read_sql_query("SELECT metric, reported_value, unit, currency, reporting_period, statement_scope, statement_type, page_number, confidence, review_status, evidence FROM financial_facts WHERE document_id=? ORDER BY id", conn, params=(int(selected_id),))
        if not fact_df.empty:
            st.dataframe(fact_df, use_container_width=True, hide_index=True)
        else:
            st.info("No financial fact candidates stored for this document.")


elif module == "Home":
    st.header("Company workspace")
    st.caption("See every company, its latest reporting data and the next available action.")
    docs = load_documents()
    if docs.empty:
        st.info("No companies yet. Upload and extract the first financial document to get started.")
        if st.button("Go to Upload & Extract", type="primary"):
            st.session_state["pending_workspace_v2"] = "Upload & Extract"
            st.rerun()
    else:
        summary_rows = []
        for company_name, group in docs.groupby("company", dropna=True):
            periods = sorted(group["reporting_period"].dropna().unique(), key=period_sort_key, reverse=True)
            statuses = group["enrichment_status"].fillna("Extracted")
            status = "Enriched" if statuses.isin(["Enriched", "Needs validation"]).all() else "Extracted"
            summary_rows.append({
                "Company": company_name,
                "Latest reporting period": periods[0] if periods else "Not identified",
                "Documents": len(group), "Status": status,
                "Last updated": group["created_at"].dropna().max() if group["created_at"].notna().any() else "—"
            })
        summary = pd.DataFrame(summary_rows).sort_values("Company")
        st.dataframe(summary, use_container_width=True, hide_index=True)
        company_names = summary["Company"].tolist()
        chosen_company = st.selectbox("Company for workflow actions", company_names, key="home_company")

        st.subheader("Document processing workflow")
        st.caption("Complete these steps in order. Validation is read-only and does not change enrichment status.")
        step1, step2, step3 = st.columns(3)
        with step1:
            st.markdown("**1 · Upload & Extract**")
            st.caption("Add a financial document and extract its source facts.")
            if st.button("Upload & Extract", key="home_upload_action", use_container_width=True, type="primary"):
                st.session_state["pending_workspace_v2"] = "Upload & Extract"
                st.rerun()
        with step2:
            st.markdown("**2 · Enrich Company Data**")
            st.caption("Map metrics and normalise values for the selected company.")
            if st.button("Enrich Company Data", key="home_enrich_action", use_container_width=True):
                st.session_state["enrich_company"] = chosen_company
                st.session_state["pending_workspace_v2"] = "Enrich & Update"
                st.rerun()
        with step3:
            st.markdown("**3 · Validate Data**")
            st.caption("Inspect exceptions and source evidence. Read-only.")
            if st.button("Validate Data", key="home_validate_action", use_container_width=True):
                st.session_state["pending_workspace_v2"] = "Validate"
                st.rerun()

        st.divider()
        st.subheader("Company insights")
        snapshot_col, snapshot_note = st.columns([1, 3])
        with snapshot_col:
            if st.button("View Company Snapshot", key="home_snapshot_view", use_container_width=True):
                st.session_state["snapshot_company"] = chosen_company
                st.session_state["pending_workspace_v2"] = "Company Snapshot"
                st.rerun()
        with snapshot_note:
            st.caption("A separate read view of consolidated financial performance, trends and company metrics.")

    with st.expander("Document management · delete or reset test data"):
        st.caption("Your existing repository is protected. Destructive actions require the administrator password.")
        configured_password = configured_admin_delete_password()
        admin_password = st.text_input("Administrator password", type="password", key="admin_delete_password")
        admin_delete_authorized = bool(configured_password) and admin_password == configured_password
        if not configured_password:
            st.error("Deletion is locked because ADMIN_DELETE_PASSWORD is not configured in application secrets.")
        elif admin_password and not admin_delete_authorized:
            st.warning("Administrator password is incorrect.")

        if not docs.empty:
            selected_id = st.selectbox(
                "Select a document to delete", docs["id"].tolist(),
                format_func=lambda x: f"#{x} · {docs.loc[docs.id == x, 'filename'].iloc[0]}"
            )
            confirm_one = st.checkbox("Confirm permanent deletion of this document.", key="home_confirm_delete_one")
            if st.button("Delete selected document", disabled=not (confirm_one and admin_delete_authorized)):
                with db() as conn:
                    row = conn.execute("SELECT stored_path FROM documents WHERE id=?", (int(selected_id),)).fetchone()
                    conn.execute("DELETE FROM enriched_financial_facts WHERE raw_fact_id IN (SELECT id FROM financial_facts WHERE document_id=?)", (int(selected_id),))
                    conn.execute("DELETE FROM financial_facts WHERE document_id=?", (int(selected_id),))
                    conn.execute("DELETE FROM documents WHERE id=?", (int(selected_id),))
                if row and row["stored_path"]:
                    path = ROOT / row["stored_path"]
                    if path.exists():
                        path.unlink()
                st.success("Document and associated data deleted.")
                st.rerun()
            bulk_ids = st.multiselect(
                "Or select multiple documents", docs["id"].tolist(),
                format_func=lambda x: f"#{x} · {docs.loc[docs.id == x, 'filename'].iloc[0]}"
            )
            confirm_bulk = st.checkbox("Confirm permanent deletion of selected documents.", key="home_confirm_bulk_delete")
            if st.button("Delete selected documents", disabled=not (bulk_ids and confirm_bulk and admin_delete_authorized)):
                with db() as conn:
                    placeholders = ",".join("?" for _ in bulk_ids)
                    params = tuple(int(x) for x in bulk_ids)
                    paths = conn.execute(f"SELECT stored_path FROM documents WHERE id IN ({placeholders})", params).fetchall()
                    conn.execute(f"DELETE FROM enriched_financial_facts WHERE raw_fact_id IN (SELECT id FROM financial_facts WHERE document_id IN ({placeholders}))", params)
                    conn.execute(f"DELETE FROM financial_facts WHERE document_id IN ({placeholders})", params)
                    conn.execute(f"DELETE FROM documents WHERE id IN ({placeholders})", params)
                for row in paths:
                    if row["stored_path"]:
                        path = ROOT / row["stored_path"]
                        if path.exists():
                            path.unlink()
                st.success(f"Deleted {len(bulk_ids)} documents.")
                st.rerun()
        st.divider()
        confirm_all = st.checkbox("I understand this permanently deletes ALL documents and extracted data.", key="home_confirm_delete_all")
        typed = st.text_input("Type DELETE ALL to reset the workspace")
        if st.button("Reset document repository", type="primary", disabled=not (confirm_all and typed == "DELETE ALL" and admin_delete_authorized)):
            with db() as conn:
                paths = conn.execute("SELECT stored_path FROM documents").fetchall()
                conn.execute("DELETE FROM enriched_financial_facts")
                conn.execute("DELETE FROM financial_facts")
                conn.execute("DELETE FROM documents")
            for row in paths:
                if row["stored_path"]:
                    path = ROOT / row["stored_path"]
                    if path.exists():
                        path.unlink()
            for orphan in UPLOADS.glob("*.pdf"):
                try:
                    orphan.unlink()
                except OSError:
                    pass
            st.session_state.pop("scan_results", None)
            st.success("Workspace reset.")
            st.rerun()


    # Home performance dashboard: current repository state, not claimed accuracy.
    if not docs.empty:
        st.divider()
        st.header("📈 DocQuality Performance Dashboard")
        st.caption("Track processing volume and the measurable contribution of extraction and enrichment. Accuracy requires human-verified ground truth and is not inferred from processing counts.")

        filter_col1, filter_col2 = st.columns([1, 1])
        dashboard_companies = ["All companies"] + sorted(docs["company"].dropna().unique().tolist())
        with filter_col1:
            dashboard_company = st.selectbox("Dashboard scope", dashboard_companies, key="home_dashboard_company")
        dashboard_periods = ["All periods"] + sorted(
            docs["reporting_period"].dropna().unique().tolist(), key=period_sort_key, reverse=True
        )
        with filter_col2:
            dashboard_period = st.selectbox("Reporting period", dashboard_periods, key="home_dashboard_period")

        dashboard_docs = docs.copy()
        if dashboard_company != "All companies":
            dashboard_docs = dashboard_docs[dashboard_docs["company"] == dashboard_company]
        if dashboard_period != "All periods":
            dashboard_docs = dashboard_docs[dashboard_docs["reporting_period"] == dashboard_period]
        selected_doc_ids = [int(x) for x in dashboard_docs["id"].tolist()]

        if selected_doc_ids:
            placeholders = ",".join("?" for _ in selected_doc_ids)
            with db() as conn:
                dashboard_facts = pd.read_sql_query(
                    f"""SELECT f.id AS fact_id, f.document_id, f.metric AS extracted_metric,
                               e.canonical_metric, e.normalized_value, e.normalized_unit,
                               e.validation_flags, e.mapping_status, e.enriched_at
                        FROM financial_facts f
                        LEFT JOIN enriched_financial_facts e ON e.raw_fact_id=f.id
                        WHERE f.document_id IN ({placeholders})""",
                    conn, params=tuple(selected_doc_ids)
                )
            raw_count = int(dashboard_facts["fact_id"].nunique()) if not dashboard_facts.empty else 0
            enriched_count = int(dashboard_facts["canonical_metric"].notna().sum()) if raw_count else 0
            mapped_count = int((dashboard_facts["canonical_metric"].notna() &
                                (dashboard_facts["canonical_metric"] != "Unmapped")).sum()) if raw_count else 0
            normalized_count = int(dashboard_facts["normalized_value"].notna().sum()) if raw_count else 0

            def has_validation_flags(value):
                if pd.isna(value) or not str(value).strip():
                    return False
                try:
                    parsed = json.loads(value)
                    return bool(parsed)
                except (TypeError, ValueError):
                    return bool(str(value).strip())

            flagged_count = int(dashboard_facts["validation_flags"].apply(has_validation_flags).sum()) if raw_count else 0
            map_rate = mapped_count / raw_count * 100 if raw_count else 0
            norm_rate = normalized_count / raw_count * 100 if raw_count else 0
            flag_rate = flagged_count / enriched_count * 100 if enriched_count else 0
            avg_extraction_score = pd.to_numeric(dashboard_docs["extraction_score"], errors="coerce").dropna()
            avg_score_label = f"{avg_extraction_score.mean():.0f}/100" if not avg_extraction_score.empty else "—"

            k1, k2, k3, k4, k5 = st.columns(5)
            k1.metric("Documents uploaded", len(dashboard_docs))
            k2.metric("Facts extracted", f"{raw_count:,}")
            k3.metric("Facts mapped", f"{mapped_count:,}", f"{map_rate:.1f}% of extracted")
            k4.metric("Values normalised", f"{normalized_count:,}", f"{norm_rate:.1f}% of extracted")
            k5.metric("Facts flagged", f"{flagged_count:,}", f"{flag_rate:.1f}% of enriched" if enriched_count else None)

            chart_left, chart_right = st.columns(2)
            with chart_left:
                st.subheader("Processing funnel")
                funnel = pd.DataFrame({
                    "Stage": ["Documents uploaded", "Facts extracted", "Facts enriched", "Facts mapped", "Values normalised"],
                    "Count": [len(dashboard_docs), raw_count, enriched_count, mapped_count, normalized_count]
                })
                funnel_fig = px.bar(funnel, x="Count", y="Stage", orientation="h", text="Count")
                funnel_fig.update_layout(height=300, yaxis={"categoryorder": "array", "categoryarray": funnel["Stage"].tolist()[::-1]},
                                         margin=dict(l=8, r=8, t=12, b=8))
                st.plotly_chart(funnel_fig, use_container_width=True)

            with chart_right:
                st.subheader("Enrichment outcomes")
                outcome = pd.DataFrame({
                    "Outcome": ["Mapped to canonical metric", "Unmapped", "Not yet enriched"],
                    "Facts": [mapped_count, max(enriched_count - mapped_count, 0), max(raw_count - enriched_count, 0)]
                })
                outcome_fig = px.bar(outcome, x="Outcome", y="Facts", text="Facts")
                outcome_fig.update_layout(height=300, margin=dict(l=8, r=8, t=12, b=8), xaxis_title=None)
                st.plotly_chart(outcome_fig, use_container_width=True)

            detail_left, detail_right = st.columns(2)
            with detail_left:
                st.subheader("Stage-level indicators")
                stage_metrics = pd.DataFrame([
                    {"Stage": "Extraction", "Measure": "Facts extracted", "Result": f"{raw_count:,}", "Interpretation": "Raw facts stored from source documents"},
                    {"Stage": "Extraction", "Measure": "Mean extraction heuristic score", "Result": avg_score_label, "Interpretation": "Existing rule-based score; not verified accuracy"},
                    {"Stage": "Enrichment", "Measure": "Canonical mapping rate", "Result": f"{map_rate:.1f}%", "Interpretation": "Mapped facts ÷ all extracted facts"},
                    {"Stage": "Enrichment", "Measure": "Normalisation coverage", "Result": f"{norm_rate:.1f}%", "Interpretation": "Facts with a normalised value ÷ all extracted facts"},
                    {"Stage": "Enrichment", "Measure": "Exception rate", "Result": f"{flag_rate:.1f}%" if enriched_count else "—", "Interpretation": "Flagged enriched facts ÷ enriched facts"},
                ])
                st.dataframe(stage_metrics, use_container_width=True, hide_index=True)

            with detail_right:
                st.subheader("What the numbers mean")
                st.markdown(
                    f"- **Extraction:** {raw_count:,} financial facts are currently stored for this scope across {len(dashboard_docs)} documents.\n"
                    f"- **Enrichment:** {mapped_count:,} facts have a canonical metric mapping; {normalized_count:,} have a normalised value.\n"
                    f"- **Review:** {flagged_count:,} enriched facts currently carry validation flags."
                )
                st.info("These are operational coverage indicators, not precision/recall or factual accuracy. To compare algorithm quality across versions, the next step is a retained run history plus a human-verified benchmark set.")
        else:
            st.info("No documents match the selected dashboard filters.")


elif module == "Enrich & Update":
    st.header("Enrich & Update Company Snapshot")
    st.caption("One action maps reported metrics, normalises explicit units and flags exceptions. Extracted source facts remain unchanged.")
    docs = load_documents()
    companies = sorted(docs["company"].dropna().unique().tolist()) if not docs.empty else []
    if not companies:
        st.info("Upload and commit a document before enrichment.")
    else:
        default_company = st.session_state.get("enrich_company", companies[0])
        if default_company not in companies:
            default_company = companies[0]
        company = st.selectbox("Company", companies, index=companies.index(default_company))
        with db() as conn:
            company_doc_count = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE company=?", (company,)
            ).fetchone()[0]
            company_fact_count = conn.execute(
                """SELECT COUNT(*) FROM financial_facts f
                   JOIN documents d ON d.id=f.document_id WHERE d.company=?""", (company,)
            ).fetchone()[0]
            company_enriched_count = conn.execute(
                """SELECT COUNT(*) FROM enriched_financial_facts e
                   JOIN financial_facts f ON f.id=e.raw_fact_id
                   JOIN documents d ON d.id=f.document_id WHERE d.company=?""", (company,)
            ).fetchone()[0]
        already_enriched = (
            company_doc_count > 0 and company_fact_count > 0
            and company_fact_count == company_enriched_count
        )
        if already_enriched:
            st.success("Already Enriched — all currently extracted facts for this company have an enrichment record.")
        if st.button(
            "Already Enriched" if already_enriched else "Enrich & Update Company Snapshot",
            type="primary", use_container_width=True, disabled=already_enriched
        ):
            processed, issues = enrich_company(company)
            st.session_state["last_enrichment_summary"] = build_enrichment_summary(company, processed, issues)
            st.rerun()

        last_summary = st.session_state.get("last_enrichment_summary")
        if last_summary and last_summary.get("company") == company:
            st.divider()
            st.subheader("Enrichment summary")
            if last_summary["status"] == "Already enriched":
                st.info("Already enriched. No new facts were processed and existing enrichment results were left unchanged. Check Validate for any existing flags.")
            elif last_summary["status"] == "Enriched":
                st.success("Enrichment completed and the company data is updated. Any exceptions remain visible in the read-only Validate module; they do not block the Enriched status.")
            else:
                st.info("No financial facts were available to enrich for this company.")

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Documents processed", last_summary["documents"])
            m2.metric("New facts enriched", last_summary["facts_processed"])
            m3.metric("Metrics mapped", f'{last_summary["mapped"]}/{last_summary["facts_total"]}')
            m4.metric("Facts flagged", last_summary["flagged"])

            st.markdown("**What the enrichment run did**")
            st.markdown(
                f"- Mapped **{last_summary['mapped']}** extracted labels to canonical financial metrics.\n"
                f"- Normalised **{last_summary['normalized']}** values where the source unit was clear (monetary values are stored in millions).\n"
                f"- Prepared **{last_summary['inr_ready']}** values with an INR equivalent from INR-denominated source data.\n"
                f"- Flagged **{last_summary['flagged']}** facts for validation; **{last_summary['fx_pending']}** require historical FX rates before INR comparison.\n"
                "- Kept the original extracted facts unchanged; enrichment results are stored separately."
            )
            st.caption(f'Company enrichment status: **{last_summary["status"]}**. Validation findings are separate; open Validate to inspect flagged facts and their source evidence.')

        company_docs = docs[docs["company"] == company]
        st.subheader("Company document status")
        company_docs_view = company_docs[["filename", "reporting_period", "extraction_score", "enrichment_status", "created_at"]].copy()
        company_docs_view["enrichment_status"] = company_docs_view["enrichment_status"].replace({"Needs validation": "Enriched"})
        st.dataframe(company_docs_view,
                     use_container_width=True, hide_index=True)
        st.caption("Historical FX is never guessed. Non-INR values and unclear source units remain flagged until reliable period-specific data is available.")


elif module == "Validate":
    st.header("Validate")
    st.warning(
        "**DEVELOPMENT MOCKUP · WORK IN PROGRESS**\n\n"
        "This page is an early validation-workflow preview. The metrics and exception views are being refined; "
        "treat them as development output rather than a finalized data-quality assessment."
    )
    st.caption("Compare extracted facts with their enriched representation, inspect evidence and identify exceptions. This page is currently read-only.")
    with db() as conn:
        review = pd.read_sql_query(
            """SELECT d.company, d.filename, d.reporting_period AS document_period,
                      f.id AS fact_id, f.metric AS extracted_metric, f.reported_value,
                      f.numeric_value AS extracted_numeric_value, f.unit, f.currency,
                      f.reporting_period, f.statement_scope, f.statement_type, f.business_segment,
                      f.page_number, f.evidence, f.confidence,
                      e.canonical_metric, e.normalized_value, e.normalized_unit,
                      e.source_currency, e.inr_value, e.mapping_status,
                      e.validation_flags, e.enriched_at
               FROM financial_facts f
               JOIN documents d ON d.id=f.document_id
               LEFT JOIN enriched_financial_facts e ON e.raw_fact_id=f.id
               ORDER BY d.company, d.created_at DESC, f.id""",
            conn
        )
    if review.empty:
        st.info("No extracted facts are available to validate yet.")
    else:
        def display_validation_flags(value):
            if pd.isna(value) or not value:
                return "Not enriched"
            flags = json.loads(value)
            return ", ".join(flags) if flags else "No flags"

        review["validation_flags"] = review["validation_flags"].apply(display_validation_flags)
        company_filter = st.selectbox("Company", ["All companies"] + sorted(review["company"].dropna().unique().tolist()))
        visible = review if company_filter == "All companies" else review[review["company"] == company_filter]
        review_needed = (
            visible["validation_flags"].str.contains("Needs validation|Not enriched|Unmapped|FX rate|scale not explicit|currency not identified", case=False, regex=True)
            | visible["confidence"].fillna("Low").str.lower().eq("low")
        )
        needs_text = visible["validation_flags"].fillna("").astype(str)
        unmapped_count = int(needs_text.str.contains("Unmapped", case=False, regex=False).sum())
        not_enriched_count = int(needs_text.str.contains("Not enriched", case=False, regex=False).sum())
        low_confidence_count = int(visible["confidence"].fillna("Low").str.lower().eq("low").sum())

        st.subheader("Data quality overview")
        q1, q2, q3, q4 = st.columns(4)
        q1.metric("Facts reviewed", f"{len(visible):,}")
        q2.metric("Facts requiring validation", f"{int(review_needed.sum()):,}")
        q3.metric("Unmapped metrics", f"{unmapped_count:,}")
        q4.metric("Low-confidence facts", f"{low_confidence_count:,}")

        quality_left, quality_right = st.columns([1, 2])
        with quality_left:
            st.markdown("**Processing coverage**")
            enriched_count = int((~needs_text.str.contains("Not enriched", case=False, regex=False)).sum())
            coverage_pct = (enriched_count / len(visible) * 100) if len(visible) else 0
            st.metric("Enrichment coverage", f"{coverage_pct:.1f}%")
            st.progress(min(max(coverage_pct / 100, 0.0), 1.0))
            st.caption(f"{enriched_count:,} of {len(visible):,} facts have an enrichment record.")
        with quality_right:
            st.markdown("**Exception categories**")
            category_rows = [
                {"Category": "Unmapped metric", "Facts": unmapped_count},
                {"Category": "Not enriched", "Facts": not_enriched_count},
                {"Category": "Low confidence", "Facts": low_confidence_count},
                {"Category": "Other validation flags", "Facts": int(needs_text.str.contains("Needs validation|FX rate|scale not explicit|currency not identified", case=False, regex=True).sum())},
            ]
            category_df = pd.DataFrame(category_rows)
            category_df = category_df[category_df["Facts"] > 0]
            if not category_df.empty:
                category_fig = px.bar(category_df, x="Facts", y="Category", orientation="h",
                                      text="Facts", title="Validation workload",
                                      labels={"Facts": "Number of facts"})
                category_fig.update_layout(showlegend=False, yaxis={"categoryorder": "total ascending"})
                st.plotly_chart(category_fig, use_container_width=True)
            else:
                st.success("No validation exceptions detected for this selection.")

        st.subheader("Fact-level review")
        columns = ["company", "filename", "document_period", "business_segment", "extracted_metric", "canonical_metric",
                   "reported_value", "unit", "currency", "normalized_value", "normalized_unit",
                   "inr_value", "mapping_status", "validation_flags", "confidence", "page_number"]
        st.dataframe(visible[columns], use_container_width=True, hide_index=True)
        selected_fact = st.selectbox(
            "Inspect source evidence", visible["fact_id"].tolist(),
            format_func=lambda fact_id: f"Fact #{fact_id} · {visible.loc[visible.fact_id == fact_id, 'extracted_metric'].iloc[0]}"
        )
        evidence_row = visible[visible["fact_id"] == selected_fact].iloc[0]
        st.write("**Original evidence:**", evidence_row["evidence"])
        st.write("**Source page:**", evidence_row["page_number"])
        st.write("**Extracted value:**", evidence_row["reported_value"], evidence_row["unit"], evidence_row["currency"])



elif module == "Intelligent Outcomes":
    st.header("Intelligent Outcomes")
    st.warning(
        "**DEVELOPMENT MOCKUP · CONCEPT PREVIEW**\n\n"
        "This experience is under development. It demonstrates the intended analytical experience; "
        "the figures and observations below are illustrative examples, not findings from uploaded company documents."
    )
    st.caption("Explore how standardized company financial data could be translated into decision-ready intelligence.")

    # Illustrative preview data is deliberately separated from the live company database.
    outcome_periods = ["FY22", "FY23", "FY24", "FY25", "FY26"]
    outcome_df = pd.DataFrame({
        "Period": outcome_periods,
        "Revenue": [820, 910, 1040, 1180, 1325],
        "EBITDA": [132, 150, 181, 212, 252],
        "PAT": [62, 71, 86, 104, 128],
    })
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Revenue", "₹1,325 Cr", "+12.3% YoY")
    k2.metric("EBITDA", "₹252 Cr", "+18.9% YoY")
    k3.metric("PAT", "₹128 Cr", "+23.1% YoY")
    k4.metric("EBITDA margin", "19.0%", "+1.1 pp")

    st.subheader("Financial performance")
    chart_left, chart_right = st.columns(2)
    with chart_left:
        revenue_fig = px.area(outcome_df, x="Period", y="Revenue", markers=True,
                              title="Revenue trajectory", labels={"Revenue": "₹ Crores"})
        st.plotly_chart(revenue_fig, use_container_width=True)
    with chart_right:
        margin_df = outcome_df.assign(**{"EBITDA margin": outcome_df["EBITDA"] / outcome_df["Revenue"] * 100,
                                         "PAT margin": outcome_df["PAT"] / outcome_df["Revenue"] * 100})
        margin_fig = px.line(margin_df, x="Period", y=["EBITDA margin", "PAT margin"],
                             markers=True, title="Profitability trends", labels={"value": "Margin (%)", "variable": "Metric"})
        st.plotly_chart(margin_fig, use_container_width=True)

    st.subheader("Intelligence themes")
    insight_cols = st.columns(3)
    with insight_cols[0]:
        st.markdown("#### :material/trending_up: Growth")
        st.write("Revenue has expanded across the illustrative five-year period.")
        st.caption("Potential analysis: growth consistency and acceleration.")
    with insight_cols[1]:
        st.markdown("#### :material/account_balance: Profitability")
        st.write("Illustrative EBITDA and PAT margins trend upward.")
        st.caption("Potential analysis: operating leverage and margin resilience.")
    with insight_cols[2]:
        st.markdown("#### :material/health_and_safety: Financial health")
        st.write("A consolidated view can connect leverage, liquidity and cash generation.")
        st.caption("Potential analysis: balance-sheet strength and cash conversion.")

    st.subheader("What this experience is designed to deliver")
    st.markdown(
        "- **Performance intelligence:** revenue, profitability and cash-flow trends.\n"
        "- **Change detection:** notable movements across reporting periods.\n"
        "- **Financial health:** liquidity, leverage and debt-servicing indicators.\n"
        "- **Analyst-ready narratives:** evidence-linked observations with clear source context."
    )


else:
    st.header("Company Financial Snapshot")
    st.caption("A concise view of financial performance, trends and data coverage derived from committed company documents.")
    with db() as conn:
        company_rows = conn.execute(
            "SELECT DISTINCT company FROM documents WHERE company IS NOT NULL AND TRIM(company)<>'' ORDER BY company"
        ).fetchall()
    companies = [r["company"] for r in company_rows]
    if not companies:
        st.info("Upload and commit a company document first. The company will appear here automatically.")
    else:
        default_snapshot_company = st.session_state.get("snapshot_company", companies[0])
        if default_snapshot_company not in companies:
            default_snapshot_company = companies[0]
        company = st.selectbox("Company", companies, index=companies.index(default_snapshot_company))
        with db() as conn:
            docs = pd.read_sql_query(
                "SELECT id, filename, reporting_period, doc_type, extraction_score, enrichment_status, created_at FROM documents WHERE company=? ORDER BY created_at DESC",
                conn, params=(company,))
            facts = pd.read_sql_query(
                """SELECT f.*, d.filename, d.created_at AS document_created_at
                   FROM financial_facts f JOIN documents d ON d.id=f.document_id
                   WHERE f.company=? ORDER BY d.created_at DESC, f.id DESC""",
                conn, params=(company,))

        st.subheader("Document enrichment status")
        status_view = docs[["filename", "reporting_period", "doc_type", "enrichment_status", "created_at"]].copy()
        status_view["enrichment_status"] = status_view["enrichment_status"].fillna("Extracted").replace({"Needs validation": "Enriched"})
        status_view = status_view.rename(columns={
            "filename": "Document", "reporting_period": "Reporting period",
            "doc_type": "Document type", "enrichment_status": "Data status",
            "created_at": "Last updated"
        })
        st.dataframe(status_view, use_container_width=True, hide_index=True)
        st.caption("Extracted = source facts are available but have not completed enrichment. Enriched = automated mapping and normalisation completed. Validation findings and exceptions are shown separately in the Validate module.")

        if facts.empty:
            st.info("No financial facts have been extracted for this company yet.")
        else:
            facts["created_at"] = facts["document_created_at"].fillna(facts["created_at"])
            # Never combine figures across business segments. Default to Overall
            # when identified; otherwise show one segment or unclassified facts only.
            segment_labels = facts.get("business_segment", pd.Series("Unknown", index=facts.index)).fillna("Unknown")
            segment_values = sorted(segment_labels.unique().tolist())
            segment_order = ["Overall", "Base Business", "Ibuprofen", "Unknown"]
            available_segments = [name for name in segment_order if name in segment_values]
            available_segments += [name for name in segment_values if name not in segment_order]
            default_segment = "Overall" if "Overall" in available_segments else (available_segments[0] if available_segments else "Unknown")
            selected_segment = st.selectbox(
                "Business segment", available_segments,
                index=available_segments.index(default_segment),
                format_func=lambda value: "Unclassified / not identified" if value == "Unknown" else value
            )
            known_segments = [name for name in segment_values if name != "Unknown"]
            facts = facts[segment_labels == selected_segment].copy()
            if selected_segment == "Unknown" and known_segments:
                st.warning("Business segment is not identified for these facts. Because this document contains explicitly classified segments, the unclassified facts are kept separate and excluded from segment scorecards to avoid mixing.")
                model, periods = {}, []
            else:
                if selected_segment == "Unknown":
                    st.info("No business segments were explicitly identified. Showing available company-level facts as provisional; verify the source statement scope before relying on derived ratios.")
                else:
                    st.caption(f"Figures below are restricted to the **{selected_segment}** segment. Ratios use only values from this segment and reporting period.")
                model, periods = company_financial_model(facts)
            # Default to the latest quarter with usable headline data, but let
            # analysts inspect any extracted reporting period, including H1/FY.
            quarter_periods = [p for p in periods if re.match(r"^Q[1-4] FY\d{2}$", p)]
            default_period = next(
                (period for period in quarter_periods if any(
                    model.get(period, {}).get(metric) is not None
                    for metric in ("Revenue", "Profit After Tax", "Profit Before Tax", "EBITDA")
                )),
                next((period for period in periods if any(
                    model.get(period, {}).get(metric) is not None
                    for metric in ("Revenue", "Profit After Tax", "Profit Before Tax", "EBITDA")
                )), periods[0] if periods else None)
            )
            if periods:
                period_index = periods.index(default_period) if default_period in periods else 0
                selected_period = st.selectbox("Reporting period", periods, index=period_index)
            else:
                selected_period = None
            latest_period = selected_period
            latest = model.get(latest_period, {}) if latest_period else {}
            prior_period = comparable_period(latest_period, periods) if latest_period else None
            prior = model.get(prior_period, {}) if prior_period else {}

            # Data quality is visible before interpreting the numbers.
            unresolved = int((facts["review_status"] == "Needs review").sum())
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Documents", len(docs))
            c2.metric("Reporting periods", len(periods))
            c3.metric("Financial facts", len(facts))
            c4.metric("Needs review", unresolved)
            if unresolved:
                st.warning(
                    f"{unresolved} extracted values are flagged for review. Where only one distinct candidate remains for a metric and period, "
                    "the snapshot may use it provisionally; unresolved competing candidates remain excluded. Check the detailed evidence before relying on provisional figures."
                )
            if latest_period:
                st.caption(f"Selected reporting period: {latest_period} · Comparable prior-year period: {prior_period or 'not available'}")

            # Period-specific confidence combines extraction confidence, review state,
            # and coverage of core financial metrics. It is a data-quality signal,
            # not an assessment of the company's financial health.
            selected_facts = facts[facts["reporting_period"].apply(canonical_reporting_period) == latest_period].copy() if latest_period else facts.iloc[0:0].copy()
            core_metrics = ["Revenue", "Profit Before Tax", "Profit After Tax", "Finance Costs"]
            available_core = sum(1 for metric in core_metrics if model.get(latest_period, {}).get(metric) is not None) if latest_period else 0
            coverage_score = (available_core / len(core_metrics)) * 100
            confidence_points = {"High": 100, "Medium": 70, "Low": 40}
            if not selected_facts.empty:
                confidence_values = selected_facts["confidence"].map(confidence_points).fillna(40)
                review_penalty = selected_facts["review_status"].map({"Approved": 1.0, "Pending review": 0.85, "Needs review": 0.55}).fillna(0.7)
                extraction_score = float((confidence_values * review_penalty).mean())
                period_confidence = round(0.6 * extraction_score + 0.4 * coverage_score)
            else:
                period_confidence = 0
            confidence_label = ("High" if period_confidence >= 85 else
                                ("Moderate" if period_confidence >= 65 else "Low"))
            q1, q2, q3 = st.columns(3)
            q1.metric("Data confidence", f"{period_confidence}/100", confidence_label)
            q2.metric("Core metric coverage", f"{available_core}/{len(core_metrics)}")
            q3.metric("Values needing review", int((selected_facts["review_status"] == "Needs review").sum()) if not selected_facts.empty else 0)
            st.caption("Confidence reflects extraction labels, review status and availability of revenue, PBT, PAT and finance costs. It measures data reliability, not company performance.")

            st.subheader("Financial scorecard")
            revenue = latest.get("Revenue")
            prior_revenue = prior.get("Revenue") if prior_period else None
            revenue_delta = None
            if revenue is not None and prior_revenue not in (None, 0):
                revenue_delta = (revenue / prior_revenue - 1) * 100
            pat = latest.get("Profit After Tax")
            pbt = latest.get("Profit Before Tax")
            pbt_margin = latest.get("PBT Margin (derived)")
            finance_cost_ratio = latest.get("Finance Cost / Revenue (derived)")
            ebitda_margin = latest.get("EBITDA Margin (derived)")
            ebitda_margin_is_derived = latest.get("EBITDA (derived)") is not None
            if ebitda_margin is None:
                ebitda_margin = latest.get("EBITDA Margin")
            pat_margin = latest.get("PAT Margin (derived)")
            if pat_margin is None:
                pat_margin = latest.get("PAT Margin")
            net_debt = latest.get("Net Debt (derived)")
            if net_debt is None:
                net_debt = latest.get("Net Debt")
            borrowings = latest.get("Borrowings")
            if borrowings is None:
                borrowings = latest.get("Borrowings (derived)")

            def display_amount(value, unit="Crores", currency="₹"):
                if value is None or pd.isna(value):
                    return "Not available"
                unit_text = "" if unit is None or pd.isna(unit) else str(unit).strip()
                unit_key = unit_text.lower().replace(".", "")
                if unit_key in {"", "nan", "none", "null"}:
                    unit_text = "Crores"
                    unit_key = "crores"
                suffix = " Cr" if unit_key in {"crore", "crores", "cr"} else f" {unit_text}"
                currency_text = "₹" if currency is None or pd.isna(currency) or str(currency).strip().lower() in {"", "nan", "none", "inr"} else str(currency).strip()
                return f"{currency_text}{float(value):,.2f}{suffix}"

            def metric_card(label, value, delta=None, help_text=None):
                st.metric(label, value if value is not None else "Not available",
                          delta=delta, help=help_text)

            # Derive units/currency from the strongest extracted source fact for each metric.
            def metric_unit(metric):
                rows = facts[(facts["metric"] == metric) &
                             (facts["reporting_period"].apply(canonical_reporting_period) == latest_period)].copy()
                if rows.empty:
                    return "Crores", "₹"
                # Pick a non-null unit/currency from the best evidence row.
                def unit_rank(row):
                    ev = str(row.get("evidence") or "").lower()
                    if re.match(r"Q[1-4] FY", str(latest_period or "")):
                        return 3 if "three months ended" in ev else (0 if "year to date" in ev else 1)
                    if str(latest_period or "").startswith("H1 "):
                        return 3 if re.search(r"year[- ]to[- ]date", ev) or "six months ended" in ev else 1
                    return 3 if "year ended" in ev else 1
                rows["__rank"] = rows.apply(unit_rank, axis=1)
                rows["confidence_rank"] = rows["confidence"].map({"High": 3, "Medium": 2, "Low": 1}).fillna(0)
                rows = rows.sort_values(["__rank", "confidence_rank"], ascending=[False, False], kind="stable")
                units = rows["unit"].dropna().astype(str).str.strip()
                currencies = rows["currency"].dropna().astype(str).str.strip()
                unit = next((u for u in units if u and u.lower() not in {"nan", "none", "null"}), "Crores")
                currency = next((v for v in currencies if v and v.lower() not in {"nan", "none", "null"}), "INR")
                return unit, ("₹" if currency == "INR" else currency)

            rev_unit, rev_currency = metric_unit("Revenue")
            pat_unit, pat_currency = metric_unit("Profit After Tax")
            pbt_unit, pbt_currency = metric_unit("Profit Before Tax")
            finance_unit, finance_currency = metric_unit("Finance Costs")
            col1, col2 = st.columns(2)
            with col1:
                metric_card("Revenue", display_amount(revenue, rev_unit, rev_currency),
                            f"{revenue_delta:+.1f}% YoY" if revenue_delta is not None else None,
                            "Year-over-year comparison uses the same fiscal quarter or full financial year.")
                metric_card("Profit Before Tax", display_amount(pbt, pbt_unit, pbt_currency))
                metric_card("Profit After Tax", display_amount(pat, pat_unit, pat_currency))
                metric_card("PAT Margin", f"{pat_margin:.1f}%" if pat_margin is not None else None,
                            help_text="Calculated from PAT divided by revenue for the same reporting period.")
            with col2:
                metric_card("EBITDA Margin (proxy)" if ebitda_margin_is_derived else "EBITDA Margin (calculated)",
                            f"{ebitda_margin:.1f}%" if ebitda_margin is not None else None,
                            help_text=("EBITDA proxy derived as PBT + finance costs + depreciation/amortisation, then divided by revenue; all inputs share the same period."
                                       if ebitda_margin_is_derived else
                                       "Calculated as reported EBITDA divided by revenue for the same reporting period."))
                metric_card("PBT Margin", f"{pbt_margin:.1f}%" if pbt_margin is not None else None,
                            help_text="Calculated from PBT divided by revenue for the same reporting period.")
                metric_card("Finance Costs", display_amount(latest.get("Finance Costs"), finance_unit, finance_currency))
                metric_card("Finance Costs / Revenue", f"{finance_cost_ratio:.1f}%" if finance_cost_ratio is not None else None,
                            help_text="Finance costs divided by revenue for the selected reporting period.")
            st.caption("Values use the best-supported candidate for the selected period. Consolidated facts are preferred internally; where only unclassified or standalone facts exist, they may be used with a lower confidence score. Ratios are calculated only from period-aligned inputs.")

            st.divider()
            st.subheader("Financial health indicators")
            indicators = []
            rev_status = trend_status(revenue, prior_revenue) if prior_period else "Not available"
            indicators.append({"Dimension": "Growth", "Indicator": "Revenue growth", "Latest reading":
                               f"{revenue_delta:+.1f}% YoY" if revenue_delta is not None else "Not available",
                               "Assessment": rev_status,
                               "Basis": f"{latest_period} compared with {prior_period}" if prior_period else "Comparable prior-year period not available"})
            current_pat_margin = pat_margin
            prior_pat_margin = prior.get("PAT Margin (derived)")
            if prior_pat_margin is None and prior.get("Revenue") not in (None, 0) and prior.get("Profit After Tax") is not None:
                prior_pat_margin = prior["Profit After Tax"] / prior["Revenue"] * 100
            profit_status = trend_status(current_pat_margin, prior_pat_margin) if prior_pat_margin is not None else (
                "Positive" if current_pat_margin is not None and current_pat_margin > 0 else
                ("Negative" if current_pat_margin is not None else "Not available"))
            indicators.append({"Dimension": "Profitability", "Indicator": "PAT margin",
                               "Latest reading": f"{current_pat_margin:.1f}%" if current_pat_margin is not None else "Not available",
                               "Assessment": profit_status,
                               "Basis": "PAT ÷ revenue; compared with same period last year where available"})
            current_ratio = latest.get("Current Ratio (derived)")
            indicators.append({"Dimension": "Liquidity", "Indicator": "Current ratio",
                               "Latest reading": f"{current_ratio:.2f}x" if current_ratio is not None else "Not available",
                               "Assessment": "Calculated" if current_ratio is not None else "Not available",
                               "Basis": "Current assets ÷ current liabilities from the same balance-sheet date"})
            total_equity = latest.get("Total Equity")
            debt_equity = borrowings / total_equity if borrowings is not None and total_equity not in (None, 0) else None
            leverage_reading = f"Net debt {display_amount(net_debt)}" if net_debt is not None else (
                f"Debt / equity {debt_equity:.2f}x" if debt_equity is not None else "Not available")
            indicators.append({"Dimension": "Leverage", "Indicator": "Net debt / debt-to-equity",
                               "Latest reading": leverage_reading,
                               "Assessment": "Calculated" if net_debt is not None or debt_equity is not None else "Not available",
                               "Basis": "Borrowings less cash, or borrowings ÷ total equity"})
            cashflow_period = next(
                (period for period in periods
                 if period.startswith("H1 ") and model.get(period, {}).get("Operating Cash Flow") is not None),
                None
            )
            operating_cash = (model.get(cashflow_period, {}).get("Operating Cash Flow")
                              if cashflow_period else latest.get("Operating Cash Flow"))
            cashflow_label = f"{display_amount(operating_cash)} · {cashflow_period}" if cashflow_period else display_amount(operating_cash)
            indicators.append({"Dimension": "Cash flow", "Indicator": "Operating cash flow",
                               "Latest reading": cashflow_label,
                               "Assessment": ("Positive" if operating_cash is not None and operating_cash > 0 else
                                              ("Negative" if operating_cash is not None else "Not available")),
                               "Basis": "Reported year-to-date cash flow; shown separately from quarterly income-statement values"})
            rd = latest.get("R&D Expenditure")
            rd_ratio = rd / revenue * 100 if rd is not None and revenue not in (None, 0) else None
            indicators.append({"Dimension": "Innovation", "Indicator": "R&D investment",
                               "Latest reading": f"{display_amount(rd)} ({rd_ratio:.1f}% of revenue)" if rd is not None and rd_ratio is not None else display_amount(rd),
                               "Assessment": "Reported" if rd is not None else "Not disclosed",
                               "Basis": "R&D expenditure and share of revenue; higher is not automatically better"})
            pbt_margin = latest.get("PBT Margin (derived)")
            indicators.append({"Dimension": "Profitability", "Indicator": "PBT margin",
                               "Latest reading": f"{pbt_margin:.1f}%" if pbt_margin is not None else "Not available",
                               "Assessment": "Calculated" if pbt_margin is not None else "Not available",
                               "Basis": "Profit before tax ÷ revenue"})
            finance_burden = latest.get("Finance Cost / Revenue (derived)")
            indicators.append({"Dimension": "Debt servicing", "Indicator": "Finance costs / revenue",
                               "Latest reading": f"{finance_burden:.1f}%" if finance_burden is not None else "Not available",
                               "Assessment": "Calculated" if finance_burden is not None else "Not available",
                               "Basis": "Finance costs ÷ revenue; interpret alongside debt and operating profit"})
            st.dataframe(pd.DataFrame(indicators), use_container_width=True, hide_index=True)

            st.subheader("Analyst observations")
            observations = []
            if revenue_delta is not None:
                direction = "increased" if revenue_delta >= 0 else "declined"
                observations.append(f"Revenue {direction} **{abs(revenue_delta):.1f}%** versus {prior_period}.")
            if pat is not None and prior.get("Profit After Tax") is not None:
                prior_pat = prior["Profit After Tax"]
                if pat >= 0 > prior_pat:
                    observations.append(f"Profit after tax moved from a loss of **{display_amount(prior_pat)}** to a profit of **{display_amount(pat)}**.")
                elif pat < 0 <= prior_pat:
                    observations.append(f"Profit after tax moved from a profit of **{display_amount(prior_pat)}** to a loss of **{display_amount(pat)}**.")
                elif pat >= 0 and prior_pat >= 0:
                    observations.append(f"Profit after tax changed from **{display_amount(prior_pat)}** to **{display_amount(pat)}**.")
                else:
                    observations.append(f"Loss after tax changed from **{display_amount(prior_pat)}** to **{display_amount(pat)}**.")
            if pat_margin is not None:
                observations.append(f"PAT margin is **{pat_margin:.2f}%** for {latest_period}.")
            if finance_burden is not None:
                observations.append(f"Finance costs are **{finance_burden:.2f}% of revenue**; assess this together with operating earnings and debt.")
            if current_ratio is not None:
                observations.append(f"Current ratio is **{current_ratio:.2f}x**, based on the latest balance-sheet values.")
            if net_debt is not None:
                observations.append(f"Net debt is **{display_amount(net_debt)}**.")
            if operating_cash is not None:
                observations.append(f"Operating cash flow is **{display_amount(operating_cash)}** for **{cashflow_period or latest_period}**.")
            if observations:
                for observation in observations:
                    st.markdown(f"- {observation}")
            else:
                st.info("More reliable financial facts are needed before generating analyst observations.")

            st.divider()
            st.subheader("Historical financial performance")
            trend_options = [m for m in ["Revenue", "EBITDA", "Profit Before Tax", "Profit After Tax", "Finance Costs", "Operating Cash Flow"]
                             if m in facts["metric"].unique() or
                             (m == "EBITDA" and any("EBITDA (derived)" in row for row in model.values()))]
            if trend_options:
                selected_metric = st.selectbox("Financial metric", trend_options)
                # Use a consistent quarter-by-quarter axis. Cumulative H1/FY
                # values are not comparable with single-quarter values.
                quarterly_axis = ["Q2 FY26", "Q3 FY26", "Q4 FY26", "Q1 FY27", "Q2 FY27"]
                chart_rows = [
                    {"Period": period, "Value": model.get(period, {}).get(selected_metric) if model.get(period, {}).get(selected_metric) is not None else model.get(period, {}).get("EBITDA (derived)") if selected_metric == "EBITDA" else None}
                    for period in quarterly_axis
                ]
                chart_df = pd.DataFrame(chart_rows)
                if chart_df["Value"].notna().any():
                    fig = px.line(chart_df, x="Period", y="Value", markers=True,
                                  title=f"{selected_metric} · quarterly trend",
                                  category_orders={"Period": quarterly_axis})
                    fig.update_xaxes(categoryorder="array", categoryarray=quarterly_axis)
                    # Bridge across missing quarters so the available observations
                    # form a readable trend line. Missing periods remain null (no
                    # interpolation) and are explicitly called out below.
                    fig.update_traces(connectgaps=True, line={"dash": "dash"})
                    st.plotly_chart(fig, use_container_width=True)
                    missing_quarters = chart_df.loc[chart_df["Value"].isna(), "Period"].tolist()
                    if missing_quarters:
                        st.caption(
                            "Dashed line bridges missing quarters; no values are estimated for "
                            + ", ".join(missing_quarters)
                            + ". Only the displayed markers are extracted observations. Cumulative H1/FY figures are intentionally excluded."
                        )
                else:
                    st.info("No reviewed quarterly values are available for this metric.")
            else:
                st.info("No trend-ready financial metrics are available yet.")

            with st.expander("Detailed financial data and source evidence"):
                detail = facts.copy()
                detail["Period order"] = detail["reporting_period"].apply(period_sort_key)
                detail = detail.sort_values(["Period order", "metric"], ascending=[False, True])
                detail_columns = ["metric", "reported_value", "unit", "currency", "reporting_period",
                                   "business_segment", "statement_scope", "confidence", "review_status", "filename"]
                detail_columns = [col for col in detail_columns if col in detail.columns]
                show = detail[detail_columns].rename(columns={
                    "metric": "Metric", "reported_value": "Reported value", "unit": "Unit",
                    "currency": "Currency", "reporting_period": "Period",
                    "business_segment": "Business segment", "statement_scope": "Statement scope",
                    "confidence": "Confidence", "review_status": "Review status",
                    "filename": "Source document"
                })
                st.dataframe(show, use_container_width=True, hide_index=True)
                chosen = st.selectbox("Inspect source evidence", facts.index,
                                      format_func=lambda idx: f"{facts.loc[idx, 'metric']} · {facts.loc[idx, 'reporting_period']} · {facts.loc[idx, 'filename']}")
                fact = facts.loc[chosen]
                st.write(f"**Evidence:** {fact['evidence']}")
                st.write(f"**Source page:** {fact['page_number']}")
                st.write(f"**Review status:** {fact['review_status']}")
                st.write(f"**Extraction confidence:** {fact['confidence']}")


st.sidebar.divider()
st.sidebar.caption("DocQuality 360 · Extract → Enrich → Validate")
