# Build context must be the backend/ directory:
#   docker build -f agents/specialist_research/Dockerfile -t ca-stsspilot-research backend/
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app

COPY shared /app/shared
RUN pip install --no-cache-dir /app/shared

COPY kill_switch /app/kill_switch
RUN pip install --no-cache-dir /app/kill_switch

COPY agents/specialist_research/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY agents/specialist_research /app/agent

EXPOSE 8080
CMD ["uvicorn", "agent.app:app", "--host", "0.0.0.0", "--port", "8080"]
