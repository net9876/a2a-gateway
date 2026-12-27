# The chat orchestrator (ADR 0013): container app a2agw-chat, external ingress, with its own
# identity. Off by default: it is a new app that anyone assigned to it can make spend model tokens.
# Turn it on with chat_enabled in terraform.tfvars, after the owner's approval.
#
# Two identities, kept apart:
# - The managed identity calls the A2A Gateway (app role A2a.Agents) and the model. The gateway sees
#   this application, never the user. With user_identity_enabled (ADR 0015) it loses that role: calls
#   carry the user's token instead, and the chat cannot fall back to its own identity.
# - The Entra app a2agw-chat-lab signs users in and gives access to nothing. It has no secret: it
#   trusts the managed identity (federated credential).

variable "chat_enabled" {
  description = "Create the chat orchestrator."
  type        = bool
  default     = false
}

variable "chat_image" {
  description = "Chat image as a2agw-chat@sha256:<digest> in the shared registry, used when the app is created. Later rollouts: the deploy-lab workflow."
  type        = string
  default     = null
  validation {
    condition     = var.chat_image == null || can(regex("^a2agw-chat@sha256:[0-9a-f]{64}$", var.chat_image))
    error_message = "chat_image must be a2agw-chat@sha256:<digest>."
  }
}

variable "chat_user_object_ids" {
  description = "Object IDs of Entra users who may sign in to the chat, besides the person who runs Terraform."
  type        = set(string)
  default     = []
}

locals {
  chat_app   = "a2agw-chat"
  chat_url   = "https://${local.chat_app}.${data.azurerm_container_app_environment.shared.default_domain}"
  chat_count = var.chat_enabled ? 1 : 0
  chat_otlp  = var.chat_enabled && local.otlp_on
  chat_users = var.chat_enabled ? setunion(var.chat_user_object_ids, [data.azuread_client_config.current.object_id]) : []
  chat_env = var.chat_enabled ? merge({
    AZURE_CLIENT_ID                                  = azurerm_user_assigned_identity.chat[0].client_id
    CHAT_PUBLIC_URL                                  = local.chat_url
    A2A_GATEWAY_URL                                  = local.public_url
    A2A_GATEWAY_SCOPE                                = "api://${azuread_application.gateway.client_id}/.default"
    MODEL_ENDPOINT                                   = "https://${var.model.account}.openai.azure.com/openai/v1/"
    MODEL_DEPLOYMENT                                 = var.model.deployment
    SIGN_IN_TENANT_ID                                = local.tenant_id
    SIGN_IN_CLIENT_ID                                = azuread_application.chat[0].client_id
    OTEL_SERVICE_NAME                                = local.chat_app
    }, local.otlp_on ? { OTEL_EXPORTER_OTLP_ENDPOINT = var.otlp_endpoint } : {}, var.user_identity_enabled ? {
    A2A_GATEWAY_USER_SCOPE                           = "api://${azuread_application.gateway.client_id}/A2A.Access"
  } : {}) : {}
}

# --- the application: calls the gateway and the model ----------------------------------------

resource "azurerm_user_assigned_identity" "chat" {
  count               = local.chat_count
  name                = "id-a2agw-chat-${random_string.suffix.result}"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags
}

# Which agents it may call is in the registry (allowed_callers), not here.
resource "azuread_app_role_assignment" "chat_gateway" {
  count               = var.chat_enabled && !var.user_identity_enabled ? 1 : 0
  app_role_id         = random_uuid.role["A2a.Agents"].result
  principal_object_id = azurerm_user_assigned_identity.chat[0].principal_id
  resource_object_id  = azuread_service_principal.gateway.object_id
}

resource "azurerm_role_assignment" "chat_acr_pull" {
  count                = local.chat_count
  scope                = data.azurerm_container_registry.shared.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.chat[0].principal_id
  principal_type       = "ServicePrincipal"
}

# Call models on the account; no right to change deployments or read keys.
resource "azurerm_role_assignment" "chat_model" {
  count                = local.chat_count
  scope                = data.azurerm_cognitive_account.model.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = azurerm_user_assigned_identity.chat[0].principal_id
  principal_type       = "ServicePrincipal"
}

# This one secret only, and only with export on.
resource "azurerm_role_assignment" "chat_otlp_secret" {
  count                = local.chat_otlp ? 1 : 0
  scope                = "${azurerm_key_vault.this.id}/secrets/otlp-headers"
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.chat[0].principal_id
  principal_type       = "ServicePrincipal"
}

# --- the users: sign-in only -----------------------------------------------------------------

data "azuread_application_published_app_ids" "well_known" {}

data "azuread_service_principal" "graph" {
  client_id = data.azuread_application_published_app_ids.well_known.result["MicrosoftGraph"]
}

resource "azuread_application" "chat" {
  count            = local.chat_count
  display_name     = "a2agw-chat-lab"
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azuread_client_config.current.object_id]
  notes            = "Sign-in of the A2A Gateway lab chat. Managed by Terraform."

  web {
    redirect_uris = ["${local.chat_url}/auth/callback"]
  }

  required_resource_access {
    resource_app_id = data.azuread_service_principal.graph.client_id
    dynamic "resource_access" {
      for_each = ["openid", "profile"]
      content {
        id   = data.azuread_service_principal.graph.oauth2_permission_scope_ids[resource_access.value]
        type = "Scope"
      }
    }
  }
}

resource "azuread_application_federated_identity_credential" "chat" {
  count          = local.chat_count
  application_id = azuread_application.chat[0].id
  display_name   = "managed-identity"
  description    = "The chat's managed identity, instead of a client secret"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://login.microsoftonline.com/${local.tenant_id}/v2.0"
  subject        = azurerm_user_assigned_identity.chat[0].principal_id
}

# Only assigned users can sign in.
resource "azuread_service_principal" "chat" {
  count                        = local.chat_count
  client_id                    = azuread_application.chat[0].client_id
  app_role_assignment_required = true
  owners                       = [data.azuread_client_config.current.object_id]
}

resource "azuread_app_role_assignment" "chat_user" {
  for_each            = local.chat_users
  app_role_id         = "00000000-0000-0000-0000-000000000000" # default access
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.chat[0].object_id
}

# Users cannot consent to an app that requires assignment, so the consent is given here: who the
# user is (openid, profile), nothing else.
resource "azuread_service_principal_delegated_permission_grant" "chat" {
  count                                = local.chat_count
  service_principal_object_id          = azuread_service_principal.chat[0].object_id
  resource_service_principal_object_id = data.azuread_service_principal.graph.object_id
  claim_values                         = ["openid", "profile"]
}

# --- the app ---------------------------------------------------------------------------------

resource "azurerm_container_app" "chat" {
  count                        = local.chat_count
  name                         = local.chat_app
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.chat[0].id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.chat[0].id
  }

  dynamic "secret" {
    for_each = local.otlp_on ? [1] : []
    content {
      name                = "otlp-headers"
      key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/otlp-headers"
      identity            = azurerm_user_assigned_identity.chat[0].id
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
    dynamic "ip_security_restriction" {
      for_each = var.allowed_ip_ranges
      content {
        name             = "allow-${ip_security_restriction.key}"
        action           = "Allow"
        ip_address_range = ip_security_restriction.value
      }
    }
  }

  template {
    min_replicas = 0
    max_replicas = 1 # sessions live in memory (ADR 0013)
    container {
      name   = "chat"
      image  = "${local.acr}/${coalesce(var.chat_image, "missing")}"
      cpu    = 0.25
      memory = "0.5Gi"
      dynamic "env" {
        for_each = local.chat_env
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
      liveness_probe {
        transport = "HTTP"
        port      = 8080
        path      = "/healthz"
      }
      readiness_probe {
        transport = "HTTP"
        port      = 8080
        path      = "/healthz"
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image] # deploy-lab workflow
    precondition {
      condition     = var.chat_image != null
      error_message = "chat_enabled needs chat_image (scripts/lab-deploy.ps1 sets it)."
    }
  }

  depends_on = [
    azurerm_role_assignment.chat_acr_pull,
    azurerm_role_assignment.chat_otlp_secret,
  ]
}

output "chat_url" {
  description = "The chat, when chat_enabled."
  value       = var.chat_enabled ? local.chat_url : null
}
