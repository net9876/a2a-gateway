# Offline: every provider is a mock, only plans are made, nothing reaches Azure.
#   terraform init -backend=false && terraform test

mock_provider "azurerm" {
  # The provider checks the shape of IDs, also in a mock.
  mock_data "azurerm_cognitive_account" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.CognitiveServices/accounts/acc" }
  }
  mock_data "azurerm_container_registry" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.ContainerRegistry/registries/acr" }
  }
  mock_data "azurerm_container_app_environment" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.App/managedEnvironments/env" }
  }
  mock_data "azurerm_postgresql_flexible_server" {
    defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.DBforPostgreSQL/flexibleServers/psql" }
  }
}
mock_provider "random" {}
mock_provider "azuread" {
  mock_data "azuread_client_config" {
    defaults = { tenant_id = "00000000-0000-0000-0000-000000000000", object_id = "00000000-0000-0000-0000-000000000000" }
  }
  mock_data "azuread_application_published_app_ids" {
    defaults = { result = { MicrosoftGraph = "00000000-0000-0000-0000-000000000000" } }
  }
  mock_data "azuread_service_principal" {
    defaults = { object_id = "00000000-0000-0000-0000-000000000000", oauth2_permission_scope_ids = { openid = "00000000-0000-0000-0000-000000000000", profile = "00000000-0000-0000-0000-000000000000", offline_access = "00000000-0000-0000-0000-000000000000" } }
  }
}

variables {
  mcp_lab_suffix        = "test"
  gateway_image         = "a2agw@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  echo_image            = "a2agw-echo@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  payment_hold_image    = "a2agw-payment-hold@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  chat_image            = "a2agw-chat@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  model_gateway_image   = "a2agw-model@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  model                 = { account = "acc", resource_group = "rg", deployment = "small" }
  github_subject_prefix = "repo:o@1/r@2"
  chat_enabled          = true
  user_identity_enabled = true
}

run "off_changes_nothing" {
  command = plan
  assert {
    condition     = length(azurerm_container_app.models) + length(azuread_application.models) + length(azurerm_container_app_job.models_db) + length(azurerm_role_assignment.models_model) == 0
    error_message = "Off must create nothing."
  }
  assert {
    condition     = !contains(keys(random_uuid.role), "A2a.GrantStatus")
    error_message = "Off must leave the A2A Gateway's roles as they are."
  }
  assert {
    condition     = alltrue([for e in [local.payment_hold_env, local.payment_hold_user_env, local.chat_env] : e.MODEL_DEPLOYMENT == "small" && !contains(keys(e), "MODEL_GATEWAY_URL")])
    error_message = "Off: every agent keeps its model endpoint."
  }
  assert {
    condition     = toset(azuread_service_principal_delegated_permission_grant.chat[0].claim_values) == toset(["openid", "profile"])
    error_message = "Off: the chat's consent stays."
  }
}

run "on_without_agents" {
  command = plan
  variables { model_gateway_enabled = true }
  assert {
    condition     = azurerm_container_app.models[0].template[0].min_replicas == 0 && !azurerm_container_app.models[0].ingress[0].external_enabled
    error_message = "It scales to zero and is not on the internet."
  }
  assert {
    condition     = !contains(keys(local.payment_hold_env), "MODEL_GATEWAY_URL") && !contains(keys(local.chat_env), "MODEL_GATEWAY_URL")
    error_message = "No agent moves by itself."
  }
}

run "one_agent_at_a_time" {
  command = plan
  variables {
    model_gateway_enabled = true
    model_gateway_agents  = ["payment-hold-user"]
  }
  assert {
    condition     = contains(keys(local.payment_hold_user_env), "MODEL_GATEWAY_URL") && !contains(keys(local.payment_hold_user_env), "MODEL_ENDPOINT")
    error_message = "A moved agent knows the gateway only."
  }
  assert {
    condition     = contains(keys(local.payment_hold_env), "MODEL_ENDPOINT") && contains(keys(local.chat_env), "MODEL_ENDPOINT")
    error_message = "The others stay."
  }
}

run "the_chat_may_refresh_once" {
  command = plan
  variables {
    model_gateway_enabled = true
    model_gateway_agents  = ["chat"]
  }
  assert {
    condition     = contains(azuread_service_principal_delegated_permission_grant.chat[0].claim_values, "offline_access")
    error_message = "Its second token at sign-in needs offline_access."
  }
}

run "agents_need_the_gateway" {
  command = plan
  variables { model_gateway_agents = ["chat"] }
  expect_failures = [var.model_gateway_agents]
}

run "no_unknown_agents" {
  command = plan
  variables {
    model_gateway_enabled = true
    model_gateway_agents  = ["other"]
  }
  expect_failures = [var.model_gateway_agents]
}
