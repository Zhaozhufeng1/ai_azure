# --- People: who may do what (env/<stage>/people/, committed) ---
# One YAML file per group or list. A change is a pull request: GitHub asks the
# file's owner in .github/CODEOWNERS to approve it, and an operator applies it
# after the merge (make access-plan refuses people files that differ from
# origin/main). Git keeps the history Entra ID Free does not (its audit log
# keeps 7 days). Every list is authoritative: a member missing from its file
# is removed on apply.
#
#   operators.yaml            operators: owners of the Entra objects, data-plane roles
#   agent-users/<agent>.yaml  who may use each specialist, and so the chatbot
#                             (the APIM gate admits members of these groups)
#   documents/<group>.yaml    who may read restricted HR documents
#   env/<group>.yaml          Contributor on the resource group (and the APIM gate)
#   app-roles.yaml            the Agent role (ingestion) and the Phoenix roles
#   teams.yaml                team groups whose owners manage the members (teams.tf)
#   directory-roles.yaml      built-in Entra admin roles (directory_roles.tf)
#
# A group member is a user ({id, name}) or a team ({team: <key of teams.yaml>}).
# A team's members get the group's access through the groups claim, which is
# transitive, so a team owner adds a person without a pull request or an apply.
# App roles and directory roles go to users only: assigning either to a group
# needs Entra ID P1.
#
# Checked at plan time (terraform_data.people_rules below) and on every pull
# request (backend/tests/test_people_access.py).

locals {
  people_dir = "${path.module}/../env/${var.stage}/people"

  operators_doc = yamldecode(file("${local.people_dir}/operators.yaml"))
  app_roles_doc = yamldecode(file("${local.people_dir}/app-roles.yaml"))

  operator_ids = [for p in local.operators_doc.operators : p.id]

  # Folder of people/ -> key of access_targets.group_ids.
  group_folders = { "agent-users" = "agent_users", documents = "documents", env = "env" }

  # "<folder>/<group>" -> the members listed in its file.
  group_files = {
    for f in fileset(local.people_dir, "{agent-users,documents,env}/*.yaml") :
    trimsuffix(f, ".yaml") => yamldecode(file("${local.people_dir}/${f}")).members
  }

  # Group kind -> "<group>:<user id>" or "<group>:team:<team>" -> the member.
  # (The keys of users are those of the earlier members.tfvars: no churn.)
  memberships = {
    for folder, kind in local.group_folders : kind => merge({}, [
      for path, members in local.group_files : {
        for m in members :
        "${basename(path)}:${try(m.team, "") != "" ? "team:${m.team}" : try(m.id, "")}" => {
          group = basename(path)
          user  = try(m.id, "")
          team  = try(m.team, "")
        }
      } if dirname(path) == folder
    ]...)
  }

  ingestion_user_ids = [for p in try(local.app_roles_doc.ingestion, []) : p.id]
  phoenix_members = {
    for role, people in try(local.app_roles_doc.phoenix, {}) : role => [for p in people : p.id]
  }
}

# --- Checks (Entra ID Free has no naming policy or access reviews: Terraform
# refuses a bad file before anything changes) ---

locals {
  guid_pattern = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"

  # Every entry of every list, normalized, with where it is and whether a team
  # may stand there.
  people_entries = concat(
    [for p in local.operators_doc.operators : {
      where = "operators.yaml", users_only = true
      id    = try(p.id, ""), name = try(p.name, ""), team = try(p.team, "")
    }],
    flatten([for path, members in local.group_files : [for m in members : {
      where = "${path}.yaml", users_only = false
      id    = try(m.id, ""), name = try(m.name, ""), team = try(m.team, "")
    }]]),
    [for p in try(local.app_roles_doc.ingestion, []) : {
      where = "app-roles.yaml (ingestion)", users_only = true
      id    = try(p.id, ""), name = try(p.name, ""), team = try(p.team, "")
    }],
    flatten([for role, people in try(local.app_roles_doc.phoenix, {}) : [for p in people : {
      where = "app-roles.yaml (phoenix.${role})", users_only = true
      id    = try(p.id, ""), name = try(p.name, ""), team = try(p.team, "")
    }]]),
    flatten([for key, t in local.teams_doc : [for p in try(t.owners, []) : {
      where = "teams.yaml (${key} owners)", users_only = true
      id    = try(p.id, ""), name = try(p.name, ""), team = try(p.team, "")
    }]]),
    flatten([for role, people in local.directory_roles_doc : [for p in people : {
      where = "directory-roles.yaml (${role})", users_only = true
      id    = try(p.id, ""), name = try(p.name, ""), team = try(p.team, "")
    }]]),
  )

  people_problems = flatten([for e in local.people_entries : compact([
    e.team != "" && e.users_only ? "${e.where}: team ${e.team}: only users may be listed here (on Entra ID Free, app and directory roles go to users only)" : "",
    e.team != "" && e.id != "" ? "${e.where}: an entry has both id and team" : "",
    e.team != "" && !contains(keys(local.teams_doc), e.team) ? "${e.where}: team ${e.team} is not in teams.yaml" : "",
    e.team == "" && !can(regex(local.guid_pattern, e.id)) ? "${e.where}: \"${e.id}\" is not an object ID (az ad user show --id <upn> --query id -o tsv)" : "",
    e.team == "" && trimspace(e.name) == "" ? "${e.where}: ${e.id} has no name (the display name, for reviewers)" : "",
  ])])

  # Lists that name someone twice (the second entry would silently win).
  people_lists = merge(
    { "operators.yaml" = local.operator_ids },
    { for path, members in local.group_files : "${path}.yaml" => [for m in members : try(m.team, "") != "" ? "team:${m.team}" : try(m.id, "")] },
    { "app-roles.yaml (ingestion)" = local.ingestion_user_ids },
    { for role, ids in local.phoenix_members : "app-roles.yaml (phoenix.${role})" => ids },
    { for role, people in local.directory_roles_doc : "directory-roles.yaml (${role})" => [for p in people : try(p.id, "")] },
  )
  duplicate_lists = [for where, ids in local.people_lists : where if length(ids) != length(distinct(ids))]

  # Group files whose group the platform configuration does not create.
  unknown_group_files = [
    for path in keys(local.group_files) : "${path}.yaml"
    if !contains(keys(local.t.group_ids[local.group_folders[dirname(path)]]), basename(path))
  ]
}

resource "terraform_data" "people_rules" {
  input = var.stage

  lifecycle {
    precondition {
      condition     = length(local.operator_ids) > 0
      error_message = "people/operators.yaml must list at least one operator."
    }
    precondition {
      condition     = length(local.people_problems) == 0
      error_message = "people/: ${join("; ", local.people_problems)}."
    }
    precondition {
      condition     = length(local.duplicate_lists) == 0
      error_message = "people/: someone is listed twice in ${join(", ", local.duplicate_lists)}."
    }
    precondition {
      condition     = length(local.unknown_group_files) == 0
      error_message = "people/: no such group for ${join(", ", local.unknown_group_files)} (the groups are created by the platform configuration: agents.yaml, document_groups, azure_ad_groups)."
    }
    precondition {
      condition     = alltrue([for role in keys(local.phoenix_members) : contains(["admin", "member", "viewer"], role)])
      error_message = "people/app-roles.yaml: phoenix roles are admin, member and viewer."
    }
    precondition {
      condition     = length(local.team_problems) == 0
      error_message = "people/teams.yaml: ${join("; ", local.team_problems)}."
    }
    precondition {
      condition     = length(local.unknown_directory_roles) == 0
      error_message = "people/directory-roles.yaml: ${join(", ", local.unknown_directory_roles)} not allowed. Allowed (least privilege): ${join(", ", local.allowed_directory_roles)}. Global Administrator and the privileged roles are assigned by hand, to break-glass accounts only."
    }
  }
}

# --- Group memberships ---

# Who may use each specialist (DELEGATION_POLICY is built from these groups)
# and, through the APIM gate, the chatbot.
resource "azuread_group_member" "agent_users" {
  for_each = local.memberships.agent_users

  group_object_id  = local.t.group_ids.agent_users[each.value.group]
  member_object_id = each.value.team != "" ? azuread_group.team[each.value.team].object_id : each.value.user
}

# Who may read restricted HR documents.
resource "azuread_group_member" "documents" {
  for_each = local.memberships.documents

  group_object_id  = local.t.group_ids.documents[each.value.group]
  member_object_id = each.value.team != "" ? azuread_group.team[each.value.team].object_id : each.value.user
}

# Contributor on the resource group (developers, operators, admins).
resource "azuread_group_member" "env" {
  for_each = local.memberships.env

  group_object_id  = local.t.group_ids.env[each.value.group]
  member_object_id = each.value.team != "" ? azuread_group.team[each.value.team].object_id : each.value.user
}

# (No chatbot sign-in assignment: the agents app no longer requires one. APIM
# admits members of the agent user and environment groups instead, see the
# root apim_platform_access.tf.)

# People who run `make ingest_local` (embeddings through APIM /openai with their own
# token): the Agent role.
resource "azuread_app_role_assignment" "ingestion_user" {
  for_each = toset(local.ingestion_user_ids)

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
    for pair in setproduct(keys(local.all_operator_roles), local.operator_ids) :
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
      for role, ids in local.phoenix_members : [for id in ids : { role = role, id = id }]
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
