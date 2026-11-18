# Arize Phoenix for the eval platform (ca-<prefix>-phoenix, infra/modules/phoenix).
# Built from its own folder:
#   docker build -t crigmpilot.azurecr.io/eval/phoenix:latest backend/eval/phoenix/
# The same image runs the Entra assertion sidecar (entra_assertion.py).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PHOENIX_WORKING_DIR=/tmp/phoenix \
    PHOENIX_PORT=6006
WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY entra_assertion.py /app/

USER nobody
EXPOSE 6006
CMD ["phoenix", "serve"]
