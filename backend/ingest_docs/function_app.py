"""Azure Function `ingest_docs`: Event Grid -> one blob -> the documents index.

Event Grid (system topic on the docs storage account, infra/modules/doc_ingest)
delivers BlobCreated and BlobDeleted events for the `hr-docs` container here,
one event per call. The work is ingest_docs.DocIngestor.handle_event.

Return normally and the event is done. Raise and the Functions host answers
Event Grid with an error, so Event Grid retries the delivery (exponential
backoff, up to 24 hours) and then dead-letters it. Permanent problems with a
document (bad ACL, not text, too large) are acknowledged, not raised: see
ingest_docs.py.
"""

from __future__ import annotations

import logging

import azure.functions as func
from ingest_docs import DocIngestor, default_ingestor

app = func.FunctionApp()
logger = logging.getLogger("ingest_docs")

_ingestor: DocIngestor | None = None


def _get_ingestor() -> DocIngestor:
    # One per worker process: reuses the managed identity's token cache.
    global _ingestor
    if _ingestor is None:
        _ingestor = default_ingestor()
    return _ingestor


@app.function_name(name="ingest_docs")
@app.event_grid_trigger(arg_name="event")
async def ingest_docs(event: func.EventGridEvent) -> None:
    outcome = await _get_ingestor().handle_event(event.event_type, event.subject)
    log = logger.warning if outcome.action == "rejected" else logger.info
    log(
        "Document %s: blob=%s id=%s removed=%s %s (event %s)",
        outcome.action,
        outcome.blob,
        outcome.document_id or "-",
        ",".join(outcome.removed) or "-",
        outcome.reason,
        event.id,
    )
