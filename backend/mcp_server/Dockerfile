# Build context must be the backend/ directory:
#   docker build -f mcp_server/Dockerfile -t ca-stsspilot-mcp backend/
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app

COPY shared /app/shared
RUN pip install --no-cache-dir /app/shared

COPY kill_switch /app/kill_switch
RUN pip install --no-cache-dir /app/kill_switch

COPY mcp_server/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY mcp_server /app/mcp_server

EXPOSE 8080
CMD ["uvicorn", "mcp_server.app:app", "--host", "0.0.0.0", "--port", "8080"]
