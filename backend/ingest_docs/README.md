# Event-driven document ingestion (Azure Function)

Upload, replace or delete a document in the `hr-docs` container, and the
documents index follows within seconds. No pipeline to run.

```
hr-docs container ──BlobCreated / BlobDeleted──▶ Event Grid system topic
   (docs storage)                                  │  retries up to 24 h, then dead-letters
                                                   ▼
                                 func-<prefix>-doc-ingest  (Flex Consumption, Python 3.11)
                                   │ APIM /blob    read the blob and its metadata
                                   │ APIM /openai  embed the text (Agent app role, kill switch)
                                   ▼ APIM /search  upsert / delete in the documents index
                                 hr-docs index
```

There's no queue: Event Grid's retries and its dead-letter container are
enough for one-document events. See "Why no queue" below.

This folder depends on no other ingestion folder, and none on it. Its only
contract with the operators' path is the documents index definition,
`igm_shared.doc_index`
([`igm_shared/data/doc_index_schema.json`](../shared/igm_shared/data/doc_index_schema.json)):
the fields, and the vector size it checks embeddings against.

| Path | What | When |
|---|---|---|
| **`backend/ingest_docs`** (this one) | Any blob in `hr-docs` → the documents index | On every blob event |
| [`backend/ingestion_local`](../ingestion_local/README.md) | The repo's sample corpus → blobs + index | By hand (`make ingest_local`) |
| [`backend/memory_job`](../memory_job/README.md) | Users' conversations → the long-term memory index | Daily schedule |
| `igm_shared.doc_index` | The documents index definition, and creating it | By hand (`make doc-index`) |

## Files

| File | Purpose |
|---|---|
| [`ingest_docs.py`](ingest_docs.py) | The logic: event → current blob state → index. No Azure Functions import, so it's unit-tested directly. |
| [`function_app.py`](function_app.py) | The Function: an Event Grid trigger `ingest_docs` that calls `DocIngestor.handle_event`. |
| [`host.json`](host.json) | Functions host settings: extension bundle 4.x, 10-minute timeout, no log sampling. |
| [`requirements.txt`](requirements.txt) | `azure-functions`, `httpx`. `igm_shared` (the index definition, `AoaiClient`, tokens) and `igm_kill_switch` are added at packaging time (deploy.yml). |

## What one event does

Event Grid delivers **at least once** and **not in order**. The event type is
only a hint: the handler reads the blob's **current** state and makes the index
match it, so a redelivery or a late event can't undo a newer change.

| Blob now | Result |
|---|---|
| Exists, metadata valid | Embed the text and upsert one index document (`mergeOrUpload`). Any other document from the same blob (its `document_id` changed) is deleted. |
| Gone | Every index document whose `source_blob` is this blob is deleted. |
| Exists, but rejected (see below) | **Not indexed**, and any earlier document from it is deleted (fail closed). The event is acknowledged, not retried. |

### The blob's metadata is its access control

Set by whoever uploads the blob:

| Metadata | Required | Meaning |
|---|---|---|
| `group_ids` | yes | Comma-separated Entra **group object IDs**, or `public`. Group *names* are refused: tokens carry object IDs, so a name would match no user. |
| `document_id` | no | The index key (letters, digits, `_`, `-`, `=`). Default: derived from the blob name (URL-safe base64). |
| `title` | no | Percent-encoded (metadata is ASCII-only HTTP headers). Default: the file name without its extension. |

**Whoever can write to `hr-docs` (Storage Blob Data Contributor) decides who
can read a document.** That role is the ingestion authority: give it only to
the people and pipelines that publish HR documents.

### Rejected (permanent, not retried)

- `group_ids` missing, empty, or not object IDs / `public`
- `document_id` with characters an index key can't have
- not UTF-8 text, or empty
- more than `MAX_DOCUMENT_CHARS` (24,000 by default): one embedding takes about 8,000 tokens, and documents aren't chunked
- an embedding whose size isn't the index's (1,536)

The Function logs these as warnings: `Document rejected: blob=... <reason>`.

### Retried (transient: the Function fails and Event Grid redelivers)

- HTTP 429 or 5xx from APIM, Blob Storage or Search; network errors
- the embedding call failing, including an **engaged kill switch**
- any other HTTP error (for example 403 while a role assignment propagates)

Event Grid retries with exponential backoff, up to 30 attempts in 24 hours, then
writes the event to the dead-letter container (`terraform output
doc_ingest_deadletter_url`). To replay a dead-lettered blob, upload it again,
or set its metadata again: that raises a new BlobCreated event.

## Why no queue

| Concern | How it's handled without Service Bus |
|---|---|
| A burst of uploads hits the embedding quota | `doc_ingest_max_instances` (default 2) caps the instances. 429s are retried by Event Grid. |
| Long outages, such as the kill switch on all day | Retried for 24 hours, then dead-lettered. Replay by re-uploading. |
| Duplicates and reordering | The handler is idempotent and reads the current state. |
| Inbound access | Event Grid calls the function through its system key (`azure_function_endpoint`). No publishing passwords (basic auth off). |

Add a queue only if you need tight throttling, replay of long outages without
re-uploading, or a function with no public endpoint.

## Identity and access

Its own user-assigned identity, `id-<prefix>-doc-ingest`. Every call goes through
the APIM facades:

| Call | Facade | Role (Terraform) |
|---|---|---|
| Read the blob and its metadata | `/blob` | Storage Blob Data Reader on the `hr-docs` container (`infra/modules/identity`) |
| Embeddings, kill switch state | `/openai`, `/governance` | `Agent` app role (`infra/modules/identity`) |
| Upsert, find by `source_blob`, delete | `/search` | Search Index Data Contributor on the documents index only (`infra/modules/identity`). No Search service role: it can't change the index definition. |
| Host state, package download | its own storage account | Storage Blob Data Owner on `st<prefix>func` (`infra/modules/doc_ingest`) |

The facades admit its client ID (`apim_outbound.tf`: `blob`, `search`).

## Settings

Set by Terraform as app settings (`infra/modules/doc_ingest`):

| Variable | Value |
|---|---|
| `STORAGE_DOCS_ENDPOINT` | `<apim>/blob` |
| `DOCS_CONTAINER` | `hr-docs` |
| `SEARCH_ENDPOINT` | `<apim>/search` |
| `SEARCH_INDEX_NAME` | `var.search_index_name` (`hr-docs`) |
| `APIM_BASE_URL`, `API_AUDIENCE`, `AOAI_EMBEDDING_DEPLOYMENT`, `AOAI_API_VERSION` | Embeddings through APIM |
| `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE` | The kill switch (`AoaiClient` enforces it) |
| `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` | The user-assigned identity |
| `AzureWebJobsStorage__*` | Identity-based host storage (no keys) |
| `MAX_DOCUMENT_CHARS`, `VECTOR_DIMENSIONS` | Optional: 24000, 1536 |

## Setup (once)

1. **Create or update the index** from the shared definition, which has the
   filterable `source_blob` field deletes use (adding a field is a
   non-breaking update). Run it as an operator, since the Function can't
   change the index:

   ```bash
   make doc-index DOC_INDEX=hr-docs     # python -m igm_shared.doc_index hr-docs
   ```

   Documents indexed before the field existed have no `source_blob`, so
   deleting their blob leaves them in the index. Re-upload those blobs once
   events are on (step 4), and the Function sets it.

2. **Create the Function** (Terraform, with events still off):

   ```bash
   make tf-plan STAGE=dev
   make tf-apply STAGE=dev
   ```

   This creates the identity, its roles and facade access, the Function App
   and its storage, and the Event Grid system topic.

3. **Deploy the code.** deploy.yml's `functions` input, on by default, and in CD:

   ```bash
   gh workflow run deploy.yml --ref main -f environment=dev \
     -f agents=false -f frontend=false -f ingest=false -f functions=true
   ```

4. **Turn the events on:** in `infra/env/dev/stage.tfvars`, set

   ```hcl
   doc_ingest_events_enabled = true
   ```

   then plan and apply. The event subscription needs the function to exist,
   which is why this comes after step 3.

## Try it

```bash
az storage blob upload \
  --account-name stigmpilotdocs --container-name hr-docs --auth-mode login \
  --name policies/remote-work.md --file remote-work.md \
  --metadata group_ids=public document_id=hr-remote-work-001 title=Remote%20Work%20Policy

az storage blob delete \
  --account-name stigmpilotdocs --container-name hr-docs --auth-mode login \
  --name policies/remote-work.md
```

Logs: Application Insights, `traces | where message startswith "Document "`.

## Tests

```bash
python -m pytest backend/tests/test_ingest_docs.py -q    # 37 tests (test-plan 3.14)
python -m pytest backend/tests/test_doc_index.py -q      # the shared index definition (3.15)
```

They use fakes for the blob source, the index and the embedder, and
`httpx.MockTransport` for the `/blob` and `/search` requests. Nothing calls Azure.

## Other writers to the same index

Anything else that uploads to `hr-docs` and indexes the same documents (such
as `make ingest_local` for the sample corpus) triggers this Function too, so those
documents are embedded twice. That's harmless as long as the writer uses the
same `document_id` and `source_blob`: the same document is upserted again.
