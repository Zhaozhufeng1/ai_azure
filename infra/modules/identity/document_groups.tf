# --- Document access groups (HR document ACLs) ---
# The ingestion manifest tags each document with group names (hr-admins,
# people-managers); user tokens carry Entra group object IDs. These groups are
# what those names mean: `make ingest` maps names to IDs with the
# document_group_ids output, and AI Search / Blob ACLs store the IDs.
#
# Separate from azure_ad_groups (main.tf), which grant Contributor on the
# resource group: reading HR documents must not grant rights on the platform.
#
# `members` is authoritative: a member added outside Terraform (portal, CLI) is
# removed on the next apply, so access changes go through code review.

variable "document_groups" {
  type = map(object({
    display_name = string
    description  = string
  }))
}

# Group key -> user object IDs (az ad user show --id <upn> --query id -o tsv).
variable "document_group_members" {
  type = map(list(string))
}

resource "azuread_group" "documents" {
  for_each = var.document_groups

  display_name            = each.value.display_name
  description             = each.value.description
  security_enabled        = true
  mail_enabled            = false
  assignable_to_role      = false
  prevent_duplicate_names = true
  owners                  = [data.azurerm_client_config.current.object_id]
  members                 = lookup(var.document_group_members, each.key, [])
}

output "document_group_ids" {
  description = "Manifest group name -> Entra group object ID (JSON), for ingestion."
  value       = jsonencode({ for k, g in azuread_group.documents : k => g.object_id })
}
