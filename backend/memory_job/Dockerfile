# Long-term memory job (scheduled Container Apps job, caj-<prefix>-memory-builder).
# Build context must be the backend/ directory so the shared lib is available:
#   docker build -f memory_job/Dockerfile -t crstsspilot.azurecr.io/stss/memory-builder:latest backend/
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

# Shared library (memory_builder, memory_store, conversation_store, AoaiClient)
# and the kill switch it enforces on every model call.
COPY shared /app/shared
RUN pip install --no-cache-dir /app/shared

COPY kill_switch /app/kill_switch
RUN pip install --no-cache-dir /app/kill_switch

COPY memory_job/memory_job.py memory_job/memory_index_schema.json /app/job/

USER nobody
# The scheduled run; operators use `create-index NAME ...` (not the job).
CMD ["python", "/app/job/memory_job.py", "build"]
