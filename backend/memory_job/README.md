# Long-term memory job

This folder builds users' long-term memory, separately from document ingestion (`backend/ingestion_local`)
and from the agents. It does two things:

| What | Who runs it | Identity | Command |
| --- | --- | --- | --- |
| **Build memory** | The scheduled Container Apps job `caj-<prefix>-memory-builder`, daily at 02:30 UTC by default | Its own managed identity `id-<prefix>-memory-builder` | `memory_job.py build` (the image's default) |
| **Create or update a memory index** | Operators, never the job | Your `az login` user (needs Search Service Contributor) | `make memory-index MEMORY_INDEX_NAME=<name> ...` |

Plan: [docs/plans/conversation-history-and-memory.md](../../docs/plans/conversation-history-and-memory.md), phase 3.

## Contents

| File | Purpose |
| --- | --- |
| [`memory_job.py`](memory_job.py) | The CLI: `build` and `create-index NAME ...`. |
| [`memory_index_schema.json`](memory_index_schema.json) | The memory index template. Its `name` is empty; every index gets its own copy with only `name` set. The template's fields are the ones `igm_shared.memory_store` reads and writes. |
| [`Dockerfile`](Dockerfile) | The job image `jobs/memory-builder`, built from `backend/`. It installs `igm_shared` and `igm_kill_switch`, runs as `nobody`, and its default command is `build`. |

The build code itself is `igm_shared.memory_builder` (with `memory_store` and `conversation_store`).
It lives in the shared library because the supervisor uses `memory_store` too: it searches memory at
each turn and deletes it with the user's history.

## `build`: the scheduled run

Each run calls `memory_builder.build_memories()` once:

1. It lists every conversation in the history table.
2. For each conversation 10–90 days old (by its last turn), not yet built for its latest turn, whose
   user turned memory on (`p|memory`):
   - it distils facts from each source agent's replies, and labels them with exactly that agent's
     reply labels;
   - it distils facts about the user from the user's own general prompts (source `user`);
   - it moderates the facts (Content Safety), embeds them, and replaces that conversation's items in
     the index;
   - it marks the conversation built.
3. It deletes items whose conversation is gone or past retention.

A run handles at most 200 conversations; the rest wait for the next run. The build is idempotent,
so a retried or overlapping run does no harm.

**Exit codes:**
- **0:** the run finished.
- **1:** a conversation failed, or the run couldn't start: no `MEMORY_INDEX_NAME` or
  `SEARCH_ENDPOINT`, or the history couldn't be listed.

Azure retries a failed run once (`replica_retry_limit`), and a run times out after an hour. The run's
result is logged to App Insights (`AppRoleName` `igm-pilot.memory-builder`) as `Memory build: {built,
items, failed, orphans, aborted}`.

**Settings** (Terraform sets them on the job, in `infra/modules/container_apps`):

| Variable | Value |
| --- | --- |
| `MEMORY_INDEX_NAME` | `var.memory_index_name`. **No default**: without it nothing is built. |
| `SEARCH_ENDPOINT` | `<gateway>/search` (the APIM facade). |
| `TASK_STORE_ENDPOINT`, `CONVERSATION_STORE_TABLE` | `<gateway>/tables`, `conversations` |
| `CONTENT_SAFETY_ENDPOINT` | `<gateway>/content-safety` |
| `APIM_BASE_URL`, `AOAI_*`, `API_AUDIENCE`, `KILL_SWITCH_*` | `/openai` through APIM, with the kill switch enforced. |
| `AGENT_LABEL_POLICY`, `DOCUMENT_GROUP_SENSITIVITY` | The labels of items, as for the agents. |
| `AZURE_CLIENT_ID` | The job's managed identity. |

**What the job's identity may do** (`infra/modules/identity`):

| Role | Scope | Why |
| --- | --- | --- |
| Storage Table Data Contributor | The `conversations` table only | Read turns and the opt-in; write the "built" marker. |
| Search Index Data Contributor | The memory index only | Write and delete items. |
| Cognitive Services User | Content Safety | Moderate the facts. |
| Agent (app role on the agents app) | `/openai` through APIM | Distil and embed. The kill switch's global and model kills apply. |
| AcrPull | The registry | Pull its image. |

It has no Search service role, so it can't create, change or delete indexes. APIM admits it on
`/tables`, `/search` and `/content-safety` (`infra/apim_outbound.tf`).

## `create-index`: operators

```bash
make memory-index MEMORY_INDEX_NAME=user-lt-memory
make memory-index MEMORY_INDEX_NAME="user-lt-memory team-lt-memory"
```

- **Names:** they're required; there's no default. Each one is checked before any request:
  lowercase letters, digits and single dashes, at most 128 characters. The documents index
  (`SEARCH_INDEX_NAME`, default `hr-docs`) is refused, because its schema would be replaced.
- **Schema:** each index is created or updated from its own copy of the template (`PUT
  /indexes/<name>`). An existing index is updated and its items are kept.
- **Failures:** each index is tried even if an earlier one fails; the command exits 1 if any failed.
- **Credentials:** `SEARCH_ENDPOINT` is the Search service itself (the Makefile reads `terraform
  output search_endpoint`), not the APIM facade. You sign in with your `az login`, or set
  `SEARCH_API_KEY`.

**Order:** create the index before the apply that grants the job and supervisor their roles on it.

**Schema changes:** Azure accepts added fields on an existing index. A changed or removed field
needs the index deleted and created again, which loses every user's memory items.

The supervisor and the job use one index, `var.memory_index_name` in
`infra/env/<stage>/stage.tfvars`. Any other index you create stays empty until that variable names it.

## Operating it

```bash
make memory-job-run      # one run now, outside the schedule
make memory-job-status   # the last runs and their status
```

- **Schedule:** `memory_job_schedule` in `stage.tfvars` (cron, UTC).
- **Image:** `make acr-build` and `make rollout`, or CD (`deploy.yml`, with the agents). The next
  run uses the new image.

**Tests:**
- `backend/tests/test_memory_job.py` (`test.sh` check 4.12) covers the exit codes, the name checks,
  one schema copy per index, the image, and the build's `aborted` count.
- `test.sh` 6.42 and 6.43 check the job's roles, its schedule and its last run in Azure.
