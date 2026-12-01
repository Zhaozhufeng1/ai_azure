# --- Team groups (env/<stage>/people/teams.yaml) ---
# Groups whose owners manage the members themselves, in the Azure portal or
# My Groups (https://myaccount.microsoft.com/groups): Entra ID Free lets a
# group's owners add and remove members. A team is put into a platform group
# by listing it in that group's file ({team: <key>}); its members then get the
# group's access through the groups claim, which is transitive. So adding a
# person to a team needs neither a pull request nor an apply, and the reviewed
# files stay short as the number of people grows.
#
# Terraform manages each team's name, description and owners (authoritative:
# the file's owners plus the operators, so a team is never left without an
# owner), never its members.
#
# Teams are named <group_name_prefix>team-<key> (stss-pilot-team-hr-london),
# under the same naming rules as the platform's groups
# (modules/identity/group_rules.tf), and the access review reports them like
# any other platform group (scripts/access_review.py).

locals {
  teams_doc = yamldecode(file("${local.people_dir}/teams.yaml"))

  # Until the platform state has the output (applied before this change).
  group_name_prefix = try(local.t.group_name_prefix, "stss-pilot-")

  team_problems = flatten([for key, t in local.teams_doc : compact([
    !can(regex("^[a-z0-9]+(-[a-z0-9]+)*$", key)) ? "team key \"${key}\" must be lower-case words joined by hyphens" : "",
    length("${local.group_name_prefix}team-${key}") > 120 ? "team ${key}: the group name is too long" : "",
    trimspace(try(t.description, "")) == "" ? "team ${key} has no description" : "",
    length(try(t.owners, [])) == 0 ? "team ${key} has no owner (the people who will manage its members)" : "",
  ])])
}

resource "azuread_group" "team" {
  for_each = local.teams_doc

  display_name            = "${local.group_name_prefix}team-${each.key}"
  description             = each.value.description
  security_enabled        = true
  mail_enabled            = false
  assignable_to_role      = false
  prevent_duplicate_names = true
  owners                  = distinct(concat([for o in each.value.owners : o.id], local.operator_ids))

  lifecycle {
    # The team's owners manage its members.
    ignore_changes = [members]
  }
}
