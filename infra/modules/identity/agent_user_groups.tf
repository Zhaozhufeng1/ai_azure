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
# Who is a member, and the matching chatbot sign-in assignment (User role), is
# managed by the access configuration (infra/access), applied by an operator:
# CI may create and change these groups but never their membership.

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

# The agents app requires assignment (main.tf), so every agent user is also
# assigned to it to get a token for the chatbot. The assignments themselves are
# made by infra/access (one per member of any agent user group).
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

output "agent_user_group_ids" {
  description = "Specialist -> Entra group object ID of its user group."
  value       = { for k, g in azuread_group.agent_users : k => g.object_id }
}
