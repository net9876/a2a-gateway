# M4c: identity of the deploy-lab GitHub Actions workflow (OIDC, no secret). A token is
# issued only to jobs in the GitHub environment "lab" (required reviewer). It may push
# images to the shared registry and roll out A2A Gateway's own container apps, nothing
# else: no rights on the resource group (MiniBank's) or on MCP Gateway's apps.
# Infrastructure changes stay with `terraform apply` run by a person (scripts/lab-deploy.ps1).

variable "github_repository" {
  description = "owner/name of the repository whose deploy-lab workflow may deploy."
  type        = string
  default     = "net9876/a2a-gateway"
}

variable "github_subject_prefix" {
  description = <<-EOT
    Start of the OIDC subject GitHub issues for the repository. GitHub uses immutable IDs
    (repo:<owner>@<owner-id>/<name>@<repo-id>), which a renamed or re-created repository
    cannot take over. Read it with:
    gh api repos/<owner>/<name>/actions/oidc/customization/sub --jq .sub_claim_prefix
    Set in the git-ignored terraform.tfvars.
  EOT
  type        = string
  validation {
    condition     = can(regex("^repo:[^@/]+@[0-9]+/[^@/]+@[0-9]+$", var.github_subject_prefix))
    error_message = "github_subject_prefix must look like repo:<owner>@<id>/<name>@<id>."
  }
}

resource "azuread_application" "deploy" {
  display_name     = "a2agw-deploy-github"
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azuread_client_config.current.object_id]
  notes            = "A2A Gateway deploy-lab workflow (GitHub OIDC). Managed by Terraform."
}

resource "azuread_service_principal" "deploy" {
  client_id = azuread_application.deploy.client_id
  owners    = [data.azuread_client_config.current.object_id]
}

resource "azuread_application_federated_identity_credential" "github" {
  application_id = azuread_application.deploy.id
  display_name   = "github-lab"
  description    = "${var.github_repository}, environment lab"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://token.actions.githubusercontent.com"
  subject        = "${var.github_subject_prefix}:environment:lab"
}

# The registry is MCP Gateway's: AcrPush only (push and pull), not Contributor. The images
# are built on the runner, so `az acr build` (which needs more) is not used by the workflow.
resource "azurerm_role_assignment" "deploy_acr_push" {
  scope                = data.azurerm_container_registry.shared.id
  role_definition_name = "AcrPush"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deploy_apps" {
  for_each = merge(
    { (azurerm_container_app.gateway.name) = azurerm_container_app.gateway.id },
    { (azurerm_container_app.payment_hold.name) = azurerm_container_app.payment_hold.id },
    { for k, app in azurerm_container_app.echo : k => app.id },
    { for app in azurerm_container_app.chat : local.chat_app => app.id },
    { for app in azurerm_container_app.payment_hold_user : local.payment_hold_user_app => app.id },
  )
  scope                = each.value
  role_definition_name = "Contributor"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

# An app update sends the app's user-assigned identity again, which needs assign/action on it.
resource "azurerm_role_assignment" "deploy_identity" {
  scope                = azurerm_user_assigned_identity.gateway.id
  role_definition_name = "Managed Identity Operator"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deploy_payment_hold_identity" {
  scope                = azurerm_user_assigned_identity.payment_hold.id
  role_definition_name = "Managed Identity Operator"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deploy_chat_identity" {
  count                = var.chat_enabled ? 1 : 0
  scope                = azurerm_user_assigned_identity.chat[0].id
  role_definition_name = "Managed Identity Operator"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deploy_payment_hold_user_identity" {
  count                = local.user_count
  scope                = azurerm_user_assigned_identity.payment_hold_user[0].id
  role_definition_name = "Managed Identity Operator"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

# `az containerapp update` reads the environment the apps run in.
resource "azurerm_role_assignment" "deploy_environment" {
  scope                = data.azurerm_container_app_environment.shared.id
  role_definition_name = "Reader"
  principal_id         = azuread_service_principal.deploy.object_id
  principal_type       = "ServicePrincipal"
}

output "deploy_client_id" {
  description = "AZURE_CLIENT_ID secret of the GitHub environment lab."
  value       = azuread_application.deploy.client_id
}
