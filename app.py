import hashlib
import json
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
    "EBITDA": ["ebitda", "operating earnings"],
    "EBITDA Margin": ["ebitda margin"],
    "Profit After Tax": ["profit after tax", "profit for the period", "net profit", "pat"],
    "PAT Margin": ["pat margin", "net profit margin"],
    "EPS": ["earnings per share", "basic eps", "diluted eps"],
    "Gross Margin": ["gross margin", "gross profit margin"],
    "Net Debt": ["net debt", "net borrowings"],
    "Operating Cash Flow": ["cash flow from operating activities", "cash generated from operations", "operating cash flow"],
    "Capital Expenditure": ["capital expenditure", "capex"],
    "R&D Expenditure": ["research and development expenditure", "r&d expenditure", "research spend"],
}

COMPANY_HINTS = {
    "Sun Pharma": ["sun pharma", "sun pharmaceutical", "sun pharmaceutical industries"],
    "Divi's Laboratories": ["divi's laboratories", "divis laboratories", "divi's labs", "divis labs"],
    "Laurus Labs": ["laurus labs", "laurus laboratories"],
    "Syngene International": ["syngene international", "syngene"],
    "Sai Life Sciences": ["sai life sciences", "sai life"],
}

DOC_TYPES = [
    "Annual Report", "Quarterly Results", "Investor Presentation",
    "Earnings Transcript", "Press Release", "Financial Statements",
    "Other / Not sure",
]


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
            "extraction_score": "INTEGER", "source_hash": "TEXT", "created_at": "TEXT",
        }
        for column, column_type in migrations.items():
            if column not in document_columns:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {column} {column_type}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_company ON documents(company)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_facts_company_period ON financial_facts(company, reporting_period)")


init_db()


def clean_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalized(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def safe_filename(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name)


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
            page_results.append({"page": page_no, "text": page_text, "method": method})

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
        opening_raw = "\\n".join(p["text"] for p in pages[:4])
        metadata_raw = " ".join(str(metadata.get(k) or "") for k in ["title", "subject", "author"])
        candidates = []
        explicit = re.search(
            r"(?:company name|name of the company|corporate name)\\s*[:：-]\\s*([A-Z][A-Za-z0-9&.,'() -]{2,90})",
            opening_raw, re.I
        )
        if explicit:
            candidates.append(clean_text(explicit.group(1)).splitlines()[0][:90])
        legal = re.search(
            r"\\b([A-Z][A-Za-z0-9&.,'() -]{2,75}?(?:Limited|Ltd\\.?|Inc\\.?|Corporation|Corp\\.?|PLC|LLP))\\b",
            opening_raw
        )
        if legal:
            candidates.append(clean_text(legal.group(1)))
        for candidate in candidates:
            candidate = re.sub(r"\\s+", " ", candidate).strip(" .,:;-")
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
    sources = [
        ("Filename", Path(filename).stem, 50),
        ("PDF metadata", " ".join(str(metadata.get(k) or "") for k in ["title", "subject", "keywords"]), 35),
        ("Document text", "\n".join(p["text"] for p in pages), 20),
    ]
    found = []
    patterns = [
        (r"\bFY\s*(20\d{2})\s*[-/]?\s*Q\s*([1-4])\b", "fyq"),
        (r"\bQ\s*([1-4])\s*[-/]?\s*FY\s*(20\d{2})\b", "qfy"),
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
                    label = f"FY{g[1][-2:]} Q{g[0]}"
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
    match = re.search(r"\(?-?\d+(?:\.\d+)?\)?", raw)
    if not match:
        return None
    number = float(match.group(0).replace("(", "-").replace(")", ""))
    if "%" in raw:
        return number
    return number


def extract_financial_facts(page_results, tables, reporting_period):
    """Extract labelled values from table rows first, then nearby text lines."""
    facts = []
    seen = set()

    def add(metric, value, page, evidence, confidence):
        key = (metric, clean_text(value).lower(), page)
        if key in seen or not clean_text(value):
            return
        seen.add(key)
        currency = "INR" if "₹" in evidence or re.search(r"\b(rs\.?|inr)\b", evidence, re.I) else (
            "USD" if "$" in evidence or re.search(r"\busd\b", evidence, re.I) else None)
        unit_match = re.search(r"\b(crores?|cr|lakhs?|lacs?|millions?|mn|billions?|bn)\b", evidence, re.I)
        unit = unit_match.group(1) if unit_match else ("%" if "%" in evidence else None)
        facts.append({
            "metric": metric, "reported_value": clean_text(value),
            "numeric_value": parse_number(value), "unit": unit, "currency": currency,
            "period": reporting_period, "page": page, "evidence": clean_text(evidence)[:600],
            "confidence": confidence,
        })

    # Table rows preserve neighbouring cells, reducing the chance of mixing values.
    for table in tables:
        rows = table.get("rows", [])
        for row in rows:
            joined = " | ".join(row)
            low = normalized(joined)
            for metric, aliases in METRICS.items():
                if any(normalized(a) in low for a in aliases):
                    values = []
                    for cell in row:
                        if re.search(r"\d", cell) and not any(normalized(a) in normalized(cell) for a in aliases):
                            values.append(cell)
                    if values:
                        add(metric, values[0], table["page"], joined, "Medium")

    # Text fallback captures labelled values with a short, same-line context window.
    for page in page_results:
        lines = [clean_text(x) for x in page["text"].splitlines() if clean_text(x)]
        for i, line in enumerate(lines):
            low = normalized(line)
            for metric, aliases in METRICS.items():
                if any(normalized(a) in low for a in aliases):
                    candidate = line
                    if not re.search(r"\d", candidate) and i + 1 < len(lines):
                        candidate += " | " + lines[i + 1]
                    match = re.search(r"(-?\(?\d[\d,]*(?:\.\d+)?\)?\s*%?)", candidate)
                    if match:
                        add(metric, match.group(1), page["page"], candidate, "Medium" if page["method"] == "Native text" else "Low")
    return facts


def extraction_score(company, period, pages, text, tables, facts):
    parts = {
        "Company identified": 30 if company else 0,
        "Reporting period identified": 30 if period else 0,
        "Readable content": 20 if len(text.strip()) >= 500 else (10 if text.strip() else 0),
        "Layout / tables captured": 10 if tables else 0,
        "Financial candidates found": 10 if facts else 0,
    }
    return min(100, sum(parts.values())), parts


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
                INSERT INTO financial_facts (
                    document_id, company, metric, reported_value, numeric_value,
                    unit, currency, reporting_period, page_number, evidence,
                    confidence, review_status, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                doc_id, company, fact["metric"], fact["reported_value"],
                fact["numeric_value"], fact["unit"], fact["currency"],
                reporting_period, fact["page"], fact["evidence"],
                fact["confidence"], "Pending review", datetime.now().isoformat(timespec="seconds")
            ))
        return int(doc_id), False


def load_documents():
    with db() as conn:
        return pd.read_sql_query("SELECT * FROM documents ORDER BY created_at DESC", conn)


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


# ============================================================
# UI
# ============================================================

st.title("📊 DocQuality 360")
st.caption("Document intelligence for reliable company financial information.")

module = st.sidebar.radio("Workspace", ["Upload & Extract", "Company Snapshot"])
st.sidebar.divider()
st.sidebar.caption("Upload → Identify → Confirm → Extract → Snapshot")

if module == "Upload & Extract":
    st.header("Upload & Extract")
    st.write("Upload a PDF. The system examines its filename, embedded metadata, every page of text, scanned page images and table layout before proposing the company and reporting period.")
    uploads = st.file_uploader("Upload financial PDF documents", type=["pdf"], accept_multiple_files=True)

    if uploads:
        if st.button("Scan documents", type="primary", use_container_width=True):
            st.session_state["scan_results"] = []
            progress = st.progress(0)
            for index, upload in enumerate(uploads):
                try:
                    raw = extract_pdf(upload.getvalue())
                    companies = company_candidates(upload.name, raw["metadata"], raw["page_results"])
                    periods = period_candidates(upload.name, raw["metadata"], raw["page_results"])
                    company = companies[0]["company"] if companies and companies[0]["score"] >= 20 else ""
                    period = periods[0]["period"] if periods else ""
                    facts = extract_financial_facts(raw["page_results"], raw["tables"], period)
                    score, score_parts = extraction_score(company, period, raw["page_results"], raw["text"], raw["tables"], facts)
                    raw.update({
                        "filename": upload.name, "upload": upload,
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
                    key=f"company_{i}", help="Edit the detected company or enter a new company name."
                )
                period_options = [x["period"] for x in item["period_candidates"]]
                period_value = right.text_input(
                    "Reporting period — confirm carefully", value=item["suggested_period"],
                    key=f"period_{i}", help="Examples: FY26 Q3, FY 2026, FY27 Q1."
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
                    key=f"type_{i}"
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

                if st.button("Commit this document", key=f"commit_{i}", type="primary",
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
                    if duplicate:
                        st.warning(f"Already uploaded: document record #{doc_id}. No duplicate was created.")
                    else:
                        st.success(f"Document committed as record #{doc_id}. Stage 1 complete.")
                    item["committed"] = True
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
            fact_df = pd.read_sql_query("SELECT metric, reported_value, unit, currency, reporting_period, page_number, confidence, review_status, evidence FROM financial_facts WHERE document_id=? ORDER BY id", conn, params=(int(selected_id),))
        if not fact_df.empty:
            st.dataframe(fact_df, use_container_width=True, hide_index=True)
        else:
            st.info("No financial fact candidates stored for this document.")

else:
    st.header("Company Snapshot")
    st.write("A company-level view built from uploaded documents and their extracted financial facts. This is separate from document-quality scoring.")
    with db() as conn:
        company_rows = conn.execute("SELECT DISTINCT company FROM documents WHERE company IS NOT NULL AND TRIM(company)<>'' ORDER BY company").fetchall()
    companies = [r["company"] for r in company_rows]
    if not companies:
        st.info("Upload and commit a company document first. The company will appear here automatically.")
    else:
        company = st.selectbox("Company", companies)
        with db() as conn:
            docs = pd.read_sql_query(
                "SELECT id, filename, reporting_period, doc_type, extraction_score, created_at FROM documents WHERE company=? ORDER BY created_at DESC",
                conn, params=(company,))
            facts = pd.read_sql_query(
                "SELECT f.*, d.filename FROM financial_facts f JOIN documents d ON d.id=f.document_id WHERE f.company=? ORDER BY f.id DESC",
                conn, params=(company,))
        a, b, c = st.columns(3)
        a.metric("Documents", len(docs))
        b.metric("Average extraction score", f"{docs['extraction_score'].mean():.0f}/100" if not docs.empty else "—")
        c.metric("Financial candidates", len(facts))
        st.subheader("Document coverage")
        if not docs.empty:
            st.dataframe(docs, use_container_width=True, hide_index=True)
        st.subheader("Financial highlights")
        if facts.empty:
            st.info("No financial facts have been extracted for this company yet.")
        else:
            # Keep all source rows accessible; latest candidate per metric/period is used for the snapshot.
            facts["sort_date"] = pd.to_datetime(facts["created_at"], errors="coerce")
            latest = facts.sort_values("sort_date").drop_duplicates(
                subset=["metric", "reporting_period"], keep="last"
            ).copy()
            latest["Health indicator"] = latest.apply(
                lambda r: company_health_status(r["metric"], r["numeric_value"]), axis=1
            )
            margin_signals = latest[latest["metric"].isin(["EBITDA Margin", "PAT Margin"])]["Health indicator"].tolist()
            usable_signals = [x for x in margin_signals if x in ("Green", "Amber", "Red")]
            if not usable_signals:
                overall_health = "Not enough data"
            elif "Red" in usable_signals:
                overall_health = "Red"
            elif "Amber" in usable_signals:
                overall_health = "Amber"
            else:
                overall_health = "Green"
            st.metric("Indicative company health", overall_health)
            st.caption("Overall signal uses available EBITDA and PAT margin indicators only; it is provisional until thresholds are approved by sector.")
            show = latest[["metric", "reported_value", "unit", "currency", "reporting_period",
                           "Health indicator", "confidence", "review_status", "filename"]].rename(columns={
                "metric": "Metric", "reported_value": "Reported value", "unit": "Unit",
                "currency": "Currency", "reporting_period": "Period", "confidence": "Extraction confidence",
                "review_status": "Review status", "filename": "Source document"
            })
            st.dataframe(show, use_container_width=True, hide_index=True)
            trend_metric = st.selectbox("Trend metric", sorted(latest["metric"].unique()))
            trend = latest[latest["metric"] == trend_metric].copy()
            trend["Value"] = pd.to_numeric(trend["numeric_value"], errors="coerce")
            trend = trend.dropna(subset=["Value"])
            if len(trend) >= 2:
                fig = px.line(trend.sort_values("sort_date"), x="reporting_period", y="Value",
                              markers=True, title=f"{trend_metric} across reported periods")
                st.plotly_chart(fig, use_container_width=True)
            else:
                st.caption("Upload more reporting periods to see a trend.")
            st.caption("Green / Amber / Red bands are currently illustrative for selected margin metrics only. Other metrics show Trend required; missing data is Not available, never automatically Red.")
            with st.expander("Source evidence and provenance"):
                chosen = st.selectbox("Inspect a financial fact", latest.index,
                                      format_func=lambda idx: f"{latest.loc[idx, 'metric']} · {latest.loc[idx, 'reporting_period']} · {latest.loc[idx, 'filename']}")
                fact = latest.loc[chosen]
                st.write(f"**Evidence:** {fact['evidence']}")
                st.write(f"**Source page:** {fact['page_number']}")
                st.write(f"**Review status:** {fact['review_status']}")
                st.write(f"**Confidence:** {fact['confidence']}")

st.sidebar.divider()
st.sidebar.caption("DocQuality 360 · Upload & Extract + Company Snapshot")
