<#
.SYNOPSIS
  Deploy (or redeploy) A2A Gateway to the shared MiniBank lab (M4, ADR 0006).
  1. creates A2A Gateway's Key Vault (shows the plan and asks, unless -AutoApprove)
  2. stores a delegation chain key and the payment-hold agent's credential in it if there
     are none (generated here, never in state)
  3. first deploy of an app only: builds its image in the shared registry, reads the digest
     (afterwards the deploy-lab workflow rolls out signed images; -BuildImages forces a build)
  4. applies the rest with the images pinned by digest (NFR-SEC-001), and waits for ready
  Changes nothing of MCP Gateway or MiniBank except: a database and an Entra admin on the
  shared PostgreSQL server, and image repositories a2agw* in the shared registry. One role assignment on
  the Azure AI account in terraform.tfvars lets the payment-hold agent call its model.
.EXAMPLE
  ./scripts/lab-deploy.ps1
#>
param(
  [string] $ImageTag = (git rev-parse --short=12 HEAD),
  [string] $ResourceGroup = 'rg-minibank-lab',
  [switch] $AutoApprove,
  [switch] $BuildImages
)
. "$PSScriptRoot/lab-common.ps1"
[string[]] $approve = @(); if ($AutoApprove) { $approve = @('-auto-approve') }
Initialize-LabTerraform
# Placeholders for the targeted first step only; the image variables are not used there.
$zero = 'sha256:' + ('0' * 64)
[string[]] $noImages = @("-var=gateway_image=a2agw@$zero", "-var=echo_image=a2agw-echo@$zero", "-var=payment_hold_image=a2agw-payment-hold@$zero")

Write-Host '== 1/4 Key Vault'
terraform "-chdir=$TfDir" apply '-input=false' @approve @noImages `
  '-target=azurerm_key_vault.this' '-target=azurerm_role_assignment.kv_deployer' `
  '-target=data.azurerm_container_registry.shared'  # so the acr_name output is saved
$vault = terraform "-chdir=$TfDir" output -raw key_vault_name

Write-Host '== 2/4 generated secrets'
$has = az keyvault secret list --vault-name $vault --query "[?name=='chain-keys'] | length(@)" -o tsv
if ($has -eq '0') {
  Set-VaultSecret $vault 'chain-keys' (ConvertTo-Json @(New-RandomKey) -Compress)
  Write-Host 'chain-keys stored (new key)'
} else { Write-Host 'chain-keys present (kept)' }
$has = az keyvault secret list --vault-name $vault --query "[?name=='payment-hold-token'] | length(@)" -o tsv
if ($has -eq '0') {
  Set-VaultSecret $vault 'payment-hold-token' (New-RandomKey)
  Write-Host 'payment-hold-token stored (new)'
} else { Write-Host 'payment-hold-token present (kept)' }

$users = Select-String -Path (Join-Path $TfDir 'terraform.tfvars') -Pattern '^\s*user_identity_enabled\s*=\s*true' -Quiet
if ($users) {  # signs A2A-Gateway-Delegation (ADR 0015): an Ed25519 seed is 32 random bytes
  $has = az keyvault secret list --vault-name $vault --query "[?name=='delegation-key'] | length(@)" -o tsv
  if ($has -eq '0') {
    Set-VaultSecret $vault 'delegation-key' (New-RandomKey)
    Write-Host 'delegation-key stored (new); its public key goes to MCP Gateway (docs/user-identity.md)'
  } else { Write-Host 'delegation-key present (kept)' }
}

Write-Host '== 3/4 images'
$acr = terraform "-chdir=$TfDir" output -raw acr_name
$running = $null  # az fails (stops the script) when the app does not exist yet
try { $running = az containerapp show -g $ResourceGroup -n a2agw-gateway --query 'properties.template.containers[0].image' -o tsv 2>$null } catch { }
if ($running -and -not $BuildImages) {
  # After creation the deploy-lab workflow rolls out signed images (M4c) and Terraform
  # ignores the image; pass the running digests so the variables stay true.
  $echoRunning = az containerapp show -g $ResourceGroup -n a2agw-echo --query 'properties.template.containers[0].image' -o tsv
  $gw = ($running -split '@')[1]; $echo = ($echoRunning -split '@')[1]
  Write-Host 'apps exist: keeping the running images (new images: the deploy-lab workflow)'
} else {
  az acr build -r $acr -t "a2agw:$ImageTag" --build-arg "REGISTRY_RELEASE=$(git -C $Root log -1 --format=%ct)" -f docker/Dockerfile $Root --no-logs -o none
  az acr build -r $acr -t "a2agw-echo:$ImageTag" -f docker/echo-agent.Dockerfile $Root --no-logs -o none
  $gw = az acr repository show -n $acr --image "a2agw:$ImageTag" --query digest -o tsv
  $echo = az acr repository show -n $acr --image "a2agw-echo:$ImageTag" --query digest -o tsv
}
$hold = $null  # added later than the others (ADR 0007), so its app can be missing on its own
try { $hold = az containerapp show -g $ResourceGroup -n a2agw-payment-hold --query 'properties.template.containers[0].image' -o tsv 2>$null } catch { }
if ($hold -and -not $BuildImages) { $hold = ($hold -split '@')[1] }
else {
  az acr build -r $acr -t "a2agw-payment-hold:$ImageTag" -f docker/payment-hold.Dockerfile $Root --no-logs -o none
  $hold = az acr repository show -n $acr --image "a2agw-payment-hold:$ImageTag" --query digest -o tsv
}
Write-Host "a2agw@$gw`na2agw-echo@$echo`na2agw-payment-hold@$hold"
[string[]] $chatImage = @()
if (Select-String -Path (Join-Path $TfDir 'terraform.tfvars') -Pattern '^\s*chat_enabled\s*=\s*true' -Quiet) {
  $chat = $null  # optional app (ADR 0013), can be missing on its own
  try { $chat = az containerapp show -g $ResourceGroup -n a2agw-chat --query 'properties.template.containers[0].image' -o tsv 2>$null } catch { }
  if ($chat -and -not $BuildImages) { $chat = ($chat -split '@')[1] }
  else {
    az acr build -r $acr -t "a2agw-chat:$ImageTag" -f docker/chat-orchestrator.Dockerfile $Root --no-logs -o none
    $chat = az acr repository show -n $acr --image "a2agw-chat:$ImageTag" --query digest -o tsv
  }
  Write-Host "a2agw-chat@$chat"
  $chatImage = @("-var=chat_image=a2agw-chat@$chat")
}

[string[]] $modelImage = @()
if (Select-String -Path (Join-Path $TfDir 'terraform.tfvars') -Pattern '^\s*model_gateway_enabled\s*=\s*true' -Quiet) {
  $models = $null  # optional app (ADR 0018), can be missing on its own
  try { $models = az containerapp show -g $ResourceGroup -n a2agw-models --query 'properties.template.containers[0].image' -o tsv 2>$null } catch { }
  if ($models -and -not $BuildImages) { $models = ($models -split '@')[1] }
  else {
    az acr build -r $acr -t "a2agw-model:$ImageTag" --build-arg "REGISTRY_RELEASE=$(git -C $Root log -1 --format=%ct)" -f docker/model-gateway.Dockerfile $Root --no-logs -o none
    $models = az acr repository show -n $acr --image "a2agw-model:$ImageTag" --query digest -o tsv
  }
  Write-Host "a2agw-model@$models"
  $modelImage = @("-var=model_gateway_image=a2agw-model@$models")
  $exists = $null
  try { $exists = az containerapp show -g $ResourceGroup -n a2agw-models --query name -o tsv 2>$null } catch { }
  if (-not $exists) {  # its first start needs the role and the tables, so the job runs before the app exists
    [string[]] $images = @("-var=gateway_image=a2agw@$gw", "-var=echo_image=a2agw-echo@$echo", "-var=payment_hold_image=a2agw-payment-hold@$hold") + $chatImage + $modelImage
    terraform "-chdir=$TfDir" apply '-input=false' @approve @images '-target=azurerm_container_app_job.models_db'
    $run = az containerapp job start -g $ResourceGroup -n caj-a2agw-models-db --query name -o tsv
    foreach ($i in 1..60) {
      $status = az containerapp job execution show -g $ResourceGroup -n caj-a2agw-models-db --job-execution-name $run --query properties.status -o tsv
      if ($status -in 'Succeeded', 'Failed', 'Stopped', 'Degraded') { break }
      Start-Sleep -Seconds 5
    }
    if ($status -ne 'Succeeded') { throw "model gateway database: $status" }
  }
}

Write-Host '== 4/4 infrastructure and apps'
terraform "-chdir=$TfDir" apply '-input=false' @approve "-var=gateway_image=a2agw@$gw" "-var=echo_image=a2agw-echo@$echo" "-var=payment_hold_image=a2agw-payment-hold@$hold" @chatImage @modelImage
$url = terraform "-chdir=$TfDir" output -raw gateway_url
Wait-GatewayReady $url
Write-Host "gateway: $url  (A2AGW_DEPLOYED_URL for tests/test_deployed.py)"
if ($chatImage) { Write-Host "chat: $(terraform "-chdir=$TfDir" output -raw chat_url)  (docs/chat-orchestrator.md)" }
