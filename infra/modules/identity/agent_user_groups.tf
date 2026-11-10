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

# The agents app requires assignment (main.tf), so every agent user is also
# assigned to it to get a token for the chatbot. Assigned per user, not per
# group: group assignment needs Entra ID P1. A user removed from every group
# loses the assignment on the next apply.
#
# Default access (the all-zeros role) is rejected because the app declares
# roles ("Permission being assigned was not found on application"), so users
# get this role. It grants nothing by itself: APIM /openai still requires Agent.
resource "azuread_application_app_role" "user" {
  application_id       = azuread_application_registration.agents.id
  role_id              = uuid()
  allowed_member_types = ["User"]
  value                = "User"
  display_name         = "IGM chatbot user"
  description          = "Signs in to the IGM chatbot. Delegation is decided by the agent user groups."

  lifecycle {
    ignore_changes = [role_id]
  }
}

resource "azuread_app_role_assignment" "agent_app_user" {
  for_each = toset(flatten(values(var.agent_user_group_members)))

  app_role_id         = azuread_application_app_role.user.role_id
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.agents.object_id
}

output "agent_user_group_ids" {
  description = "Specialist -> Entra group object ID of its user group."
  value       = { for k, g in azuread_group.agent_users : k => g.object_id }
}
