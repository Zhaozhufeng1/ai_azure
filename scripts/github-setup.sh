#!/usr/bin/env bash
# Create or refresh the GitHub side of CI/CD for a stage: the environments
# (dev-plan, dev-infra, dev, and dev-access-review when
# github_environments.review is set), their variables, and the repository
# variables (github_repository_variables: TF_PLAN_ENABLED,
# ACCESS_REVIEW_ENABLED, ...). Managed by infra/access (github.tf,
# github_settings.tf), so this runs the whole access configuration's
# init/plan/apply for the stage; it only supplies the GitHub token.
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
