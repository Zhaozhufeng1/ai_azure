"""Azure Function `ingest_docs`: queue message (one blob event) -> the documents index.

Event Grid (system topic on the docs storage account, infra/modules/doc_ingest)
writes BlobCreated and BlobDeleted events for the `hr-docs` container to the
queue `doc-events` on the Function's own storage account. The host pulls them
with the Function's managed identity (AzureWebJobsStorage__*): no inbound
trigger endpoint, no function key. One message is one event. The work is
ingest_docs.DocIngestor.handle_event.

Return normally and the message is deleted. Raise and the message becomes
visible again after visibilityTimeout and is retried; after maxDequeueCount
attempts the host moves it to `doc-events-poison` (host.json). Permanent
problems with a document (bad ACL, not text, too large) or with the message
itself are acknowledged, not raised: see ingest_docs.py.
"""

from __future__ import annotations

import logging

import azure.functions as func
from ingest_docs import DocIngestor, MalformedEvent, default_ingestor, parse_queue_message

app = func.FunctionApp()
logger = logging.getLogger("ingest_docs")

# infra/modules/doc_ingest creates it (and doc-events-poison).
QUEUE_NAME = "doc-events"

_ingestor: DocIngestor | None = None


def _get_ingestor() -> DocIngestor:
    # One per worker process: reuses the managed identity's token cache.
    global _ingestor
    if _ingestor is None:
        _ingestor = default_ingestor()
    return _ingestor


@app.function_name(name="ingest_docs")
@app.queue_trigger(arg_name="msg", queue_name=QUEUE_NAME, connection="AzureWebJobsStorage")
async def ingest_docs(msg: func.QueueMessage) -> None:
    try:
        event = parse_queue_message(msg.get_body())
    except MalformedEvent as exc:
        # Retrying cannot fix the message: acknowledge it.
        logger.warning("Queue message %s ignored: %s", msg.id, exc)
        return
    outcome = await _get_ingestor().handle_event(event.event_type, event.subject)
    log = logger.warning if outcome.action == "rejected" else logger.info
    log(
        "Document %s: blob=%s id=%s removed=%s %s (event %s, attempt %s)",
        outcome.action,
        outcome.blob,
        outcome.document_id or "-",
        ",".join(outcome.removed) or "-",
        outcome.reason,
        event.id,
        msg.dequeue_count,
    )
