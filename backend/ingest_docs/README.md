# Event-driven document ingestion (Azure Function)

Upload, replace or delete a document in the `hr-docs` container, and the
documents index follows within seconds. No pipeline to run.

```
hr-docs container ──BlobCreated / BlobDeleted──▶ Event Grid system topic egst-<prefix>-docs
   (docs storage)     names ending .md / .txt      │  subscription docs-to-doc-ingest,
                      (doc_ingest_blob_suffixes)   │  writes with its own identity;
                                                   │  undeliverable for 24 h ─▶ st<prefix>evdl
                                                   ▼
                                 queue doc-events  (st<prefix>func, messages kept 7 days)
                                                   ▲  polled (pull) with the Function's identity
                                                   │  12 failed attempts ─▶ doc-events-poison
                                 func-<prefix>-doc-ingest  (Flex Consumption, Python 3.11)
                                   │ APIM /blob    read the blob and its metadata
                                   │ APIM /openai  embed the text (Agent app role, kill switch)
                                   ▼ APIM /search  upsert / delete in the documents index
                                 hr-docs index  (group_ids = the blob's ACL, source_blob)
```

Inside the Function, one message:

```
function_app.ingest_docs(msg)
  parse_queue_message ── not one event ──▶ log "Queue message <id> ignored", acknowledge
  DocIngestor.handle_event(event_type, subject)
    parse_subject; other container or event type ──▶ Outcome "ignored"
    sync_blob(blob)
      BlobReader.get ── 404 ──▶ SearchIndex.ids_from_blob + delete       ──▶ "removed"
      _document: parse_group_ids, document_key, decode_text,
                 AoaiClient.embed (kill switch), vector size check
          RejectedDocument ──▶ delete everything from this blob           ──▶ "rejected"
      SearchIndex.upsert (mergeOrUpload); delete other ids from the blob  ──▶ "indexed"
  TransientError / other exception ──▶ raised: the message is retried
```

Pull, not push: nothing calls the Function, so it has no trigger endpoint and
no function key. See "Why a queue" below.

This folder depends on no other ingestion folder, and none on it. Its only
contract with the operators' path is the documents index definition,
`stss_shared.doc_index`
([`stss_shared/data/doc_index_schema.json`](../shared/stss_shared/data/doc_index_schema.json)):
the fields, and the vector size it checks embeddings against.

| Path | What | When |
|---|---|---|
| **`backend/ingest_docs`** (this one) | Any blob in `hr-docs` → the documents index | On every blob event |
| [`backend/ingestion_local`](../ingestion_local/README.md) | The repo's sample corpus → blobs + index | By hand (`make ingest_local`) |
| [`backend/memory_job`](../memory_job/README.md) | Users' conversations → the long-term memory index | Daily schedule |
| `stss_shared.doc_index` | The documents index definition, and creating it | By hand (`make doc-index`) |

## Files

| File | Purpose |
|---|---|
| [`ingest_docs.py`](ingest_docs.py) | The logic: event → current blob state → index. No Azure Functions import, so it's unit-tested directly. |
| [`function_app.py`](function_app.py) | The Function: a queue trigger `ingest_docs` on `doc-events` that parses the message (`parse_queue_message`) and calls `DocIngestor.handle_event`. |
| [`host.json`](host.json) | Functions host settings: extension bundle 4.x, 10-minute timeout, no log sampling, and the queue settings (below). |
| [`requirements.txt`](requirements.txt) | `azure-functions`, `httpx`. `stss_shared` (the index definition, `AoaiClient`, tokens) and `stss_kill_switch` are added at packaging time (deploy.yml). |

## What one event does

Event Grid and the queue deliver **at least once** and **not in order**. The event type is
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
| `group_ids` | yes | Comma-separated Entra **group object IDs**, or `public`. Group *names* are refused: tokens carry object IDs, so a name would match no user. IDs are lowercased and duplicates dropped. |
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
A queue message that isn't one blob event (not JSON, no event type or
subject) is acknowledged too: `Queue message <id> ignored: <reason>`. An event
for another container, of another type, or with a subject that isn't a blob
is acknowledged as `Document ignored`.

### Retried (transient: the Function fails and the message comes back)

- HTTP 429 or 5xx from APIM, Blob Storage or Search; network errors
- the embedding call failing, including an **engaged kill switch**
- any other HTTP error (for example 403 while a role assignment propagates)

The failed message becomes visible again after `visibilityTimeout` (5 minutes)
and is retried, up to `maxDequeueCount` (12) attempts, about an hour. Then the
host moves it to `doc-events-poison`. To replay, upload the blob again or set
its metadata again (a new BlobCreated event), or move the poison messages back
to `doc-events`.

Event Grid's own dead-letter container (`deadletter` in its own account
`st<prefix>evdl`; `terraform output doc_ingest_deadletter_url`) only gets events
it could not write to the queue within 24 hours (up to 30 delivery attempts), for
example while its queue role is missing. It has an account of its own because Event Grid accepts only an
account-scoped role for dead-lettering, and that role must not reach the
Function's runtime account (its code package).

### Queue settings (`host.json`)

| Setting | Value | Why |
|---|---|---|
| `maxPollingInterval` | 10 s | An idle queue is polled at most every 10 s (the host backs off from 100 ms). A new document waits at most that long, plus a cold start. |
| `batchSize`, `newBatchThreshold` | 4, 0 | At most 4 messages at once per instance; with `doc_ingest_max_instances` this caps the embedding calls. |
| `visibilityTimeout` | 5 min | The wait before a failed message is retried. |
| `maxDequeueCount` | 12 | Attempts before the poison queue (about an hour). |
| `messageEncoding` | `none` | The message is read as written; `parse_queue_message` accepts plain or base64-encoded JSON. |

## Why a queue

| Concern | How it's handled |
|---|---|
| No secrets | Event Grid writes with its system-assigned identity (Storage Queue Data Message Sender on the `st<prefix>func` account: Event Grid refuses one scoped to the queue); the host reads with the Function's identity (Storage Queue Data Contributor on `st<prefix>func`). No function key, no account key. A push subscription would need the `eventgrid_extension` system key. |
| A burst of uploads hits the embedding quota | Messages wait in the queue; `host.json` and `doc_ingest_max_instances` (default 2) cap the work. 429s are retried. |
| Long outages, such as the kill switch on all day | Messages keep for 7 days while nothing reads them; failed attempts end in the poison queue, where they can be moved back. |
| Duplicates and reordering | The handler is idempotent and reads the current state. |
| Inbound access | None for the trigger. The public endpoint is for deployment only, and publishing passwords are off. |

The cost: up to 10 s of polling delay, and a little polling when the queue is
idle.

## Identity and access

Its own user-assigned identity, `id-<prefix>-doc-ingest`. Every call goes through
the APIM facades:

| Call | Facade | Role (Terraform) |
|---|---|---|
| Read the blob and its metadata | `/blob` | Storage Blob Data Reader on the `hr-docs` container (`infra/modules/identity`) |
| Embeddings, kill switch state | `/openai`, `/governance` | `Agent` app role (`infra/modules/identity`) |
| Upsert, find by `source_blob`, delete | `/search` | Search Index Data Contributor on the documents index only (`infra/modules/identity`). No Search service role: it can't change the index definition. |
| Host state, package download | its own storage account | Storage Blob Data Owner on `st<prefix>func` (`infra/modules/doc_ingest`) |
| The queue trigger (`doc-events`, `doc-events-poison`) | its own storage account | Storage Queue Data Contributor on `st<prefix>func` (`infra/modules/doc_ingest`) |
| Host telemetry | Application Insights | Monitoring Metrics Publisher (`infra/modules/identity`; local auth is off there) |

The facades admit its client ID (`apim_outbound.tf`: `blob`, `search`).

## Settings

Set by Terraform as app settings (`infra/modules/doc_ingest`):

| Variable | Value |
|---|---|
| `STORAGE_DOCS_ENDPOINT` | `<apim>/blob` |
| `DOCS_CONTAINER` | `hr-docs` |
| `SEARCH_ENDPOINT` | `<apim>/search` |
| `SEARCH_INDEX_NAME` | `var.search_index_name` (`hr-docs`) |
| `APIM_BASE_URL`, `API_AUDIENCE` (`api://stss-pilot-agents`), `AOAI_EMBEDDING_DEPLOYMENT`, `AOAI_API_VERSION` | Embeddings through APIM |
| `KILL_SWITCH_STATE_URL`, `KILL_SWITCH_TOKEN_SCOPE` | The kill switch (`AoaiClient` enforces it) |
| `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` | The user-assigned identity |
| `AzureWebJobsStorage__*` | Identity-based host storage and the queue trigger's connection (no keys) |
| `APPLICATIONINSIGHTS_CONNECTION_STRING`, `APPLICATIONINSIGHTS_AUTHENTICATION_STRING` | Host telemetry, signed in with the user-assigned identity (`Authorization=AAD;ClientId=...`) |
| `MAX_DOCUMENT_CHARS`, `VECTOR_DIMENSIONS` | Optional: 24000, 1536 |

## Setup (once)

1. **Create or update the index** from the shared definition, which has the
   filterable `source_blob` field deletes use (adding a field is a
   non-breaking update). Run it as an operator, since the Function can't
   change the index:

   ```bash
   make doc-index DOC_INDEX=hr-docs     # python -m stss_shared.doc_index hr-docs
   ```

   Documents indexed before the field existed have no `source_blob`, so
   deleting their blob leaves them in the index. Re-upload those blobs once
   events are on (step 4), and the Function sets it.

2. **Create the Function** (Terraform):

   ```bash
   make tf-plan STAGE=dev
   make tf-apply STAGE=dev
   ```

   This creates the identity, its roles and facade access, the Function App,
   its storage and the `doc-events` queues, and the Event Grid system topic.

3. **Deploy the code.** deploy.yml's `functions` input, on by default, and in CD:

   ```bash
   gh workflow run deploy.yml --ref main -f environment=dev \
     -f agents=false -f frontend=false -f ingest=false -f functions=true
   ```

4. **Turn the events on:** in `infra/env/dev/stage.tfvars`, set

   ```hcl
   doc_ingest_events_enabled = true
   ```

   then plan and apply. Only blobs whose names end in `doc_ingest_blob_suffixes`
   (default `.md`, `.txt`) send events. This can go with step 2: the subscription writes to
   the queue, not the Function, so events just wait until the code is
   deployed.

## Try it

```bash
az storage blob upload \
  --account-name ststsspilotdocs --container-name hr-docs --auth-mode login \
  --name policies/remote-work.md --file remote-work.md \
  --metadata group_ids=public document_id=hr-remote-work-001 title=Remote%20Work%20Policy

az storage blob delete \
  --account-name ststsspilotdocs --container-name hr-docs --auth-mode login \
  --name policies/remote-work.md
```

Logs: Application Insights, `traces | where message startswith "Document "`.

Act 3 of [`docs/demo-runbooks/KB-access-trimming-demo-runbook.md`](../../docs/demo-runbooks/KB-access-trimming-demo-runbook.md)
demos this live: a manager-only document published with its ACL, its audience widened, a
broken ACL taking it out of the index, and the delete.

## Tests

```bash
python -m pytest backend/tests/test_ingest_docs.py -q    # 46 tests (test-plan 3.14)
python -m pytest backend/tests/test_doc_index.py -q      # the shared index definition (3.15)
```

They use fakes for the blob source, the index and the embedder, and
`httpx.MockTransport` for the `/blob` and `/search` requests. Nothing calls Azure.

## Other writers to the same index

Anything else that uploads to `hr-docs` and indexes the same documents (such
as `make ingest_local` for the sample corpus) triggers this Function too, so those
documents are embedded twice. That's harmless as long as the writer uses the
same `document_id` and `source_blob`: the same document is upserted again.
