# --- Agent user groups (who may use each specialist) ---
# One Entra security group per specialist. The root module builds
# DELEGATION_POLICY from these IDs ({"hr": ["<hr group>"], ...}), which the
# supervisor checks before publishing a task and the specialist checks again
# with the groups from the verified user token. A user in neither group can
# still sign in, but no work is delegated for them (fail closed).
#
# These are for *people*. The agents themselves are managed identities with
# their own role assignments; they are never members of these groups.
#
# `members` is authoritative: a member added outside Terraform (portal, CLI) is
# removed on the next apply, so access changes go through code review.

variable "agent_user_groups" {
  type = map(object({
    display_name = string
    description  = string
  }))
}

# Specialist -> user object IDs (az ad user show --id <upn> --query id -o tsv).
variable "agent_user_group_members" {
  type = map(list(string))
}

resource "azuread_group" "agent_users" {
  for_each = var.agent_user_groups

  display_name            = each.value.display_name
  description             = each.value.description
  security_enabled        = true
  mail_enabled            = false
  assignable_to_role      = false
  prevent_duplicate_names = true
  owners                  = [data.azurerm_client_config.current.object_id]
  members                 = lookup(var.agent_user_group_members, each.key, [])
}

output "agent_user_group_ids" {
  description = "Specialist -> Entra group object ID of its user group."
  value       = { for k, g in azuread_group.agent_users : k => g.object_id }
}
