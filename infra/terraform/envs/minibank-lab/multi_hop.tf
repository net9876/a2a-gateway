# One task across three agents (ADR 0016): chat -> payment-lead -> fraud-check -> compliance-check,
# every hop through this gateway. Off by default. Order of the rollout: docs/multi-hop.md.
#
# Each agent has an Entra application and a managed identity of its own, and no secret. All three
# run the payment-hold image with another command. They scale to zero.

variable "multi_hop_enabled" {
  description = "The three agents of the multi-hop payment review. Needs user_identity_enabled and mcp_gateway_identity."
  type        = bool
  default     = false
  validation {
    condition     = !var.multi_hop_enabled || (var.user_identity_enabled && var.mcp_gateway_identity != null)
    error_message = "multi_hop_enabled needs user_identity_enabled and mcp_gateway_identity."
  }
}

variable "mcp_gateway_identity" {
  description = "Name of MCP Gateway's managed identity (its output gateway_identity_name). It gets the role A2a.Grants: ask whether a task grant is still valid, nothing else."
  type        = string
  default     = null
}

locals {
  # alias => calls another agent through this gateway
  hops = var.multi_hop_enabled ? { "payment-lead" = true, "fraud-check" = true, "compliance-check" = false } : {}
  gateway_hop_env = merge(
    { for alias, _ in local.hops : "A2AGW_${upper(replace(alias, "-", "_"))}_CLIENT_ID" => azuread_application.hop[alias].client_id },
    var.multi_hop_enabled ? { A2AGW_CALLER_LAB_MCP_GATEWAY_CLIENT_ID = data.azurerm_user_assigned_identity.mcp_gateway[0].client_id } : {},
  )
  hop_audiences = { for alias, _ in local.hops : "api://a2agw-${alias}" => "api://${azuread_application.hop[alias].client_id}" }
}

resource "random_uuid" "hop_scope" {
  for_each = local.hops
}

resource "azuread_application" "hop" {
  for_each         = local.hops
  display_name     = "a2agw-${each.key}"
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azuread_client_config.current.object_id]
  notes            = "Agent of the multi-hop payment review (A2A Gateway ADR 0016). Managed by Terraform."

  api {
    requested_access_token_version = 2
    oauth2_permission_scope {
      id                         = random_uuid.hop_scope[each.key].result
      value                      = "Agent.Access"
      type                       = "Admin"
      enabled                    = true
      admin_consent_display_name = "Call the ${each.key} agent for the user"
      admin_consent_description  = "Lets the A2A Gateway call the ${each.key} agent for the signed-in user."
    }
  }

  lifecycle {
    ignore_changes = [identifier_uris] # azuread_application_identifier_uri.hop
  }
}

resource "azuread_application_identifier_uri" "hop" {
  for_each       = local.hops
  application_id = azuread_application.hop[each.key].id
  identifier_uri = "api://${azuread_application.hop[each.key].client_id}"
}

resource "azuread_service_principal" "hop" {
  for_each  = local.hops
  client_id = azuread_application.hop[each.key].client_id
  owners    = [data.azuread_client_config.current.object_id]
}

# gateway -> agent
resource "azuread_application_pre_authorized" "gateway_hop" {
  for_each             = local.hops
  application_id       = azuread_application.hop[each.key].id
  authorized_client_id = azuread_application.gateway.client_id
  permission_ids       = [random_uuid.hop_scope[each.key].result]
}

# agent -> gateway, for the two that pass the task on. The token alone opens nothing: the
# gateway also wants the task grant it issued to this agent.
resource "azuread_application_pre_authorized" "hop_gateway" {
  for_each             = { for alias, calls in local.hops : alias => alias if calls }
  application_id       = azuread_application.gateway.id
  authorized_client_id = azuread_application.hop[each.key].client_id
  permission_ids       = [random_uuid.gateway_user_scope.result]
}

# agent -> MCP Gateway: consent is given in MCP Gateway's own Terraform

resource "azurerm_user_assigned_identity" "hop" {
  for_each            = local.hops
  name                = "id-a2agw-${each.key}-${random_string.suffix.result}"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags
}

resource "azuread_application_federated_identity_credential" "hop" {
  for_each       = local.hops
  application_id = azuread_application.hop[each.key].id
  display_name   = "managed-identity"
  description    = "The agent's managed identity, for on-behalf-of exchanges"
  audiences      = [local.token_exchange_subject]
  issuer         = local.token_exchange_issuer
  subject        = azurerm_user_assigned_identity.hop[each.key].principal_id
}

resource "azurerm_role_assignment" "hop_acr_pull" {
  for_each             = local.hops
  scope                = data.azurerm_container_registry.shared.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.hop[each.key].principal_id
  principal_type       = "ServicePrincipal"
}

# MCP Gateway -> this gateway, as itself
data "azurerm_user_assigned_identity" "mcp_gateway" {
  count               = var.multi_hop_enabled ? 1 : 0
  name                = var.mcp_gateway_identity
  resource_group_name = local.rg
}

resource "azuread_app_role_assignment" "mcp_gateway_grants" {
  count               = var.multi_hop_enabled ? 1 : 0
  app_role_id         = random_uuid.role["A2a.Grants"].result
  principal_object_id = data.azurerm_user_assigned_identity.mcp_gateway[0].principal_id
  resource_object_id  = azuread_service_principal.gateway.object_id
}

resource "azurerm_container_app" "hop" {
  for_each                     = local.hops
  name                         = "a2agw-${each.key}"
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.hop[each.key].id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.hop[each.key].id
  }

  ingress {
    external_enabled = false
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = 0
    max_replicas = 1 # tasks live in memory (ADR 0007)
    container {
      name    = "agent"
      image   = "${local.acr}/${var.payment_hold_image}"
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["python", "-m", "payment_hold.specialist", "--role", each.key, "--host", "0.0.0.0", "--port", "8080", "--url", "http://a2agw-${each.key}/"]
      dynamic "env" {
        for_each = merge({
          AZURE_CLIENT_ID       = azurerm_user_assigned_identity.hop[each.key].client_id
          TENANT_ID             = local.tenant_id
          AGENT_CLIENT_ID       = azuread_application.hop[each.key].client_id
          AGENT_AUDIENCE        = azuread_application.hop[each.key].client_id
          A2A_GATEWAY_CLIENT_ID = azuread_application.gateway.client_id
          MCP_GATEWAY_URL       = local.payment_hold_env.MCP_GATEWAY_URL
          MCP_GATEWAY_SCOPE     = "api://${data.azuread_application.mcp_gateway.client_id}/Mcp.Access"
          }, each.value ? {
          A2A_GATEWAY_URL   = local.public_url
          A2A_GATEWAY_SCOPE = "api://${azuread_application.gateway.client_id}/A2A.Access"
        } : {})
        content {
          name  = env.key
          value = env.value
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image] # deploy-lab workflow
  }

  depends_on = [azurerm_role_assignment.hop_acr_pull]
}

# The deploy-lab workflow updates these apps (see github.tf).
resource "azurerm_role_assignment" "deploy_hop_app" {
  for_each             = local.hops
  scope                = azurerm_container_app.hop[each.key].id
  role_definition_name = "Contributor"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deploy_hop_identity" {
  for_each             = local.hops
  scope                = azurerm_user_assigned_identity.hop[each.key].id
  role_definition_name = "Managed Identity Operator"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

output "multi_hop" {
  description = "For MCP Gateway's terraform.tfvars: workload_agents and user_identity.grant_authority (docs/multi-hop.md)."
  value = var.multi_hop_enabled ? {
    workload_agents = {
      for alias, _ in local.hops : "agent-${alias}" => { client_id = azuread_application.hop[alias].client_id, on_behalf_of = true }
    }
    grant_authority = {
      url   = "${local.public_url}/v1/grants/authorize"
      scope = "api://${azuread_application.gateway.client_id}/.default"
    }
  } : null
}
