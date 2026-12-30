# Saved chats (CTX-005, ADR 0017): a database of the chat's own on the shared server. Off by default.
#
# The chat's identity may read and write rows there, nothing else. A job with the gateway's identity,
# which is an administrator of the server already, makes that role and the tables. The deploy-lab
# workflow starts it before each rollout of the chat (LAB_CHAT_STATE=true); it is safe to run again.

variable "chat_state_enabled" {
  description = "Keep chats in a database, so that they survive a restart. Needs chat_enabled."
  type        = bool
  default     = false
  validation {
    condition     = !var.chat_state_enabled || var.chat_enabled
    error_message = "chat_state_enabled needs chat_enabled."
  }
}

variable "chat_state_hours" {
  description = "How long a chat is kept after its last message. These are users' own words."
  type        = number
  default     = 24
  validation {
    condition     = var.chat_state_hours > 0 && var.chat_state_hours <= 720
    error_message = "chat_state_hours must be above 0 and at most 720 (30 days)."
  }
}

variable "chat_notes_enabled" {
  description = "Long-term notes a user writes down in the chat. Needs chat_state_enabled."
  type        = bool
  default     = false
  validation {
    condition     = !var.chat_notes_enabled || var.chat_state_enabled
    error_message = "chat_notes_enabled needs chat_state_enabled."
  }
}

locals {
  state_count  = var.chat_state_enabled ? 1 : 0
  state_server = "${data.azurerm_postgresql_flexible_server.shared.fqdn}:5432"
  chat_state_env = var.chat_state_enabled ? merge({
    AGENT_STATE_URL        = "postgresql+asyncpg://${azurerm_user_assigned_identity.chat[0].name}@${local.state_server}/${azurerm_postgresql_flexible_server_database.chat[0].name}"
    AGENT_STATE_ENTRA_AUTH = "1"
    AGENT_STATE_HOURS      = tostring(var.chat_state_hours)
  }, var.chat_notes_enabled ? { AGENT_STATE_NOTES = "1" } : {}) : {}
}

resource "azurerm_postgresql_flexible_server_database" "chat" {
  count     = local.state_count
  name      = "a2agw_chat"
  server_id = data.azurerm_postgresql_flexible_server.shared.id
  charset   = "UTF8"
  collation = "en_US.utf8"
}

resource "azurerm_container_app_job" "chat_db" {
  count                        = local.state_count
  name                         = "caj-a2agw-chat-db"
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
      name    = "prepare"
      image   = "${local.acr}/${coalesce(var.chat_image, "missing")}"
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["python", "-m", "agent_state.prepare"]
      dynamic "env" {
        for_each = {
          AZURE_CLIENT_ID           = azurerm_user_assigned_identity.gateway.client_id
          AGENT_STATE_URL           = "postgresql+asyncpg://${azurerm_user_assigned_identity.gateway.name}@${local.state_server}/${azurerm_postgresql_flexible_server_database.chat[0].name}"
          AGENT_STATE_ENTRA_AUTH    = "1"
          AGENT_STATE_APP_NAME      = azurerm_user_assigned_identity.chat[0].name
          AGENT_STATE_APP_OBJECT_ID = azurerm_user_assigned_identity.chat[0].principal_id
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

# The workflow gives the job its new image and starts it.
resource "azurerm_role_assignment" "deploy_chat_db" {
  count                = local.state_count
  scope                = azurerm_container_app_job.chat_db[0].id
  role_definition_name = "Contributor"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}
