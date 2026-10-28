# AI Search Ingestion

Builds the Azure AI Search index and loads the HR sample corpus with per-document access control.

## Contents

| File | Purpose |
| --- | --- |
| `index_schema.json` | Index definition: `id`, `title`, `content`, `group_ids` (ACL), `contentVector` (hybrid search). |
| `sample_docs/manifest.json` | Maps each doc to its file path and `group_ids`. |
| `sample_docs/**` | Example HR documents (public + confidential). |
| `ingest.py` | Creates the index and uploads documents (embeddings via APIM → AI Foundry). |

## ACL model

Each document carries a `group_ids` collection. At query time the `ai_search` MCP tool builds an
OData filter from the caller's Entra group object IDs (plus `public`). Example classifications in
the sample corpus:

| Document | `group_ids` |
| --- | --- |
| Code of Conduct, PTO Policy | `public` |
| Compensation Bands | `hr-admins` |
| Termination Process | `people-managers`, `hr-admins` |

> Replace the placeholder group names with real Entra **group object IDs** before deploying.

## Run

```bash
pip install -r requirements.txt
# Requires SEARCH_ENDPOINT (+ key or MI) and APIM/embeddings reachable (see ../../.env.example)
python ingest.py --create-index   # create/update index + upload
python ingest.py                  # upload only
python ingest.py --all            # create index + upload documents + blob storage
python ingest.py --skip-blob      # skip blob storage upload
```

The ingestion pipeline also uploads documents to **Azure Blob Storage** (container `hr-docs`)
with `group_ids` stored as blob metadata for ACL enforcement by the MCP `storage_docs` tool.
