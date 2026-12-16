# A2A Gateway's own objects next to the shared platform.

resource "azurerm_user_assigned_identity" "gateway" {
  name                = "id-a2agw-${random_string.suffix.result}"
  location            = local.location
  resource_group_name = local.rg
  tags                = local.tags
}

# Pull from the shared registry (an additional role assignment; the registry is unchanged).
resource "azurerm_role_assignment" "acr_pull" {
  scope                = data.azurerm_container_registry.shared.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.gateway.principal_id
  principal_type       = "ServicePrincipal"
}

# Key Vault: the delegation chain key (ADR 0003), downstream credentials for real agents
# later, and the OTLP header. Values are set by scripts, never by Terraform (no state).
resource "azurerm_key_vault" "this" {
  name                       = "kv-a2agw-${random_string.suffix.result}"
  location                   = local.location
  resource_group_name        = local.rg
  tenant_id                  = local.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
  purge_protection_enabled   = false # lab: destroy/redeploy
  soft_delete_retention_days = 7
  tags                       = local.tags
}

resource "azurerm_role_assignment" "kv_gateway" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.gateway.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "kv_deployer" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azuread_client_config.current.object_id
}

# Own database on the shared server. The gateway runs its migrations, so its identity is an
# Entra admin of the server, like MCP Gateway's (lab trade-off, ADR 0006).
resource "azurerm_postgresql_flexible_server_database" "a2agw" {
  name      = "a2agw"
  server_id = data.azurerm_postgresql_flexible_server.shared.id
  charset   = "UTF8"
  collation = "en_US.utf8"
}

resource "azurerm_postgresql_flexible_server_active_directory_administrator" "gateway" {
  server_name         = data.azurerm_postgresql_flexible_server.shared.name
  resource_group_name = local.rg
  tenant_id           = local.tenant_id
  object_id           = azurerm_user_assigned_identity.gateway.principal_id
  principal_name      = azurerm_user_assigned_identity.gateway.name
  principal_type      = "ServicePrincipal"
}
