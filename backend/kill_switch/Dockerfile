# Kill-switch job (caj-<prefix>-kill-switch, infra/modules/kill_switch_automation):
# runs `python -m stss_kill_switch engage ...` for automatic containment, started
# by the Sentinel playbook. Only the kill switch package: no shared library, no
# agent code. The CLI path does not import stss_shared.
# Build context is backend/ (as the other images):
#   docker build -f kill_switch/Dockerfile -t crstsspilot.azurecr.io/jobs/kill-switch:latest backend/
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY kill_switch/pyproject.toml kill_switch/README.md /app/kill_switch/
COPY kill_switch/stss_kill_switch /app/kill_switch/stss_kill_switch
RUN pip install --no-cache-dir /app/kill_switch

USER nobody
# The job's command and arguments come from Terraform and the playbook;
# this default only reads the state.
ENTRYPOINT ["python", "-m", "stss_kill_switch"]
CMD ["status"]
