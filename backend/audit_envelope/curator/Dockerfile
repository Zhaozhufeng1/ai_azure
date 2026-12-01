# Turn-envelope curator (scheduled Container Apps job).
#   docker build -t crstsspilot.azurecr.io/audit/turn-curator:latest backend/audit_envelope/curator/
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY curator.py feedback_traces.py phoenix_feedback.py /app/

USER nobody
CMD ["python", "/app/curator.py"]
