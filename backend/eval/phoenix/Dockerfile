# Arize Phoenix for the eval platform (ca-<prefix>-phoenix, infra/modules/phoenix).
# Built from its own folder:
#   docker build -t crstsspilot.azurecr.io/eval/phoenix:latest backend/eval/phoenix/
# The same image runs the Entra assertion sidecar (entra_assertion.py) and the
# edge app in front of Phoenix (edge/, nginx).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PHOENIX_WORKING_DIR=/tmp/phoenix \
    PHOENIX_PORT=6006
WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# nginx for the edge app (ca-<prefix>-phoenix-edge, edge/start.sh): Front
# Door's origin, which forwards to Phoenix's internal ingress.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nginx \
    && rm -rf /var/lib/apt/lists/*

COPY entra_assertion.py /app/
COPY edge/ /app/edge/
# COPY keeps the build context's modes: from a checkout with owner-only files
# (a local `make phoenix-image`), nobody could not read them ("Permission
# denied" on start.sh and entra_assertion.py).
RUN chmod -R a+rX /app/entra_assertion.py /app/edge

USER nobody
EXPOSE 6006
CMD ["phoenix", "serve"]
