# --- People: who may do what (env/<stage>/members.tfvars) ---
# Authoritative: a membership or assignment not listed is removed on apply,
# so access changes go through review of members.tfvars and this plan.

locals {
  # "<group key>:<user id>" -> { group, member } for each kind of group.
  agent_user_memberships = merge({}, [
    for group, ids in var.agent_user_group_members : {
      for id in ids : "${group}:${id}" => { group = group, member = id }
    }
  ]...)
  document_memberships = merge({}, [
    for group, ids in var.document_group_members : {
      for id in ids : "${group}:${id}" => { group = group, member = id }
    }
  ]...)
  env_memberships = merge({}, [
    for group, ids in var.env_group_members : {
      for id in ids : "${group}:${id}" => { group = group, member = id }
    }
  ]...)
}

# Who may use each specialist (DELEGATION_POLICY is built from these groups).
resource "azuread_group_member" "agent_users" {
  for_each = local.agent_user_memberships

  group_object_id  = local.t.group_ids.agent_users[each.value.group]
  member_object_id = each.value.member
}

# Who may read restricted HR documents.
resource "azuread_group_member" "documents" {
  for_each = local.document_memberships

  group_object_id  = local.t.group_ids.documents[each.value.group]
  member_object_id = each.value.member
}

# Contributor on the resource group (developers, operators, admins).
resource "azuread_group_member" "env" {
  for_each = local.env_memberships

  group_object_id  = local.t.group_ids.env[each.value.group]
  member_object_id = each.value.member
}

# Chatbot sign-in: the agents app requires assignment, so every agent user gets
# the User role (no permissions by itself). Per user, not per group: group
# assignment needs Entra ID P1. A user removed from every group loses it.
resource "azuread_app_role_assignment" "chatbot_user" {
  for_each = toset(flatten(values(var.agent_user_group_members)))

  app_role_id         = local.t.app_role_ids.user
  principal_object_id = each.value
  resource_object_id  = local.t.agents_sp_object_id
}

# People who run `make ingest_local` (embeddings through APIM /openai with their own
# token): the Agent role.
resource "azuread_app_role_assignment" "ingestion_user" {
  for_each = toset(var.ingestion_user_ids)

  app_role_id         = local.t.app_role_ids.agent
  principal_object_id = each.value
  resource_object_id  = local.t.agents_sp_object_id
}

# Operators' data-plane roles: create the task-token keys when applying
# locally, run `make ingest_local` (docs blob, search) and `make deploy-frontend`.
locals {
  operator_roles = {
    kv_crypto      = { scope = local.t.key_vault_id, role = "Key Vault Crypto Officer" }
    docs_blob      = { scope = local.t.storage_docs_id, role = "Storage Blob Data Contributor" }
    search_service = { scope = local.t.search_service_id, role = "Search Service Contributor" }
    search_data    = { scope = local.t.search_service_id, role = "Search Index Data Contributor" }
    frontend_blob  = { scope = local.t.frontend_storage_id, role = "Storage Blob Data Contributor" }
  }
  # With the eval platform: write the agents' Phoenix key (make phoenix-ingest-key)
  # and publish the eval report to Application Insights (`make eval-*`: local
  # auth is disabled there, so the exporter signs in with the operator's az login).
  phoenix_operator_roles = try(local.t.phoenix, null) == null ? {} : merge(
    { kv_secrets = { scope = local.t.key_vault_id, role = "Key Vault Secrets Officer" } },
    # Until the main stack is applied with this output.
    try(local.t.app_insights_id, null) == null ? {} : {
      appi_publish = { scope = local.t.app_insights_id, role = "Monitoring Metrics Publisher" }
    },
  )
  all_operator_roles = merge(local.operator_roles, local.phoenix_operator_roles)
}

resource "azurerm_role_assignment" "operator" {
  for_each = {
    for pair in setproduct(keys(local.all_operator_roles), var.operator_ids) :
    "${pair[0]}:${pair[1]}" => { role = pair[0], principal = pair[1] }
  }

  scope                = local.all_operator_roles[each.value.role].scope
  role_definition_name = local.all_operator_roles[each.value.role].role
  principal_id         = each.value.principal
}

# Eval platform (Phoenix): who signs in, and as what. Phoenix maps the app
# role to its own role on every sign-in; unassigned users cannot sign in.
# In Phoenix 21 members and admins can delete traces and projects: keep both
# lists short (the traces are meant to be kept forever).
resource "azuread_app_role_assignment" "phoenix" {
  for_each = try(local.t.phoenix, null) == null ? {} : {
    for pair in flatten([
      for role, ids in var.phoenix_members : [for id in ids : { role = role, id = id }]
    ]) : "${pair.role}:${pair.id}" => pair
  }

  app_role_id         = local.t.phoenix.app_role_ids[each.value.role]
  principal_object_id = each.value.id
  resource_object_id  = local.t.phoenix.sp_object_id
}

# Admin consent for the Phoenix app's OIDC sign-in scopes (openid, profile,
# email on Microsoft Graph, requested by modules/phoenix), for every user. The
# tenant does not let users consent themselves, so without it every user but
# one who consented earlier gets "Need admin approval". Who may sign in is
# still decided by the role assignments above (assignment required).
resource "azuread_service_principal_delegated_permission_grant" "phoenix_signin" {
  count = try(local.t.phoenix, null) == null ? 0 : 1

  service_principal_object_id          = local.t.phoenix.sp_object_id
  resource_service_principal_object_id = data.azuread_service_principal.msgraph.object_id
  claim_values                         = ["openid", "profile", "email"]
}
