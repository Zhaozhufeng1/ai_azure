# Build context must be the backend/ directory so the shared lib is available:
#   docker build -f agents/supervisor/Dockerfile -t ca-stsspilot-supervisor backend/
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app

# Install shared library first (better layer caching).
COPY shared /app/shared
RUN pip install --no-cache-dir /app/shared

COPY kill_switch /app/kill_switch
RUN pip install --no-cache-dir /app/kill_switch

COPY agents/supervisor/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY agents/supervisor /app/agent

EXPOSE 8080
CMD ["uvicorn", "agent.app:app", "--host", "0.0.0.0", "--port", "8080"]
