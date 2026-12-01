# --- Platform access gate (APIM) ---
# The agents app does not require assignment (modules/identity/main.tf): on
# Entra ID Free an app can only be assigned to users one by one, never to a
# group. APIM decides who may use the APIs instead, with the policy fragment
# stss-platform-access (modules/apim/policies/platform_access_fragment.xml),
# included after validate-jwt by:
#   agent.xml               /supervisor (the chatbot)
#   governance.xml          GET /governance/kill-switch
#   governance_agents.xml   GET /governance/agents
# APIM /openai needs the Agent role already (aoai.xml).
#
# Admitted: a token with an app role other than User, or a user in one of the
# groups below (transitively: members of a nested team group count). Who is in
# the groups: infra/access, env/<stage>/people/.

locals {
  # Comma-separated group object IDs. Named values hold at most 4,096
  # characters: about 110 groups. A named value cannot be empty.
  platform_user_groups = coalesce(join(",", module.identity.platform_user_group_ids), "none")
}

resource "azurerm_api_management_named_value" "platform_user_groups" {
  name                = "platform-user-groups"
  resource_group_name = data.azurerm_resource_group.rg.name
  api_management_name = module.apim.apim_name
  display_name        = "platform-user-groups"
  value               = local.platform_user_groups
  secret              = false

  lifecycle {
    precondition {
      condition     = length(local.platform_user_groups) <= 4096
      error_message = "platform-user-groups exceeds the 4,096 characters of an APIM named value: use fewer, broader groups (one per domain)."
    }
  }
}

resource "azurerm_api_management_policy_fragment" "platform_access" {
  api_management_id = module.apim.apim_id
  name              = "stss-platform-access"
  description       = "STSS platform access: an app role, or membership of an agent user or environment group (403 otherwise)."
  format            = "xml"
  value             = file("${path.module}/modules/apim/policies/platform_access_fragment.xml")

  depends_on = [azurerm_api_management_named_value.platform_user_groups]
}
