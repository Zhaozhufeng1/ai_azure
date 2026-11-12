#!/usr/bin/env bash
# Create or refresh the GitHub side of CI/CD for a stage: the environments
# (dev-plan, dev-infra, dev), their variables, and TF_PLAN_ENABLED. Managed by
# infra/access/github_settings.tf; this only supplies the GitHub token.
# Usage: scripts/github-setup.sh [stage]   (default dev)
set -euo pipefail
cd "$(dirname "$0")/.."
STAGE="${1:-dev}"

gh auth status >/dev/null 2>&1 || gh auth login
export GITHUB_TOKEN
GITHUB_TOKEN="$(gh auth token)"

make access-init STAGE="$STAGE"
make access-plan STAGE="$STAGE"
read -r -p "Apply this plan? [y/N] " answer
[[ "$answer" == "y" ]] || { echo "Not applied."; exit 0; }
make access-apply STAGE="$STAGE"
