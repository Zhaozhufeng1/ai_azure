#!/usr/bin/env bash
# tf-script.sh — unattended `terraform apply` for this environment.
#
# Runs `terraform apply -auto-approve` in infra/ for one stage (TF_STAGE,
# default dev), detached with nohup, and writes all output to
# infra/tf-apply.log. Values come from infra/env/<stage>/stage.tfvars; the
# state from infra/env/<stage>/backend.hcl. Platform only: people and CI
# identities are the access configuration (make access-plan / access-apply).
#
# Usage (from any directory; the script changes into infra/ itself):
#   bash scripts/tf-script.sh              # apply in the background, return at once
#   bash scripts/tf-script.sh --init       # `terraform init` first (new module or
#                                        # provider, e.g. kill_switch, audit_envelope)
#   bash scripts/tf-script.sh --foreground # wait for the apply and return its exit code
#   tail -f infra/tf-apply.log           # follow progress; the last lines show
#                                        # "Apply complete!" or the error
#
# Overrides (environment): TF_SUBSCRIPTION_ID, TF_TENANT_ID take precedence
# over the stage file when set and non-empty.
#
# There is no plan step and no confirmation: review `terraform -chdir=infra plan`
# (or `make tf-plan`) first. After the apply, roll out the images and restore
# the specialist replicas: `make acr-build rollout min-replicas deploy-frontend`
# (see infra/README.md, "After apply").
set -euo pipefail

STAGE="${TF_STAGE:-dev}"
# One Terraform data directory per stage, .terraform-<stage> (dev too, as in
# the Makefile), so a stage never runs against another stage's state.
export TF_DATA_DIR=".terraform-${STAGE}"

run_init=false
foreground=false
for arg in "$@"; do
  case "$arg" in
    --init) run_init=true ;;
    --foreground) foreground=true ;;
    -h | --help)
      sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "tf-script.sh: unknown argument '$arg' (try --help)" >&2
      exit 2
      ;;
  esac
done

# terraform is installed in ~/bin on the operator's machine.
export PATH="$HOME/bin:$PATH"
command -v terraform > /dev/null || {
  echo "tf-script.sh: terraform not found on PATH" >&2
  exit 1
}

# The script lives in scripts/; Terraform runs in infra/.
cd "$(dirname "$0")/../infra"

for file in "env/${STAGE}/stage.tfvars" "env/${STAGE}/backend.hcl"; do
  [[ -f "$file" ]] || {
    echo "tf-script.sh: infra/${file} not found (stage '${STAGE}')." >&2
    echo "  Settings: env/<stage>/stage.tfvars; state: env/<stage>/backend.hcl." >&2
    exit 1
  }
done

# A stage whose files still hold template placeholders (<...>) is not set up:
# never start an unattended apply for it.
if grep -q '<[a-z-]*>' "env/${STAGE}/stage.tfvars" "env/${STAGE}/backend.hcl"; then
  echo "tf-script.sh: stage '${STAGE}' still has <...> placeholders in env/${STAGE}/; set it up first." >&2
  exit 1
fi

if "$run_init"; then
  terraform init -input=false -backend-config="env/${STAGE}/backend.hcl"
fi

apply=(
  terraform apply
  -input=false
  -var-file="env/${STAGE}/stage.tfvars"
)
# Optional overrides: later -var flags win over the -var-file values.
[[ -n "${TF_SUBSCRIPTION_ID:-}" ]] && apply+=(-var="subscription_id=${TF_SUBSCRIPTION_ID}")
[[ -n "${TF_TENANT_ID:-}" ]] && apply+=(-var="tenant_id=${TF_TENANT_ID}")
apply+=(-auto-approve)

if "$foreground"; then
  status=0
  "${apply[@]}" > tf-apply.log 2>&1 || status=$?
  tail -n 5 tf-apply.log
  exit "$status"
fi

nohup "${apply[@]}" > tf-apply.log 2>&1 &
echo "terraform apply started (PID $!); log: $(pwd)/tf-apply.log"
echo "follow with: tail -f $(pwd)/tf-apply.log"
