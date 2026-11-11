# --- Document access groups (HR document ACLs) ---
# The ingestion manifest tags each document with group names (hr-admins,
# people-managers); user tokens carry Entra group object IDs. These groups are
# what those names mean: `make ingest` maps names to IDs with the
# document_group_ids output, and AI Search / Blob ACLs store the IDs.
#
# Separate from azure_ad_groups (main.tf), which grant Contributor on the
# resource group: reading HR documents must not grant rights on the platform.
#
# Who is a member is managed by the access configuration (infra/access),
# applied by an operator: CI may create and change these groups but never their
# membership.

variable "document_groups" {
  type = map(object({
    display_name = string
    description  = string
  }))
}

resource "azuread_group" "documents" {
  for_each = var.document_groups

  display_name            = each.value.display_name
  description             = each.value.description
  security_enabled        = true
  mail_enabled            = false
  assignable_to_role      = false
  prevent_duplicate_names = true
  # Explicit owners; members are managed by infra/access.
  owners = var.entra_owner_ids
}

output "document_group_ids" {
  description = "Manifest group name -> Entra group object ID (JSON), for ingestion."
  value       = jsonencode({ for k, g in azuread_group.documents : k => g.object_id })
}
