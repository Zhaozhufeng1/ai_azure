# AI Search Ingestion

Builds the Azure AI Search index `hr-docs` and loads the sample HR corpus with per-document access
control (`group_ids`). It also uploads the same documents to Blob Storage for the MCP
`storage_docs` tool. The HR specialist answers only from this index (through the MCP `ai_search`
tool), so **until ingestion has run, HR questions fail** (Phase 6 checks 6.10 and 6.14).

This is the operators' path, from the repo. It does not depend on the event-driven path
([`backend/ingest_docs`](../ingest_docs/README.md), an Azure Function), nor that one on this:
their only contract is the documents index definition, `stss_shared.doc_index`
([`../shared/stss_shared/data/doc_index_schema.json`](../shared/stss_shared/data/doc_index_schema.json)).

## Contents

| File | Purpose |
| --- | --- |
| [`ingest_local.py`](ingest_local.py) | The pipeline (CLI, below). |
| [`sample_docs/manifest.json`](sample_docs/manifest.json) | One entry per document: `id`, `title`, `path`, `group_ids`. |
| `sample_docs/handbook/`, `policies/`, `confidential/` | Four short Markdown HR documents. |
| [`requirements.txt`](requirements.txt) | `httpx`, `pydantic`, `azure-identity`, `azure-search-documents`, `azure-storage-blob`. `ingest_local.py` also imports `stss_shared` (it adds `../shared` to `sys.path`) for `AoaiClient` and `Settings`. Importing it loads the whole package (`stss_shared/__init__.py` imports `agent_app`, `message_bus`, ...), so the shared library's dependencies **and the kill switch package `stss_kill_switch`** must be installed too (`make install`, or `pip install -e ../shared -e ../kill_switch`); otherwise the run stops with `ModuleNotFoundError`. |

## What `ingest_local.py` does

Where it sits:

```
operator (az login) / deploy.yml "ingest" job
   |  python ingest_local.py --all
   +--> AI Search service (direct)  documents index hr-docs  <-- MCP ai_search (via APIM /search)
   +--> APIM /openai                embeddings (Agent app role; APIM kill switch)
   +--> Blob Storage (direct)       hr-docs container        <-- MCP storage_docs (via APIM /blob)
                                         |
                                         +-- BlobCreated --> doc-ingest Function (if
                                             doc_ingest_events_enabled): indexes it again
```

Steps:

```
1. create_index           stss_shared.doc_index ──► AI Search    PUT /indexes/hr-docs
                                                                (direct: Entra token or api-key)
2. upload_documents       load_manifest: manifest.json + DOCUMENT_GROUP_IDS
                            group names ──► object IDs ("public" kept; unmapped ──► exit 1)
                          per document:
                            AoaiClient.embed ──► APIM /openai/deployments/
                                                   text-embedding-3-small/embeddings
                                                 (Bearer token with the Agent role;
                                                  APIM kill switch: global, model ──► 503)
                          batches of 100 ──► AI Search   POST /indexes/hr-docs/docs/index
                                                            (mergeOrUpload, direct)
3. upload_to_blob_storage load_manifest again, then per document:
                            ──► Blob Storage  hr-docs/<manifest path>
                                  metadata: document_id, title (percent-encoded), group_ids
                                  (DefaultAzureCredential, Entra only; skipped without
                                   STORAGE_DOCS_ENDPOINT)
4. verify_index           ──► AI Search   GET /indexes/hr-docs/docs/$count   (> 0, else exit 1)
```

Which steps run depends on the flags (see [CLI](#cli)); `--all` runs all four.

Steps 2 and 3 first load the manifest and resolve its group names to Entra object IDs
(`load_manifest`, see [ACL model](#acl-model)); an unmapped name exits 1 before any document is
uploaded.

1. **Create/update the index** (`create_index`): `PUT {SEARCH_ENDPOINT}/indexes/{SEARCH_INDEX_NAME}?api-version=2024-07-01`
   with its own copy of the shared definition (`stss_shared.doc_index.create_index`). Prints
   `created` (201) or `updated` (204).
2. **Upload documents** (`upload_documents`): for each manifest entry, read the file, request an
   embedding through APIM (`AoaiClient.embed`, deployment `AOAI_EMBEDDING_DEPLOYMENT`), and upload
   `{"@search.action": "mergeOrUpload", "id", "title", "content", "group_ids", "source_blob", "contentVector"}`
   in batches of 100 to `/indexes/{index}/docs/index`. Documents are not chunked: each file is
   one search document.
   - The APIM token comes from `DefaultAzureCredential` for `{API_AUDIENCE}/.default`, run in a
     worker thread (the credential is synchronous). There is no subscription key: APIM `/openai`
     admits the token only if it carries the `Agent` app role. Locally that is your `az login`
     user token (the Azure CLI is pre-authorized for the agents API), which has the role only if
     you are under `ingestion:` in `infra/env/<stage>/people/app-roles.yaml` (the access configuration, `infra/access`;
     sign in again after the assignment so the token carries it); otherwise `/openai` returns 403. In the GitHub
     deploy workflow it is the deploy identity, which has the `Agent` role. The token is fetched
     once per run and passed as `AoaiClient(bearer_token=...)`; if it cannot be fetched, a warning
     is printed and every embedding fails (the run then exits 1, see below).
   - Kill switch: APIM `/openai` refuses a call with 503 while a global kill or a kill of the
     model (`text-embedding-3-small`) is engaged; the embedding then counts as failed. In
     process, `AoaiClient.embed` checks the same kill switch only if `KILL_SWITCH_STATE_URL` is set
     in your environment (`make ingest_local` does not set it), and with no `AGENT_ROLE` only global and
     model kills apply. If you set it, also set `KILL_SWITCH_TOKEN_SCOPE`
     (`api://stss-pilot-agents/.default`), or the state cannot be read and every embedding is
     refused (fail closed).
   - Each vector must have as many dimensions as `contentVector` in the shared definition (1536);
     a mismatch is reported (check `AOAI_EMBEDDING_DEPLOYMENT`) and treated as a missing embedding.
   - Documents without an embedding are still uploaded (keyword search works), but the run then
     **exits 1** listing them, unless `--allow-missing-embeddings` is given.
3. **Upload blobs** (`upload_to_blob_storage`): to container `hr-docs` at `STORAGE_DOCS_ENDPOINT`
   (created if missing), blob name = manifest `path`, metadata `document_id`, `title`
   (percent-encoded: metadata travels as ASCII-only HTTP headers; `storage_docs` decodes it),
   `group_ids` (comma-separated object IDs). Authenticates with `DefaultAzureCredential` (Entra):
   the docs account has shared key access disabled, so account keys, connection strings and
   account SAS do not work. Skipped if `STORAGE_DOCS_ENDPOINT` is not set. (The container itself
   is created by Terraform; the "create if missing" step is then a no-op.)
4. **Verify** (`verify_index`): `GET /indexes/{index}/docs/$count`; prints the count and succeeds
   if it is above 0, otherwise exits 1 (also on an HTTP error or without `SEARCH_ENDPOINT`).

Search authentication: `api-key: SEARCH_API_KEY` if set (the search service still allows key
auth), otherwise an Entra token from `DefaultAzureCredential` (`az login` locally) for
`https://search.azure.com/.default`. Ingestion talks to AI Search and Blob Storage **directly**
(the services' own endpoints), not through APIM; only embeddings go through APIM (`/openai`). The
APIM outbound facades `/search` and `/blob` admit only listed platform managed identities (MCP,
and on `/search` the supervisor and memory job, the doc-ingest Function on both;
`infra/apim_outbound.tf`), never a user, so ingestion cannot use them.

## CLI

Run from `backend/ingestion_local` (the Makefile does `cd backend/ingestion_local`):

| Command | Index | Search upload | Blob upload | Verify |
| --- | --- | --- | --- | --- |
| `python ingest_local.py` | — | yes | yes | — |
| `python ingest_local.py --skip-blob` | — | yes | — | — |
| `python ingest_local.py --create-index` | yes | — | — | — |
| `python ingest_local.py --all` | yes | yes | yes | yes |
| `python ingest_local.py --all --skip-blob` | yes | yes | — | yes |
| `python ingest_local.py --verify` | — | — | — | yes (read-only) |
| `python ingest_local.py --doc-index NAME` | `NAME` only, then exit | — | — | — |

`--create-index` and `--all` create the documents index `SEARCH_INDEX_NAME` (default `hr-docs`).
`--doc-index NAME` creates or updates only the documents index `NAME` (the name is checked first:
lowercase letters, digits and single dashes, at most 128 characters) and exits; it is not
combinable with `--all`/`--create-index`. `make doc-index DOC_INDEX=<name>` (required, no
default) does the same without this folder: `python -m stss_shared.doc_index NAME`.

The schema is a template: each index gets its own copy, read from the file for that index,
with only `name` set (`stss_shared.doc_index.index_schema`).

**Documents only.** Ingestion never creates or writes a long-term memory index: that is the memory
job ([`../memory_job/`](../memory_job/README.md): `make memory-index` creates the index, a scheduled
Container Apps job fills it).

Add `--allow-missing-embeddings` to accept documents without vectors (keyword search only)
instead of failing. Add `--allow-unmapped-groups` to upload manifest group names that
`DOCUMENT_GROUP_IDS` does not map (local dev only: a name matches no real user).

`make ingest_local` installs `requirements.txt` (not `stss_shared` or `stss_kill_switch`: run
`make install` once first), then runs `python ingest_local.py --all` with
`SEARCH_ENDPOINT`, `APIM_BASE_URL`, `STORAGE_DOCS_ENDPOINT` and `DOCUMENT_GROUP_IDS` taken from
the Terraform outputs (`search_endpoint`, `apim_gateway_url`,
`storage_docs_primary_blob_endpoint`, `document_group_ids`) unless
already set in the environment. `--verify` alone is
read-only and is what `scripts/test.sh` check 6.10 runs.

## Index schema

Defined once in [`stss_shared/data/doc_index_schema.json`](../shared/stss_shared/data/doc_index_schema.json)
and read through `stss_shared.doc_index` (test-plan 3.15):

| Field | Type | Attributes |
| --- | --- | --- |
| `id` | `Edm.String` | key, filterable |
| `title` | `Edm.String` | searchable |
| `content` | `Edm.String` | searchable |
| `group_ids` | `Collection(Edm.String)` | filterable, retrievable (ACL) |
| `contentVector` | `Collection(Edm.Single)` | searchable, 1536 dimensions (`text-embedding-3-small`), profile `default-profile` (HNSW `hnsw-algo`) |
| `source_blob` | `Edm.String` | filterable, retrievable: the name of the blob the document came from, within `hr-docs` (e.g. `policies/pto-policy.md`); a blob's documents are found (and deleted) by it |

The vector size of an existing index field cannot be changed: if an index was created with a
different size, delete it (or use a new `SEARCH_INDEX_NAME`) before `--create-index`.

Semantic configuration `default-semantic` (title `title`, content `content`). The MCP
`ai_search` tool currently runs a simple keyword query (`queryType: simple`) with the ACL filter;
it does not use the vector or semantic configuration.

## ACL model

Each document carries `group_ids`. At query time the MCP `ai_search` tool adds
`group_ids/any(g: search.in(g, '<caller groups>,public'))`, using groups from the caller's
verified token only (no groups → `public` documents only). `storage_docs` applies the same rule
to the blob metadata.

| Document | `id` | `group_ids` |
| --- | --- | --- |
| Employee Handbook — Code of Conduct | `hr-handbook-001` | `public` |
| Paid Time Off (PTO) Policy | `hr-leave-policy-001` | `public` |
| Compensation Bands (Confidential) | `hr-comp-bands-001` | `hr-admins` |
| Termination Process (Managers Only) | `hr-term-process-001` | `people-managers`, `hr-admins` |

The manifest names groups; tokens carry group **object IDs**. Terraform creates one Entra
security group per name (`document_groups` in `infra/variables.tf`: `stss-pilot-hr-admins`,
`stss-pilot-people-managers`) and outputs `document_group_ids`, a JSON map of name → object ID.
Ingestion reads it as `DOCUMENT_GROUP_IDS` and stores the **object IDs** in Search and in the blob
metadata; `public` is kept as is. A group name with no mapping stops ingestion (exit 1), because
an ACL holding a name would silently match nobody.

Membership is managed by the access configuration (`infra/access`; one committed file per group,
`infra/env/dev/people/documents/<group>.yaml`, e.g. `hr-admins.yaml`, see
`infra/env/people.example/`, changed in a pull request) and is authoritative:
members added in the portal are removed on the next `make access-apply`. A user's token picks up
a new group at their next sign-in (new token). To add an ACL group: add it to `document_groups`
(platform configuration), `make tf-plan` and `make tf-apply`, add a
`people/documents/<group>.yaml` with its members (merged), `make access-plan` / `make access-apply`, use its key in the manifest, then `make ingest_local`. These
groups grant document access only, unlike `azure_ad_groups` (Contributor).

## Prerequisites

Environment (exported, or filled from Terraform outputs by `make ingest_local`; see
[`../../.env.example`](../../.env.example)):

| Variable | Needed for |
| --- | --- |
| `SEARCH_ENDPOINT` | Required (e.g. `https://srch-stsspilot.search.windows.net`). |
| `SEARCH_INDEX_NAME` | Optional, default `hr-docs`. |
| `SEARCH_API_KEY` | Optional: admin key instead of Entra auth, for AI Search only (the service allows both; Storage has no key option). |
| `APIM_BASE_URL`, `AOAI_EMBEDDING_DEPLOYMENT`, `AOAI_API_VERSION` | Embeddings through APIM (token only, no subscription key). |
| `API_AUDIENCE` | Scope of the token requested for APIM (`{API_AUDIENCE}/.default`). |
| `STORAGE_DOCS_ENDPOINT` | Blob upload (e.g. `https://ststsspilotdocs.blob.core.windows.net/`; the account's own endpoint, not the APIM `/blob` facade the MCP server uses). |
| `DOCUMENT_GROUP_IDS` | Required for the sample manifest: JSON map of group name → Entra object ID (Terraform output `document_group_ids`). Read from the environment directly, not through `Settings`. |

Permissions for the identity running it (`az login`):

- AI Search: **Search Service Contributor** (create the index) and **Search Index Data
  Contributor** (upload). The access configuration grants both to every operator
  (`infra/env/<stage>/people/operators.yaml`, `infra/access/people.tf`) and to the GitHub deploy identity
  (`infra/access/github.tf`). Alternatively set `SEARCH_API_KEY`
  (`az search admin-key show --service-name srch-stsspilot -g rg-stss-architecture-design`).
- Storage: **Storage Blob Data Contributor** on the docs account (an operator role of the access
  configuration: `people/operators.yaml`; also held by the GitHub deploy identity). There is no key
  alternative.
- APIM `/openai`: a token with the `Agent` app role. For a user, add yourself (`- id: <object ID>`,
  `name: <display name>`) under `ingestion:` in `infra/env/dev/people/app-roles.yaml`, open a pull
  request, merge, then `make access-plan` and `make access-apply`, then sign in again
  (`az login`); in CI, the GitHub deploy identity already has it. A plain user token gets 403.
- New role assignments can take a few minutes to apply after `make access-apply`.
- `--verify` needs read access only (Search Index Data Reader or the key).

## Run

From the repository root (settings from the Terraform outputs of `STAGE`, default `dev`; run
`make tf-init` once so the stage's data directory `infra/.terraform-<stage>` can read the remote
state):

```bash
make ingest_local
```

Or by hand:

```bash
cd backend/ingestion_local
pip install -e ../shared
pip install -e ../kill_switch
pip install -r requirements.txt

export TF_DATA_DIR=.terraform-dev   # relative to infra/ (terraform -chdir)
export SEARCH_ENDPOINT="$(terraform -chdir=../../infra output -raw search_endpoint)"
export APIM_BASE_URL="$(terraform -chdir=../../infra output -raw apim_gateway_url)"
export STORAGE_DOCS_ENDPOINT="$(terraform -chdir=../../infra output -raw storage_docs_primary_blob_endpoint)"
export DOCUMENT_GROUP_IDS="$(terraform -chdir=../../infra output -raw document_group_ids)"
python ingest_local.py --all
```

## Notes

- Documents are not chunked: each file is one search document.
- The MCP `ai_search` tool uses keyword search with the ACL filter; vectors are stored for future
  vector or hybrid queries.
- `mergeOrUpload` makes re-runs idempotent: a document with the same `id` is updated, blobs are
  overwritten. Removing an entry from the manifest does **not** delete it from the index or the
  container.
- With `doc_ingest_events_enabled`, the blob upload also triggers the event-driven Function
  ([`../ingest_docs`](../ingest_docs/README.md)), which embeds and upserts the same documents
  again under the same `id` (from the `document_id` metadata) and `source_blob`: harmless.
- Ingestion calls no telemetry setup and runs outside any conversation turn, so it emits no
  turn IDs or Application Insights data of its own.
- The GitHub deploy workflow's `ingest` job (`.github/workflows/deploy.yml`) runs
  `python ingest_local.py --all` as the deploy identity, with the settings from the GitHub environment's
  variables (`SEARCH_ENDPOINT`, `APIM_BASE_URL`, `STORAGE_DOCS_ENDPOINT`, `DOCUMENT_GROUP_IDS`,
  written by `infra/access/github_settings.tf` from the platform outputs: the services' own
  endpoints). It runs when the workflow's `ingest` input is set: by default in a manual run, not
  when CD (`cd.yml`) calls it.
