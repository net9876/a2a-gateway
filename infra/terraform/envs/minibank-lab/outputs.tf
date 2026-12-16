output "gateway_url" {
  description = "A2AGW_DEPLOYED_URL for tests/test_deployed.py."
  value       = local.public_url
}

output "lab" {
  description = "Names and IDs the lab scripts and tests use (no secrets)."
  value = {
    resource_group      = local.rg
    acr_name            = data.azurerm_container_registry.shared.name
    key_vault_name      = azurerm_key_vault.this.name
    gateway_app         = azurerm_container_app.gateway.name
    tenant_id           = local.tenant_id
    gateway_client_id   = azuread_application.gateway.client_id
    orchestrator_client = azuread_application.caller["a2agw-orchestrator-lab"].client_id
    admin_client        = azuread_application.caller["a2agw-admin-lab"].client_id
  }
}

output "key_vault_name" {
  value = azurerm_key_vault.this.name
}

output "acr_name" {
  description = "The shared registry (MCP Gateway's) the images are built in."
  value       = data.azurerm_container_registry.shared.name
}
