# --- Group naming and ownership rules ---
# Entra ID Free has no group naming policy and no group expiration policy, so
# the rules are checked here, at plan time: a plan that breaks one fails.
#   - every group is named <group_name_prefix><name>, lower case and hyphens
#     (stss-pilot-hr-agent-users), so the platform's groups can be found by
#     name (the access review, scripts/access_review.py)
#   - every group has a description
#   - no two groups share a name
#   - every group has an owner (entra_owner_ids)
# Team groups (infra/access, env/<stage>/people/teams.yaml) follow the same
# rules there, with the prefix from the access_targets output.

variable "group_name_prefix" { type = string }

locals {
  group_name_pattern = "^${var.group_name_prefix}[a-z0-9]+(-[a-z0-9]+)*$"

  # "<variable>.<key>" -> name and description of every group this module creates.
  all_groups = merge(
    { for k, g in var.agent_user_groups : "agent_user_groups.${k}" => { display_name = g.display_name, description = g.description } },
    { for k, g in var.document_groups : "document_groups.${k}" => { display_name = g.display_name, description = g.description } },
    { for k, g in var.azure_ad_groups : "azure_ad_groups.${k}" => { display_name = g.display_name, description = coalesce(g.description, "Access control group for ${k}") } },
  )

  badly_named_groups  = [for k, g in local.all_groups : "${k} (${g.display_name})" if !can(regex(local.group_name_pattern, g.display_name))]
  undescribed_groups  = [for k, g in local.all_groups : k if trimspace(g.description) == ""]
  group_display_names = [for g in values(local.all_groups) : g.display_name]
}

resource "terraform_data" "group_rules" {
  input = sort(local.group_display_names)

  lifecycle {
    precondition {
      condition     = length(local.badly_named_groups) == 0
      error_message = "Entra group names must match ${local.group_name_pattern}: ${join(", ", local.badly_named_groups)}."
    }
    precondition {
      condition     = length(local.undescribed_groups) == 0
      error_message = "Entra groups need a description: ${join(", ", local.undescribed_groups)}."
    }
    precondition {
      condition     = length(local.group_display_names) == length(distinct(local.group_display_names))
      error_message = "Two Entra groups have the same display name."
    }
    precondition {
      condition     = length(var.entra_owner_ids) > 0
      error_message = "entra_owner_ids must list at least one owner: every group needs an owner."
    }
  }
}

output "group_name_prefix" { value = var.group_name_prefix }

# The groups whose members may use the platform's APIs with a user token
# (named value platform-user-groups, the APIM gate in apim_platform_access.tf
# of the root module): the agent user groups and the environment groups.
output "platform_user_group_ids" {
  value = sort(concat(
    [for g in azuread_group.agent_users : g.object_id],
    [for g in azuread_group.env : g.object_id],
  ))
}
