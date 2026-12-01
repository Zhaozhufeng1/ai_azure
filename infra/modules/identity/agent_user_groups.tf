# --- Agent user groups (who may use each specialist) ---
# One Entra security group per specialist. The root module builds
# DELEGATION_POLICY from these IDs ({"hr": ["<hr group>"], ...}), which the
# supervisor checks before publishing a task and the specialist checks again
# with the groups from the verified user token. A user in no agent user group
# (and no environment group) is refused by APIM (fragment stss-platform-access);
# one in the HR group only gets nothing delegated to research (fail closed).
# Members may be users or team groups (nested): the groups claim is transitive.
#
# These are for *people*. The agents themselves are managed identities with
# their own role assignments; they are never members of these groups.
#
# Who is a member is managed by the access configuration (infra/access, from
# env/<stage>/people/agent-users/<agent>.yaml), applied by an operator: CI may
# create and change these groups but never their membership.

variable "agent_user_groups" {
  type = map(object({
    display_name = string
    description  = string
  }))
}

resource "azuread_group" "agent_users" {
  for_each = var.agent_user_groups

  display_name            = each.value.display_name
  description             = each.value.description
  security_enabled        = true
  mail_enabled            = false
  assignable_to_role      = false
  prevent_duplicate_names = true
  # Explicit owners (operators and the CI apply identity), never "whoever runs
  # Terraform". Members are not set here: infra/access manages them.
  owners = var.entra_owner_ids
}

# No longer assigned: the agents app stopped requiring assignment (main.tf),
# and APIM admits users by their groups. Kept because an app role must be
# disabled before it can be deleted, and it grants nothing: the APIM gate
# ignores it (any other app role admits the caller).
resource "azuread_application_app_role" "user" {
  application_id       = azuread_application_registration.agents.id
  role_id              = uuid()
  allowed_member_types = ["User"]
  value                = "User"
  display_name         = "STSS chatbot user"
  description          = "Signs in to the STSS chatbot. Delegation is decided by the agent user groups."

  lifecycle {
    ignore_changes = [role_id]
  }
}

output "agent_user_group_ids" {
  description = "Specialist -> Entra group object ID of its user group."
  value       = { for k, g in azuread_group.agent_users : k => g.object_id }
}
