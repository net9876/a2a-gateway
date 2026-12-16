# Entra objects (same model as MCP Gateway, ADR 0006 there): the gateway resource app with
# app roles, and one app registration per lab caller. Client secrets are NOT created here
# (they would land in state): scripts/lab-caller-secret.ps1 makes short-lived ones.

locals {
  app_roles = {
    "A2a.Agents" = "Call agents through the gateway (registered callers only)"
    "A2a.Admin"  = "Administer the gateway (/admin/v1)"
  }
  callers = {
    "a2agw-orchestrator-lab" = { roles = ["A2a.Agents"], purpose = "Lab caller: tests/test_deployed.py and examples." }
    "a2agw-admin-lab"        = { roles = ["A2a.Admin"], purpose = "Lab operator client for the admin API." }
  }
  assignments = merge([
    for app, cfg in local.callers : { for role in cfg.roles : "${app}/${role}" => { app = app, role = role } }
  ]...)
}

resource "random_uuid" "role" {
  for_each = local.app_roles
}

resource "azuread_application" "gateway" {
  display_name     = "a2agw-lab"
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azuread_client_config.current.object_id]
  notes            = "A2A Gateway resource application (component=a2a-gateway). Managed by Terraform."

  api {
    requested_access_token_version = 2
  }

  dynamic "app_role" {
    for_each = local.app_roles
    content {
      allowed_member_types = ["Application"]
      description          = app_role.value
      display_name         = app_role.key
      id                   = random_uuid.role[app_role.key].result
      value                = app_role.key
      enabled              = true
    }
  }

  lifecycle {
    ignore_changes = [identifier_uris] # azuread_application_identifier_uri.gateway
  }
}

resource "azuread_application_identifier_uri" "gateway" {
  application_id = azuread_application.gateway.id
  identifier_uri = "api://${azuread_application.gateway.client_id}"
}

# Only apps with an app role can get a token for the gateway at all.
resource "azuread_service_principal" "gateway" {
  client_id                    = azuread_application.gateway.client_id
  app_role_assignment_required = true
  owners                       = [data.azuread_client_config.current.object_id]
}

resource "azuread_application" "caller" {
  for_each         = local.callers
  display_name     = each.key
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azuread_client_config.current.object_id]
  notes            = "A2A Gateway lab caller. ${each.value.purpose}"
}

resource "azuread_service_principal" "caller" {
  for_each  = local.callers
  client_id = azuread_application.caller[each.key].client_id
  owners    = [data.azuread_client_config.current.object_id]
}

resource "azuread_app_role_assignment" "caller" {
  for_each            = local.assignments
  app_role_id         = random_uuid.role[each.value.role].result
  principal_object_id = azuread_service_principal.caller[each.value.app].object_id
  resource_object_id  = azuread_service_principal.gateway.object_id
}
