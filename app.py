import hashlib
import re
import sqlite3
from datetime import datetime
from pathlib import Path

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


init_db()
def extract_pdf(data):
    with fitz.open(stream=data, filetype="pdf") as pdf:
        texts = [p.get_text("text") or "" for p in pdf]
        return "\n".join(texts), len(pdf), pdf.is_encrypted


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
        text, pages, encrypted = extract_pdf(data)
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

    # Run entity validation even for duplicates, so a duplicate cannot hide a mismatch.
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

    result = score_document(text, pages)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(upload.name).name)
    stored = UPLOAD_DIR / f"{digest[:12]}_{safe}"
    stored.write_bytes(data)

    exceptions = "; ".join(result["notes"])
    with db() as conn:
        conn.execute("""
            INSERT INTO documents (
                filename, company, period, doc_type, pages, characters, revenue, pat,
                extraction_status, quality_score, exceptions, source_hash, processed_at,
                source_path, ticker, validation_status, validation_notes,
                text_extraction_method, batch_id, quality_bucket, readability_score,
                completeness_score, metadata_score, traceability_score, document_category
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            upload.name, storage_company, result["period"], result["doc_type"], pages,
            result["characters"], result["revenue"], result["pat"],
            "Processed", result["score"], exceptions, digest,
            datetime.now().isoformat(timespec="seconds"),
            str(stored.relative_to(BASE_DIR)), ticker or None,
            "Passed heuristic company check", " ".join(result["notes"]),
            "Text extraction" if result["characters"] >= 120 else "OCR required",
            batch_id, result["bucket"], result["readability"], result["completeness"],
            result["metadata"], result["traceability"], result["category"],
        ))
    message = f"Quality score: {result['score']}/100"
    return {"outcome": result["bucket"], "message": message, **result}

def load_docs():
    with db() as conn:
        return pd.read_sql_query("SELECT * FROM documents ORDER BY id DESC", conn)


def load_batches():
    with db() as conn:
        return pd.read_sql_query("SELECT * FROM batches ORDER BY created_at DESC", conn)



def make_batch(files, company, batch_name, ticker=""):
    batch_id = "B-" + datetime.now().strftime("%y%m%d-%H%M%S")
    with db() as conn:
        conn.execute(
            "INSERT INTO batches(batch_id,batch_name,company,created_at,document_count) VALUES(?,?,?,?,?)",
            (batch_id, batch_name, company, datetime.now().isoformat(timespec="seconds"), 0),
        )
    outcomes = []
    for file in files:
        outcomes.append((file.name, process_file(file, company, batch_id, ticker)))
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM documents WHERE batch_id=?", (batch_id,)).fetchone()[0]
        conn.execute("UPDATE batches SET document_count=? WHERE batch_id=?", (count, batch_id))
    return batch_id, outcomes


# ============================================================
# UI
# ============================================================

st.sidebar.title("📊 DocQuality 360")
st.sidebar.caption("Document Quality & Intelligence Observability")
page = st.sidebar.radio(
    "Workspace",
    ["Overview", "Upload Documents", "Extraction Analytics", "Metadata & Enrichment",
     "Validation & Exceptions", "Company Comparison", "Document Explorer"],
)
st.sidebar.divider()
st.sidebar.caption("POC · Rule-based baseline scoring")

st.title("DocQuality 360")
st.caption("Measure the quality and readiness of document collections.")

df = load_docs()

if page == "Overview":
    st.header("Document intelligence observability")
    st.write(
        "A single workspace to assess the quality, completeness and readiness of company "
        "documents — from original PDF intake through extraction, enrichment and validation."
    )

    with st.expander("Platform architecture · from PDF to quality-assessed data", expanded=True):
        st.caption("A staged processing model. The current POC implements baseline PDF text extraction and heuristic checks; later stages are the target architecture.")
        stages = st.columns(4)
        stage_data = [
            ("01 · Original PDF", "Source document", "PDF intake, file identity, duplicate detection and secure storage."),
            ("02 · V1 Extraction", "Content extraction", "Text and page extraction, text density, table signals, scan detection and OCR routing."),
            ("03 · V2 Enrichment", "Context & entities", "Company/entity resolution, reporting period, document type and financial field candidates."),
            ("04 · V3 Validation", "Normalize & validate", "Standardized fields, consistency rules, exceptions, provenance and retrieval readiness."),
        ]
        for col, item in zip(stages, stage_data):
            with col:
                st.markdown("**" + item[0] + "**")
                st.markdown("#### " + item[1])
                st.caption(item[2])
        st.info("Output: quality-assessed, traceable documents ready for downstream search and retrieval. The architecture describes intended stages; it does not imply that every capability is implemented today.")

    st.divider()
    st.subheader("Collection health")
    total_docs = len(df)
    unique_companies = int(df["company"].dropna().nunique()) if total_docs and "company" in df else 0
    avg_score = round(pd.to_numeric(df["quality_score"], errors="coerce").mean(), 1) if total_docs and "quality_score" in df else 0
    poor_count = int((df["quality_bucket"] == "Poor").sum()) if total_docs and "quality_bucket" in df else 0
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Documents processed", f"{total_docs:,}")
    k2.metric("Companies represented", f"{unique_companies:,}")
    k3.metric("Average document score", f"{avg_score}/100" if total_docs else "—")
    k4.metric("Needs attention", f"{poor_count:,}", help="Documents currently in the Poor quality bucket under heuristic baseline rules.")

    if total_docs:
        left, right = st.columns(2)
        with left:
            st.markdown("**Quality distribution**")
            if "quality_bucket" in df:
                bucket_order = ["Good", "Average", "Poor"]
                bucket_counts = df["quality_bucket"].value_counts().reindex(bucket_order, fill_value=0).rename_axis("Quality").reset_index(name="Documents")
                st.plotly_chart(px.bar(bucket_counts, x="Quality", y="Documents", color="Quality", category_orders={"Quality": bucket_order}), use_container_width=True)
        with right:
            st.markdown("**Average quality dimensions**")
            dim_cols = ["readability_score", "completeness_score", "metadata_score", "traceability_score"]
            if all(c in df.columns for c in dim_cols):
                dim_df = pd.DataFrame({
                    "Dimension": ["Readability", "Completeness", "Metadata", "Traceability"],
                    "Average score": [pd.to_numeric(df[c], errors="coerce").mean() for c in dim_cols],
                })
                st.plotly_chart(px.bar(dim_df, x="Dimension", y="Average score", range_y=[0,100]), use_container_width=True)

        st.subheader("Company collection coverage")
        if "company" in df.columns:
            company_summary = df.groupby("company", dropna=False).agg(
                documents=("id", "count"),
                average_score=("quality_score", "mean")
            ).reset_index()
            company_summary["average_score"] = company_summary["average_score"].round(1)
            st.dataframe(company_summary.sort_values("documents", ascending=False), use_container_width=True, hide_index=True)

        st.subheader("Recent documents")
        recent_cols = [c for c in ["filename", "company", "doc_type", "period", "quality_score", "quality_bucket", "processed_at"] if c in df.columns]
        st.dataframe(df[recent_cols].head(8), use_container_width=True, hide_index=True)
    else:
        st.info("No documents have been processed yet. Start by uploading a company-specific PDF batch.")

    st.caption("Scoring note: current scores are transparent rule-based proxies based on extracted text and metadata cues. They are not measured OCR accuracy, factual correctness or a labelled ground-truth quality assessment.")

elif page == "Upload Documents":
    st.header("Build a document collection")
    st.write("Select a company and upload its PDFs. Every upload is grouped into a company-specific batch so you can compare document quality across companies and reporting periods.")

    tab1, tab2 = st.tabs(["Bulk document upload", "Add your own company"])

    with tab1:
        st.subheader("Upload a document batch")
        collection = st.selectbox(
            "Select the company for this batch",
            TRACKED_COMPANIES,
            key="tracked_company",
        )
        batch_name = st.text_input("Batch name", placeholder="e.g. Mixed quality test batch", key="company_batch")
        uploads = st.file_uploader(
            "Drop or select multiple PDF documents",
            type=["pdf"], accept_multiple_files=True, key="company_upload",
            help="Upload PDFs belonging to the selected company. You can include good, poor, scanned, incomplete or non-financial documents to test quality checks.",
        )
        if st.button("Process document batch", type="primary", key="process_company_batch", disabled=not uploads):
            bid, outcomes = make_batch(uploads, collection, batch_name or "Untitled batch")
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
        st.dataframe(
            view[["id","filename","company","batch_id","doc_type","period","quality_score","quality_bucket","document_category"]],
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
