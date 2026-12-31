# The Model Gateway (ADR 0018 to 0020): container app a2agw-models, internal ingress, with its own
# identity and database. Off by default. Order of the rollout: docs/model-gateway-rollout.md.
#
# Two switches. model_gateway_enabled creates it, and no agent uses it yet. model_gateway_agents
# then moves one agent after the other; taking a name out again is the way back. The agents keep
# their own right to the models until all of them are moved and the owner decides to end it.

variable "model_gateway_enabled" {
  description = "Create the Model Gateway."
  type        = bool
  default     = false
}

variable "model_gateway_image" {
  description = "Image as a2agw-model@sha256:<digest> in the shared registry, used when the app is created. Later rollouts: the deploy-lab workflow."
  type        = string
  default     = null
  validation {
    condition     = var.model_gateway_image == null || can(regex("^a2agw-model@sha256:[0-9a-f]{64}$", var.model_gateway_image))
    error_message = "model_gateway_image must be a2agw-model@sha256:<digest>."
  }
}

variable "model_gateway_agents" {
  description = "Agents whose model calls go through the Model Gateway: payment-hold, payment-hold-user, chat."
  type        = set(string)
  default     = []
  validation {
    condition     = length(setsubtract(var.model_gateway_agents, ["payment-hold", "payment-hold-user", "chat"])) == 0
    error_message = "model_gateway_agents knows payment-hold, payment-hold-user and chat."
  }
  validation {
    condition     = length(var.model_gateway_agents) == 0 || var.model_gateway_enabled
    error_message = "model_gateway_agents needs model_gateway_enabled."
  }
  validation {
    # The registry knows these two only as callers for a signed-in user.
    condition     = length(setintersection(var.model_gateway_agents, ["payment-hold-user", "chat"])) == 0 || var.user_identity_enabled
    error_message = "payment-hold-user and chat need user_identity_enabled."
  }
}

locals {
  models_app   = "a2agw-models"
  models_count = var.model_gateway_enabled ? 1 : 0
  # Inside the shared environment only.
  models_url    = "https://${local.models_app}.internal.${data.azurerm_container_app_environment.shared.default_domain}"
  models_db_url = var.model_gateway_enabled ? "${data.azurerm_postgresql_flexible_server.shared.fqdn}:5432/${azurerm_postgresql_flexible_server_database.models[0].name}" : ""

  # Where an agent's model calls go. An agent refuses to start with both.
  model_direct_env = {
    MODEL_ENDPOINT   = "https://${var.model.account}.openai.azure.com/openai/v1/"
    MODEL_DEPLOYMENT = var.model.deployment
  }
  model_env = { for agent, scope in { payment-hold = ".default", payment-hold-user = "Models.Access", chat = "Models.Access" } :
    agent => contains(var.model_gateway_agents, agent) ? {
      MODEL_GATEWAY_URL   = local.models_url
      MODEL_GATEWAY_SCOPE = "api://${azuread_application.models[0].client_id}/${scope}"
      MODEL_PROFILE       = "standard"
      # It scales to zero, and a start takes up to a minute.
      MODEL_GATEWAY_SECONDS = "90"
    } : local.model_direct_env
  }

  models_env = var.model_gateway_enabled ? merge({
    MODELGW_TENANT_ID           = local.tenant_id
    MODELGW_AUDIENCES           = jsonencode([azuread_application.models[0].client_id, "api://${azuread_application.models[0].client_id}"])
    MODELGW_ENDPOINTS           = jsonencode({ lab-foundry = "https://${var.model.account}.openai.azure.com" })
    MODELGW_GRANTS_URL          = local.public_url
    MODELGW_GRANTS_SCOPE        = "api://${azuread_application.gateway.client_id}/.default"
    MODELGW_DATABASE_URL        = "postgresql+asyncpg://${azurerm_user_assigned_identity.models[0].name}@${local.models_db_url}"
    MODELGW_DATABASE_ENTRA_AUTH = "true"
    MODELGW_AZURE_CLIENT_ID     = azurerm_user_assigned_identity.models[0].client_id
    OTEL_SERVICE_NAME           = "modelgw"
    # The registry's callers. Without its variable nobody can be that caller.
    MODELGW_CALLER_LAB_PAYMENT_HOLD_CLIENT_ID = azurerm_user_assigned_identity.payment_hold.client_id
    }, var.user_identity_enabled ? {
    MODELGW_CALLER_LAB_PAYMENT_HOLD_USER_CLIENT_ID = azuread_application.payment_hold_user[0].client_id
    MODELGW_CALLER_LAB_CHAT_USER_CLIENT_ID         = azuread_application.chat[0].client_id
  } : {}, local.otlp_env) : {}
}

# --- who may ask ------------------------------------------------------------------------------

resource "random_uuid" "models" {
  for_each = var.model_gateway_enabled ? toset(["Models.Access", "Models.Call", "Models.Users"]) : []
}

resource "azuread_application" "models" {
  count            = local.models_count
  display_name     = "a2agw-models-lab"
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azuread_client_config.current.object_id]
  notes            = "Model Gateway (A2A Gateway ADR 0018). Managed by Terraform."

  api {
    requested_access_token_version = 2
    oauth2_permission_scope {
      id                         = random_uuid.models["Models.Access"].result
      value                      = "Models.Access"
      type                       = "Admin"
      enabled                    = true
      admin_consent_display_name = "Ask a model for the user"
      admin_consent_description  = "Lets a registered agent ask a model through the Model Gateway for the signed-in user."
    }
  }

  dynamic "app_role" {
    for_each = {
      "Models.Call"  = { members = "Application", description = "An agent that asks as itself, without a user" }
      "Models.Users" = { members = "User", description = "A registered agent may ask a model for this user" }
    }
    content {
      allowed_member_types = [app_role.value.members]
      description          = app_role.value.description
      display_name         = app_role.key
      id                   = random_uuid.models[app_role.key].result
      value                = app_role.key
      enabled              = true
    }
  }

  lifecycle {
    ignore_changes = [identifier_uris] # azuread_application_identifier_uri.models
  }
}

resource "azuread_application_identifier_uri" "models" {
  count          = local.models_count
  application_id = azuread_application.models[0].id
  identifier_uri = "api://${azuread_application.models[0].client_id}"
}

# Without a role here neither an application nor a user gets a token for it.
resource "azuread_service_principal" "models" {
  count                        = local.models_count
  client_id                    = azuread_application.models[0].client_id
  app_role_assignment_required = true
  owners                       = [data.azuread_client_config.current.object_id]
}

resource "azuread_app_role_assignment" "models_payment_hold" {
  count               = local.models_count
  app_role_id         = random_uuid.models["Models.Call"].result
  principal_object_id = azurerm_user_assigned_identity.payment_hold.principal_id
  resource_object_id  = azuread_service_principal.models[0].object_id
}

resource "azuread_app_role_assignment" "models_user" {
  for_each            = var.model_gateway_enabled && var.user_identity_enabled ? local.chat_users : []
  app_role_id         = random_uuid.models["Models.Users"].result
  principal_object_id = each.value
  resource_object_id  = azuread_service_principal.models[0].object_id
}

resource "azuread_application_pre_authorized" "models" {
  for_each = var.model_gateway_enabled && var.user_identity_enabled ? {
    chat              = azuread_application.chat[0].client_id
    payment-hold-user = azuread_application.payment_hold_user[0].client_id
  } : {}
  application_id       = azuread_application.models[0].id
  authorized_client_id = each.value
  permission_ids       = [random_uuid.models["Models.Access"].result]
}

# --- what it may do ---------------------------------------------------------------------------

resource "azurerm_user_assigned_identity" "models" {
  count               = local.models_count
  name                = "id-a2agw-models-${random_string.suffix.result}"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags
}

resource "azurerm_role_assignment" "models_acr_pull" {
  count                = local.models_count
  scope                = data.azurerm_container_registry.shared.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.models[0].principal_id
  principal_type       = "ServicePrincipal"
}

# Call models on the account; no right to change deployments or read keys.
resource "azurerm_role_assignment" "models_model" {
  count                = local.models_count
  scope                = data.azurerm_cognitive_account.model.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = azurerm_user_assigned_identity.models[0].principal_id
  principal_type       = "ServicePrincipal"
}

# Ask the A2A Gateway whether a task grant is still valid, nothing else.
resource "azuread_app_role_assignment" "models_grant_status" {
  count               = local.models_count
  app_role_id         = random_uuid.role["A2a.GrantStatus"].result
  principal_object_id = azurerm_user_assigned_identity.models[0].principal_id
  resource_object_id  = azuread_service_principal.gateway.object_id
}

# --- its database: rows only (ADR 0019) -------------------------------------------------------

resource "azurerm_postgresql_flexible_server_database" "models" {
  count     = local.models_count
  name      = "a2agw_models"
  server_id = data.azurerm_postgresql_flexible_server.shared.id
  charset   = "UTF8"
  collation = "en_US.utf8"
}

# With the A2A Gateway's identity, an administrator of the server already. The deploy-lab workflow
# starts it before each rollout (LAB_MODEL_GATEWAY=true); it is safe to run again.
resource "azurerm_container_app_job" "models_db" {
  count                        = local.models_count
  name                         = "caj-a2agw-models-db"
  location                     = local.location
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 300
  replica_retry_limit          = 1
  tags                         = local.tags

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.gateway.id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.gateway.id
  }

  template {
    container {
      name   = "prepare"
      image  = "${local.acr}/${coalesce(var.model_gateway_image, "missing")}"
      cpu    = 0.25
      memory = "0.5Gi"
      command = ["modelgw", "db", "prepare",
        "--name", azurerm_user_assigned_identity.models[0].name,
      "--object-id", azurerm_user_assigned_identity.models[0].principal_id]
      dynamic "env" {
        for_each = {
          MODELGW_DATABASE_URL        = "postgresql+asyncpg://${azurerm_user_assigned_identity.gateway.name}@${local.models_db_url}"
          MODELGW_DATABASE_ENTRA_AUTH = "true"
          MODELGW_AZURE_CLIENT_ID     = azurerm_user_assigned_identity.gateway.client_id
        }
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

  depends_on = [
    azurerm_role_assignment.acr_pull,
    azurerm_postgresql_flexible_server_active_directory_administrator.gateway,
  ]
}

# --- the app ----------------------------------------------------------------------------------

resource "azurerm_container_app" "models" {
  count                        = local.models_count
  name                         = local.models_app
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.models[0].id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.models[0].id
  }

  dynamic "secret" {
    for_each = local.otlp_on ? [1] : []
    content {
      name                = "otlp-headers"
      key_vault_secret_id = local.otlp_secret_uri
      identity            = azurerm_user_assigned_identity.models[0].id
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
    max_replicas = 1 # request limits and circuits are counted per replica
    container {
      name   = "models"
      image  = "${local.acr}/${coalesce(var.model_gateway_image, "missing")}"
      cpu    = 0.5
      memory = "1Gi"
      dynamic "env" {
        for_each = local.models_env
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
      readiness_probe { # one success is enough: the default of three costs 20 s at each start
        transport               = "HTTP"
        port                    = 8080
        path                    = "/healthz"
        interval_seconds        = 5
        success_count_threshold = 1
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image] # deploy-lab workflow
    precondition {
      condition     = var.model_gateway_image != null
      error_message = "model_gateway_enabled needs model_gateway_image (scripts/lab-deploy.ps1 sets it)."
    }
  }

  depends_on = [
    azurerm_role_assignment.models_acr_pull,
    azurerm_role_assignment.otlp_reader,
  ]
}

# --- the workflow's rights: the two objects above and their identity --------------------------

resource "azurerm_role_assignment" "deploy_models" {
  for_each = var.model_gateway_enabled ? {
    app = azurerm_container_app.models[0].id
    job = azurerm_container_app_job.models_db[0].id
  } : {}
  scope                = each.value
  role_definition_name = "Contributor"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deploy_models_identity" {
  count                = local.models_count
  scope                = azurerm_user_assigned_identity.models[0].id
  role_definition_name = "Managed Identity Operator"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}
