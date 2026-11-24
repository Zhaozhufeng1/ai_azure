# --- Entra admin roles (env/<stage>/people/directory-roles.yaml) ---
# Who holds which built-in Entra role, least privilege first: Entra ID Free has
# every built-in role, but no custom roles and no just-in-time elevation (PIM
# needs P2), so holders are standing and should be few. For example:
#   Groups Administrator          onboarding: manages any group's members
#   Guest Inviter                 invites people from the corporate tenant
#   Cloud Application Administrator  manages app registrations (no Graph consent)
# A group's owners (teams.yaml) can already manage that group: prefer that to
# a tenant-wide role.
#
# Only the roles below may be listed. Global Administrator, Privileged Role
# Administrator and the other privileged roles stay out of Terraform: assigned
# by hand, to two break-glass accounts.
#
# Authoritative for what the file lists: removing someone from it removes the
# assignment. Holders assigned by hand (the portal) are not touched.
# Applying a change needs Privileged Role Administrator (or Global
# Administrator) on the operator's own account; an empty file needs nothing.

locals {
  directory_roles_doc = yamldecode(file("${local.people_dir}/directory-roles.yaml"))

  allowed_directory_roles = [
    "Application Administrator",
    "Cloud Application Administrator",
    "Directory Readers",
    "Global Reader",
    "Groups Administrator",
    "Guest Inviter",
    "Helpdesk Administrator",
    "Reports Reader",
    "Security Reader",
    "User Administrator",
  ]
  unknown_directory_roles = [for role in keys(local.directory_roles_doc) : role if !contains(local.allowed_directory_roles, role)]

  # "<role>:<user id>" -> the assignment.
  directory_role_assignments = merge({}, [
    for role, people in local.directory_roles_doc : {
      for p in people : "${role}:${p.id}" => { role = role, principal = p.id }
    }
  ]...)
}

# Activates the role in the tenant if it never was (deleting this resource
# does not deactivate it).
resource "azuread_directory_role" "managed" {
  for_each = { for role, people in local.directory_roles_doc : role => role if length(people) > 0 }

  display_name = each.key
}

resource "azuread_directory_role_assignment" "people" {
  for_each = local.directory_role_assignments

  role_id             = azuread_directory_role.managed[each.value.role].template_id
  principal_object_id = each.value.principal
}
