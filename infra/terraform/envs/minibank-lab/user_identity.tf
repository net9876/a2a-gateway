# The signed-in user's identity through the chain (ADR 0015): chat -> gateway -> payment-hold ->
# MCP Gateway -> payment server. Off by default. Order of the rollout: docs/user-identity.md.
#
# Every hop exchanges the user's token at Entra (on-behalf-of) and proves itself with its managed
# identity (federated credential). There is no client secret. The one new secret is the key that
# signs A2A-Gateway-Delegation, made by scripts/lab-deploy.ps1 and never in state.

variable "user_identity_enabled" {
  description = "Chat calls go out for the signed-in user, to an agent of their own (a2agw-payment-hold-user). Needs chat_enabled."
  type        = bool
  default     = false
  validation {
    condition     = !var.user_identity_enabled || var.chat_enabled
    error_message = "user_identity_enabled needs chat_enabled."
  }
}

variable "payments_user_object_ids" {
  description = "Object IDs of chat users who may use the payment agent (role A2a.Payments). Which payments they see is set in MCP Gateway's payment_readers."
  type        = set(string)
  default     = []
}

locals {
  user_count             = var.user_identity_enabled ? 1 : 0
  payment_hold_user_app  = "a2agw-payment-hold-user"
  delegation_audience    = "api://mcpgw-lab" # registry: payment-hold-user, delegation.audience
  token_exchange_issuer  = "https://login.microsoftonline.com/${local.tenant_id}/v2.0"
  token_exchange_subject = "api://AzureADTokenExchange"
  gateway_user_env = var.user_identity_enabled ? {
    A2AGW_OBO_CLIENT_ID = azuread_application.gateway.client_id
    A2AGW_OBO_AUDIENCES = jsonencode(merge(local.hop_audiences, {
      "api://${local.payment_hold_user_app}" = "api://${azuread_application.payment_hold_user[0].client_id}"
    }))
    A2AGW_CALLER_LAB_CHAT_USER_CLIENT_ID = azuread_application.chat[0].client_id
    A2AGW_PAYMENT_HOLD_USER_CLIENT_ID    = azuread_application.payment_hold_user[0].client_id
  } : {}
  payment_hold_user_env = var.user_identity_enabled ? merge(local.payment_hold_base_env, local.model_env["payment-hold-user"], {
    OTEL_SERVICE_NAME     = local.payment_hold_user_app
    AZURE_CLIENT_ID       = azurerm_user_assigned_identity.payment_hold_user[0].client_id
    MCP_GATEWAY_SCOPE     = "api://${data.azuread_application.mcp_gateway.client_id}/Mcp.Access"
    TENANT_ID             = local.tenant_id
    AGENT_CLIENT_ID       = azuread_application.payment_hold_user[0].client_id
    AGENT_AUDIENCE        = azuread_application.payment_hold_user[0].client_id
    A2A_GATEWAY_CLIENT_ID = azuread_application.gateway.client_id
  }) : {}
}

# --- chat -> gateway --------------------------------------------------------------------------

resource "random_uuid" "gateway_user_scope" {}

resource "azuread_application_pre_authorized" "chat_gateway" {
  count                = local.user_count
  application_id       = azuread_application.gateway.id
  authorized_client_id = azuread_application.chat[0].client_id
  permission_ids       = [random_uuid.gateway_user_scope.result]
}

# The gateway requires assignment: without a role here a user gets no token for it. Every chat user
# may sign in and list agents (none, unless another role opens one).
resource "azuread_app_role_assignment" "gateway_user" {
  for_each            = var.user_identity_enabled ? local.chat_users : []
  app_role_id         = random_uuid.role["A2a.Users"].result
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.gateway.object_id
}

resource "azuread_app_role_assignment" "payments_user" {
  for_each            = var.user_identity_enabled ? var.payments_user_object_ids : []
  app_role_id         = random_uuid.role["A2a.Payments"].result
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.gateway.object_id
}

# --- gateway -> agent -------------------------------------------------------------------------

resource "azuread_application_federated_identity_credential" "gateway" {
  count          = local.user_count
  application_id = azuread_application.gateway.id
  display_name   = "managed-identity"
  description    = "The gateway's managed identity, for on-behalf-of exchanges"
  audiences      = [local.token_exchange_subject]
  issuer         = local.token_exchange_issuer
  subject        = azurerm_user_assigned_identity.gateway.principal_id
}

resource "random_uuid" "agent_user_scope" {
  count = local.user_count
}

resource "azuread_application" "payment_hold_user" {
  count            = local.user_count
  display_name     = local.payment_hold_user_app
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azuread_client_config.current.object_id]
  notes            = "Payment-hold agent for signed-in users (A2A Gateway ADR 0015). Managed by Terraform."

  api {
    requested_access_token_version = 2
    oauth2_permission_scope {
      id                         = random_uuid.agent_user_scope[0].result
      value                      = "Agent.Access"
      type                       = "Admin"
      enabled                    = true
      admin_consent_display_name = "Call the payment-hold agent for the user"
      admin_consent_description  = "Lets the A2A Gateway call the payment-hold agent for the signed-in user."
    }
  }

  lifecycle {
    ignore_changes = [identifier_uris] # azuread_application_identifier_uri.payment_hold_user
  }
}

resource "azuread_application_identifier_uri" "payment_hold_user" {
  count          = local.user_count
  application_id = azuread_application.payment_hold_user[0].id
  identifier_uri = "api://${azuread_application.payment_hold_user[0].client_id}"
}

resource "azuread_service_principal" "payment_hold_user" {
  count     = local.user_count
  client_id = azuread_application.payment_hold_user[0].client_id
  owners    = [data.azuread_client_config.current.object_id]
}

resource "azuread_application_pre_authorized" "gateway_agent" {
  count                = local.user_count
  application_id       = azuread_application.payment_hold_user[0].id
  authorized_client_id = azuread_application.gateway.client_id
  permission_ids       = [random_uuid.agent_user_scope[0].result]
}

# --- agent -> MCP Gateway: consent is given in MCP Gateway's own Terraform -----------------------

resource "azurerm_user_assigned_identity" "payment_hold_user" {
  count               = local.user_count
  name                = "id-a2agw-payment-hold-user-${random_string.suffix.result}"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags
}

resource "azuread_application_federated_identity_credential" "payment_hold_user" {
  count          = local.user_count
  application_id = azuread_application.payment_hold_user[0].id
  display_name   = "managed-identity"
  description    = "The agent's managed identity, for on-behalf-of exchanges"
  audiences      = [local.token_exchange_subject]
  issuer         = local.token_exchange_issuer
  subject        = azurerm_user_assigned_identity.payment_hold_user[0].principal_id
}

resource "azurerm_role_assignment" "payment_hold_user_acr_pull" {
  count                = local.user_count
  scope                = data.azurerm_container_registry.shared.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.payment_hold_user[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "payment_hold_user_model" {
  count                = local.user_count
  scope                = data.azurerm_cognitive_account.model.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = azurerm_user_assigned_identity.payment_hold_user[0].principal_id
  principal_type       = "ServicePrincipal"
}

# Same image as a2agw-payment-hold, no secret at all: it accepts only user tokens.
resource "azurerm_container_app" "payment_hold_user" {
  count                        = local.user_count
  name                         = local.payment_hold_user_app
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.payment_hold_user[0].id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.payment_hold_user[0].id
  }

  dynamic "secret" {
    for_each = local.otlp_on ? [1] : []
    content {
      name                = "otlp-headers"
      key_vault_secret_id = local.otlp_secret_uri
      identity            = azurerm_user_assigned_identity.payment_hold_user[0].id
    }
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
      command = ["python", "-m", "payment_hold.server", "--host", "0.0.0.0", "--port", "8080", "--url", "http://${local.payment_hold_user_app}/"]
      dynamic "env" {
        for_each = local.payment_hold_user_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.otlp_on ? [1] : []
        content {
          name        = "OTEL_EXPORTER_OTLP_HEADERS"
          secret_name = "otlp-headers"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image] # deploy-lab workflow
  }

  depends_on = [
    azurerm_role_assignment.payment_hold_user_acr_pull,
    azurerm_role_assignment.otlp_reader,
  ]
}

output "user_identity" {
  description = "For MCP Gateway's terraform.tfvars (user_identity). The public key: docs/user-identity.md."
  value = var.user_identity_enabled ? {
    agent_client_id   = azuread_application.payment_hold_user[0].client_id
    delegation_issuer = local.public_url
  } : null
}
