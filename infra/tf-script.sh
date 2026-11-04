#!/usr/bin/env bash
# tf-script.sh — unattended `terraform apply` for this environment.
#
# Runs `terraform apply -auto-approve` in infra/ with the environment's IDs
# (subscription, tenant, GitHub org/repo for the OIDC deploy identity), detached
# with nohup, and writes all output to infra/tf-apply.log. Variables not passed
# here come from infra/terraform.tfvars (auto-loaded: agent/document group
# members, ingestion_user_ids) and the defaults in variables.tf.
#
# Usage (from any directory; the script changes into infra/ itself):
#   bash infra/tf-script.sh              # apply in the background, return at once
#   bash infra/tf-script.sh --init       # `terraform init` first (new module or
#                                        # provider, e.g. kill_switch, audit_envelope)
#   bash infra/tf-script.sh --foreground # wait for the apply and return its exit code
#   tail -f infra/tf-apply.log           # follow progress; the last lines show
#                                        # "Apply complete!" or the error
#
# Overrides (environment): TF_SUBSCRIPTION_ID, TF_TENANT_ID, TF_GITHUB_ORG,
# TF_GITHUB_REPO (an empty value falls back to the default). The GitHub values
# must reach every apply: without them Terraform destroys the GitHub deploy
# identity (modules/identity/github.tf) and deploy.yml can no longer sign in.
#
# There is no plan step and no confirmation: review `terraform -chdir=infra plan`
# (or `make tf-plan`) first. After the apply, roll out the images and restore
# the specialist replicas: `make acr-build rollout min-replicas deploy-frontend`
# (see infra/README.md, "After apply").
set -euo pipefail

SUBSCRIPTION_ID="${TF_SUBSCRIPTION_ID:-1129899c-6b1d-4702-8e91-d5aa8b9b91bc}"
TENANT_ID="${TF_TENANT_ID:-fedaeb04-6197-41d7-90fd-5a1d62382e51}"
GITHUB_ORG="${TF_GITHUB_ORG:-zach-zhao1}"
GITHUB_REPO="${TF_GITHUB_REPO:-IGM_pilot1}"

run_init=false
foreground=false
for arg in "$@"; do
  case "$arg" in
    --init) run_init=true ;;
    --foreground) foreground=true ;;
    -h | --help)
      sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'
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

cd "$(dirname "$0")"

if "$run_init"; then
  terraform init -input=false
fi

apply=(
  terraform apply
  -input=false
  -var="subscription_id=${SUBSCRIPTION_ID}"
  -var="tenant_id=${TENANT_ID}"
  -var="github_organization=${GITHUB_ORG}"
  -var="github_repository=${GITHUB_REPO}"
  -auto-approve
)

if "$foreground"; then
  status=0
  "${apply[@]}" > tf-apply.log 2>&1 || status=$?
  tail -n 5 tf-apply.log
  exit "$status"
fi

nohup "${apply[@]}" > tf-apply.log 2>&1 &
echo "terraform apply started (PID $!); log: $(pwd)/tf-apply.log"
echo "follow with: tail -f $(pwd)/tf-apply.log"
