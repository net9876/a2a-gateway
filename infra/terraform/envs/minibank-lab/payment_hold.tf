# The first real agent (ADR 0007): container app a2agw-payment-hold, internal ingress, with its
# own identity. That identity, not a secret, signs in to the model and to MCP Gateway; what it
# may do there is granted in MCP Gateway's own repository and state (agent-payment-hold).

variable "payment_hold_image" {
  description = "Payment-hold agent image as a2agw-payment-hold@sha256:<digest> in the shared registry, used when the app is created. Later rollouts: the deploy-lab workflow."
  type        = string
  validation {
    condition     = can(regex("^a2agw-payment-hold@sha256:[0-9a-f]{64}$", var.payment_hold_image))
    error_message = "payment_hold_image must be a2agw-payment-hold@sha256:<digest>."
  }
}

variable "model" {
  description = "Existing Azure AI account (read only, apart from one role assignment) and the chat deployment the agent uses."
  type = object({
    account        = string
    resource_group = string
    deployment     = string
  })
}

data "azurerm_cognitive_account" "model" {
  name                = var.model.account
  resource_group_name = var.model.resource_group
}

# MCP Gateway's Entra app, for the token scope only.
data "azuread_application" "mcp_gateway" {
  display_name = "mcpgw-lab"
}

locals {
  payment_hold_app = "a2agw-payment-hold"
  # Without the model: that depends on the agent (model_gateway.tf).
  payment_hold_base_env = merge({
    OTEL_SERVICE_NAME = local.payment_hold_app
    AZURE_CLIENT_ID   = azurerm_user_assigned_identity.payment_hold.client_id
    MCP_GATEWAY_URL   = "https://ca-mcpgw-dataplane.${data.azurerm_container_app_environment.shared.default_domain}/mcp"
    MCP_GATEWAY_SCOPE = "api://${data.azuread_application.mcp_gateway.client_id}/.default"
  }, local.otlp_env)
  payment_hold_env = merge(local.payment_hold_base_env, local.model_env["payment-hold"])
}

resource "azurerm_user_assigned_identity" "payment_hold" {
  name                = "id-a2agw-payment-hold-${random_string.suffix.result}"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags
}

resource "azurerm_role_assignment" "payment_hold_acr_pull" {
  scope                = data.azurerm_container_registry.shared.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.payment_hold.principal_id
  principal_type       = "ServicePrincipal"
}

# This one secret only: the vault also holds the gateway's delegation chain key.
resource "azurerm_role_assignment" "payment_hold_secret" {
  scope                = "${azurerm_key_vault.this.id}/secrets/payment-hold-token"
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.payment_hold.principal_id
  principal_type       = "ServicePrincipal"
}

# Call models on the account; no right to change deployments or read keys.
resource "azurerm_role_assignment" "payment_hold_model" {
  scope                = data.azurerm_cognitive_account.model.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = azurerm_user_assigned_identity.payment_hold.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_container_app" "payment_hold" {
  name                         = local.payment_hold_app
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.payment_hold.id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.payment_hold.id
  }

  secret {
    name                = "gateway-token"
    key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/payment-hold-token"
    identity            = azurerm_user_assigned_identity.payment_hold.id
  }

  dynamic "secret" {
    for_each = local.otlp_on ? [1] : []
    content {
      name                = "otlp-headers"
      key_vault_secret_id = local.otlp_secret_uri
      identity            = azurerm_user_assigned_identity.payment_hold.id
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
      command = ["python", "-m", "payment_hold.server", "--host", "0.0.0.0", "--port", "8080", "--url", "http://${local.payment_hold_app}/"]
      dynamic "env" {
        for_each = local.payment_hold_env
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name        = "PAYMENT_HOLD_TOKEN"
        secret_name = "gateway-token"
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
    azurerm_role_assignment.payment_hold_acr_pull,
    azurerm_role_assignment.payment_hold_secret,
    azurerm_role_assignment.otlp_reader,
  ]
}

output "payment_hold_identity" {
  description = "For workload_agents in MCP Gateway's terraform.tfvars (agent-payment-hold)."
  value = {
    client_id    = azurerm_user_assigned_identity.payment_hold.client_id
    principal_id = azurerm_user_assigned_identity.payment_hold.principal_id
  }
}
