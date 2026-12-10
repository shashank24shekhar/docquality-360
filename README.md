# DocQuality 360

**Document intelligence for reliable company financial information.**

DocQuality 360 is an experimental Streamlit application that turns financial PDFs into structured, traceable company data. It is designed to demonstrate how document extraction, financial metric normalization, enrichment and quality review can fit into one workflow.

## What it does

- **Document intake:** Upload financial PDFs and associate them with a company and reporting period.
- **Layout-aware extraction:** Inspect PDF text, tables and page-level evidence to identify financial facts.
- **Financial normalization:** Detect reporting periods, currencies and units; normalize supported values while preserving source facts.
- **Company snapshots:** View extracted financial metrics and historical trends across uploaded periods.
- **Enrichment:** Map extracted labels to canonical financial metrics and create a separate enriched data layer.
- **Quality review:** Inspect exceptions and source evidence in a read-only validation workspace.
- **Document management:** Review and remove uploaded test documents when resetting a demo workspace.

## Workflow

`Upload & Extract → Enrich & Update → Validate`

Company Snapshot is available as a separate view of the resulting financial data. The Validate and Intelligent Outcomes workspaces are currently development previews; do not treat them as production-grade assurance or investment recommendations.

## Run locally

Requires Python 3.10+ and Tesseract OCR for scanned-PDF OCR.

```bash
git clone https://github.com/shashank24shekhar/docquality-360.git
cd docquality-360
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
streamlit run app.py
```

On macOS, install Tesseract with `brew install tesseract`. On Ubuntu/Debian, install it with `sudo apt-get install tesseract-ocr`.

## Deploy on Streamlit Community Cloud

1. Push the repository to GitHub.
2. In Streamlit Community Cloud, create an app from this repository and select `app.py` as the entry point.
3. Add the secret below in the app's **Settings → Secrets** only if you want to protect destructive document-management actions with an administrator password:

```toml
ADMIN_DELETE_PASSWORD = "replace-with-a-long-random-password"
```

4. Deploy and test with non-confidential sample financial PDFs.

The app reads `ADMIN_DELETE_PASSWORD` from Streamlit secrets or the environment. Never commit real passwords or `.streamlit/secrets.toml` to Git.

## Important demo limitations

- This is a proof of concept, not an audited financial-data platform.
- Extraction and metric mapping can be incomplete or incorrect. Always verify values against the source document and page evidence.
- Historical FX conversion is not guessed; unresolved currency/unit cases remain flagged.
- The current app stores its SQLite database and uploaded PDFs on the app filesystem. On ephemeral hosting, local files may be lost on restart or redeployment. It is not configured for durable storage, multi-user isolation, authentication or production-grade data protection.
- Do not upload confidential, personal, client or otherwise sensitive documents to a public demo.
- Any illustrative thresholds, trends or development-preview outputs are not investment advice.

## Project structure

- `app.py` — Streamlit application and workflow UI
- `financial_document_engine.py` — reusable financial-document classification and normalization helpers
- `period_utils.py` — reporting-period parsing helpers
- `tests/` — unit tests for the financial document engine

## Tests

Run the financial document engine tests with:

```bash
python -m unittest discover -s tests -v
```

## License

No open-source license has been added yet. Unless a license is added, standard copyright applies and reuse is not automatically permitted.
