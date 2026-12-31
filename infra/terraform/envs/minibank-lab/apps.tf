# Container apps in the shared environment: the gateway (external ingress) and the two
# fixture agents (internal ingress, reached by app name: http://a2agw-echo/).

locals {
  callers_env = merge({
    A2AGW_CALLER_LAB_ORCHESTRATOR_CLIENT_ID = azuread_application.caller["a2agw-orchestrator-lab"].client_id
    A2AGW_CALLER_LAB_ADMIN_CLIENT_ID        = azuread_application.caller["a2agw-admin-lab"].client_id
    }, var.chat_enabled ? {
    A2AGW_CALLER_LAB_CHAT_ORCHESTRATOR_CLIENT_ID = azurerm_user_assigned_identity.chat[0].client_id
    } : {}, var.model_gateway_enabled ? {
    A2AGW_CALLER_LAB_MODEL_GATEWAY_CLIENT_ID = azurerm_user_assigned_identity.models[0].client_id
  } : {})
  gateway_env = merge(local.callers_env, local.gateway_user_env, local.gateway_hop_env, {
    A2AGW_PUBLIC_URL                = local.public_url
    A2AGW_TENANT_ID                 = local.tenant_id
    A2AGW_AUDIENCES                 = jsonencode([azuread_application.gateway.client_id, "api://${azuread_application.gateway.client_id}"])
    A2AGW_DATABASE_URL              = "postgresql+asyncpg://${azurerm_user_assigned_identity.gateway.name}@${data.azurerm_postgresql_flexible_server.shared.fqdn}:5432/${azurerm_postgresql_flexible_server_database.a2agw.name}"
    A2AGW_DATABASE_ENTRA_AUTH       = "true"
    A2AGW_DATABASE_MIGRATE_ON_START = "true"
    # An agent that scaled to zero needs up to a minute to answer. With the default of 30 s every
    # check of a sleeping agent times out, and its card is never verified.
    A2AGW_CARD_CHECK_TIMEOUT_SECONDS = "120"
    A2AGW_AZURE_CLIENT_ID            = azurerm_user_assigned_identity.gateway.client_id
    # The payment-hold agent, MCP Gateway and its tool servers may all start from zero (ADR 0007).
    # With this gateway's own start (about 50 s) it stays below the ingress limit of 240 s.
    A2AGW_REQUEST_TIMEOUT_SECONDS = "180"
    # Two replicas at most share every limit through the database (ADR 0004).
    OTEL_SERVICE_NAME = "a2agw"
  }, local.otlp_env)
  echo_apps = {
    "a2agw-echo"        = []
    "a2agw-echo-legacy" = ["--legacy"]
  }
}

resource "azurerm_container_app" "gateway" {
  name                         = local.gateway_app
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.gateway.id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.gateway.id
  }

  secret {
    name                = "chain-keys"
    key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/chain-keys"
    identity            = azurerm_user_assigned_identity.gateway.id
  }

  # Downstream credential of the payment-hold agent (manifest credential env, ADR 0007).
  secret {
    name                = "payment-hold-token"
    key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/payment-hold-token"
    identity            = azurerm_user_assigned_identity.gateway.id
  }

  # Signs the limits sent with a user's identity (ADR 0015).
  dynamic "secret" {
    for_each = var.user_identity_enabled ? [1] : []
    content {
      name                = "delegation-key"
      key_vault_secret_id = "${azurerm_key_vault.this.vault_uri}secrets/delegation-key"
      identity            = azurerm_user_assigned_identity.gateway.id
    }
  }

  dynamic "secret" {
    for_each = local.otlp_on ? [1] : []
    content {
      name                = "otlp-headers"
      key_vault_secret_id = local.otlp_secret_uri
      identity            = azurerm_user_assigned_identity.gateway.id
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
    max_replicas = 2

    container {
      name   = "gateway"
      image  = "${local.acr}/${var.gateway_image}"
      cpu    = 0.5
      memory = "1Gi"
      dynamic "env" {
        for_each = local.gateway_env
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name        = "A2AGW_CHAIN_KEYS"
        secret_name = "chain-keys"
      }
      env {
        name        = "PAYMENT_HOLD_TOKEN"
        secret_name = "payment-hold-token"
      }
      dynamic "env" {
        for_each = var.user_identity_enabled ? [1] : []
        content {
          name        = "A2AGW_DELEGATION_KEY"
          secret_name = "delegation-key"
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
    # After creation, images are rolled out (signed, by digest) by the deploy-lab workflow.
    ignore_changes = [template[0].container[0].image]
  }

  depends_on = [
    azurerm_role_assignment.acr_pull,
    azurerm_role_assignment.kv_gateway,
    azurerm_role_assignment.otlp_reader,
    azurerm_postgresql_flexible_server_active_directory_administrator.gateway,
  ]
}

resource "azurerm_container_app" "echo" {
  for_each                     = local.echo_apps
  name                         = each.key
  resource_group_name          = local.rg
  container_app_environment_id = data.azurerm_container_app_environment.shared.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.gateway.id]
  }

  registry {
    server   = local.acr
    identity = azurerm_user_assigned_identity.gateway.id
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
    max_replicas = 1
    container {
      name    = "agent"
      image   = "${local.acr}/${var.echo_image}"
      cpu     = 0.25
      memory  = "0.5Gi"
      command = concat(["python", "/app/echo_agent.py", "--host", "0.0.0.0", "--port", "8080", "--url", "http://${each.key}/"], each.value)
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image] # deploy-lab workflow
  }

  depends_on = [azurerm_role_assignment.acr_pull]
}
