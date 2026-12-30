# A2A Gateway in the MiniBank lab (M4, ADR 0006). Owner decision 2026-12-15: share MCP
# Gateway's lab platform. Its Container Apps environment, container registry and PostgreSQL
# server are read through data sources; nothing here changes them. A2A Gateway adds only
# its own objects next to them: a database, an identity (Entra admin of the shared server),
# a Key Vault, three container apps and its Entra app registrations, in its own state.
# The resource group and Log Analytics belong to MiniBank and are only read.

terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 3.7.0"
    }
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.81"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }
  # Values come from the git-ignored backend.local.hcl; see backend.hcl.example.
  backend "azurerm" {}
}

provider "azuread" {}

provider "azurerm" {
  features {
    key_vault {
      purge_soft_delete_on_destroy    = true # destroy/redeploy reuses the name
      recover_soft_deleted_key_vaults = false
    }
  }
}

variable "resource_group_name" {
  description = "The lab resource group (MiniBank's; read only)."
  type        = string
  default     = "rg-minibank-lab"
}

variable "mcp_lab_suffix" {
  description = "Name suffix of MCP Gateway's lab platform (cae-mcpgw-<s>, acrmcpgw<s>, psql-mcpgw-<s>): `terraform output` in mcp-gateway, or the resource names."
  type        = string
}

variable "gateway_image" {
  description = "Gateway image as a2agw@sha256:<digest> in the shared registry, used when the app is created (NFR-SEC-001: by digest). Later rollouts: the deploy-lab workflow."
  type        = string
  validation {
    condition     = can(regex("^a2agw@sha256:[0-9a-f]{64}$", var.gateway_image))
    error_message = "gateway_image must be a2agw@sha256:<digest>."
  }
}

variable "echo_image" {
  description = "Fixture agent image as a2agw-echo@sha256:<digest> in the shared registry."
  type        = string
  validation {
    condition     = can(regex("^a2agw-echo@sha256:[0-9a-f]{64}$", var.echo_image))
    error_message = "echo_image must be a2agw-echo@sha256:<digest>."
  }
}

variable "allowed_ip_ranges" {
  description = "CIDRs allowed to reach the gateway. Empty = open (Entra still required)."
  type        = list(string)
  default     = []
}

variable "otlp_endpoint" {
  description = "OTLP endpoint (ADR 0005). Needs the Key Vault secret with the header first. null = export off."
  type        = string
  default     = null
}

variable "otlp_headers_secret" {
  description = "An existing Key Vault secret with the OTLP header, e.g. MCP Gateway's grafana-otlp-headers, so that there is one token to rotate. null = secret otlp-headers in this gateway's own vault."
  type        = object({ vault = string, name = string })
  default     = null
}

data "azurerm_key_vault" "otlp" {
  count               = var.otlp_headers_secret == null ? 0 : 1
  name                = var.otlp_headers_secret.vault
  resource_group_name = data.azurerm_resource_group.lab.name
}

# The apps that record spans or metrics may read this one secret. The multi-hop agents call no
# model and record none, so they get neither the secret nor the endpoint.
resource "azurerm_role_assignment" "otlp_reader" {
  for_each = local.otlp_on ? merge(
    { gateway = azurerm_user_assigned_identity.gateway.principal_id },
    { payment-hold = azurerm_user_assigned_identity.payment_hold.principal_id },
    { for i in azurerm_user_assigned_identity.chat : "chat" => i.principal_id },
    { for i in azurerm_user_assigned_identity.payment_hold_user : "payment-hold-user" => i.principal_id },
    { for i in azurerm_user_assigned_identity.models : "models" => i.principal_id },
  ) : {}
  scope                = local.otlp_secret_scope
  role_definition_name = "Key Vault Secrets User"
  principal_id         = each.value
  principal_type       = "ServicePrincipal"
}

data "azuread_client_config" "current" {}

data "azurerm_resource_group" "lab" {
  name = var.resource_group_name
}

# --- MCP Gateway's lab platform, read only -------------------------------------------------

data "azurerm_container_app_environment" "shared" {
  name                = "cae-mcpgw-${var.mcp_lab_suffix}"
  resource_group_name = data.azurerm_resource_group.lab.name
}

data "azurerm_container_registry" "shared" {
  name                = "acrmcpgw${var.mcp_lab_suffix}"
  resource_group_name = data.azurerm_resource_group.lab.name
}

data "azurerm_postgresql_flexible_server" "shared" {
  name                = "psql-mcpgw-${var.mcp_lab_suffix}"
  resource_group_name = data.azurerm_resource_group.lab.name
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

locals {
  tags        = { component = "a2a-gateway", environment = "lab" }
  rg          = data.azurerm_resource_group.lab.name
  location    = data.azurerm_resource_group.lab.location
  tenant_id   = data.azuread_client_config.current.tenant_id
  acr         = data.azurerm_container_registry.shared.login_server
  gateway_app = "a2agw-gateway"
  public_url  = "https://${local.gateway_app}.${data.azurerm_container_app_environment.shared.default_domain}"
  otlp_on     = var.otlp_endpoint != null
  otlp_env = local.otlp_on ? {
    OTEL_EXPORTER_OTLP_ENDPOINT = var.otlp_endpoint
    OTEL_RESOURCE_ATTRIBUTES    = "deployment.environment.name=lab"
  } : {}
  otlp_secret_uri   = var.otlp_headers_secret == null ? "${azurerm_key_vault.this.vault_uri}secrets/otlp-headers" : "${data.azurerm_key_vault.otlp[0].vault_uri}secrets/${var.otlp_headers_secret.name}"
  otlp_secret_scope = var.otlp_headers_secret == null ? "${azurerm_key_vault.this.id}/secrets/otlp-headers" : "${data.azurerm_key_vault.otlp[0].id}/secrets/${var.otlp_headers_secret.name}"
}
