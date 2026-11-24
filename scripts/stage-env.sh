#!/usr/bin/env bash
# Print a stage's deploy settings as KEY=VALUE lines, read from
# infra/env/<stage>/stage.tfvars (the same file Terraform applies), so the
# deploy workflow never pushes to or rolls out in another stage.
#
#   scripts/stage-env.sh <dev|staging|prod> >> "$GITHUB_ENV"
#
#   RESOURCE_GROUP  resource_group_name
#   NAME_PREFIX     name_prefix
#   ACR_NAME        cr<name_prefix>  (infra/modules/core: "cr${var.name_prefix}")
#
# Fails on a missing file or value, and on an unfilled <placeholder>.
set -euo pipefail

stage="${1:?usage: scripts/stage-env.sh <stage>}"
tfvars="$(dirname "$0")/../infra/env/${stage}/stage.tfvars"
[ -f "$tfvars" ] || { echo "stage-env: no ${tfvars}" >&2; exit 1; }

value() {
    local v
    v=$(sed -nE "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"([^\"]*)\".*/\1/p" "$tfvars" | head -n1)
    if [ -z "$v" ]; then
        echo "stage-env: $1 not set in ${tfvars}" >&2
        exit 1
    fi
    case "$v" in
        *"<"*|*">"*)
            echo "stage-env: $1 is a placeholder (${v}) in ${tfvars}" >&2
            exit 1
            ;;
    esac
    printf '%s' "$v"
}

rg=$(value resource_group_name)
prefix=$(value name_prefix)
echo "RESOURCE_GROUP=${rg}"
echo "NAME_PREFIX=${prefix}"
echo "ACR_NAME=cr${prefix}"
