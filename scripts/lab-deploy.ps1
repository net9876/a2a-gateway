<#
.SYNOPSIS
  Deploy (or redeploy) A2A Gateway to the shared MiniBank lab (M4, ADR 0006).
  1. creates A2A Gateway's Key Vault (shows the plan and asks, unless -AutoApprove)
  2. stores a delegation chain key in it if there is none (generated here, never in state)
  3. builds both images in the shared registry and reads their digests
  4. applies the rest with the images pinned by digest (NFR-SEC-001), and waits for ready
  Changes nothing of MCP Gateway or MiniBank except: a database and an Entra admin on the
  shared PostgreSQL server, and image repositories a2agw / a2agw-echo in the shared registry.
.EXAMPLE
  ./scripts/lab-deploy.ps1
#>
param(
  [string] $ImageTag = (git rev-parse --short=12 HEAD),
  [switch] $AutoApprove
)
. "$PSScriptRoot/lab-common.ps1"
[string[]] $approve = @(); if ($AutoApprove) { $approve = @('-auto-approve') }
Initialize-LabTerraform
# Placeholders for the targeted first step only; the image variables are not used there.
$zero = 'sha256:' + ('0' * 64)
[string[]] $noImages = @("-var=gateway_image=a2agw@$zero", "-var=echo_image=a2agw-echo@$zero")

Write-Host '== 1/4 Key Vault'
terraform "-chdir=$TfDir" apply '-input=false' @approve @noImages `
  '-target=azurerm_key_vault.this' '-target=azurerm_role_assignment.kv_deployer' `
  '-target=data.azurerm_container_registry.shared'  # so the acr_name output is saved
$vault = terraform "-chdir=$TfDir" output -raw key_vault_name

Write-Host '== 2/4 delegation chain key'
$has = az keyvault secret list --vault-name $vault --query "[?name=='chain-keys'] | length(@)" -o tsv
if ($has -eq '0') {
  $bytes = [byte[]]::new(32); [Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
  $key = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
  Set-VaultSecret $vault 'chain-keys' (ConvertTo-Json @($key) -Compress)
  Write-Host 'chain-keys stored (new key)'
} else { Write-Host 'chain-keys present (kept)' }

Write-Host "== 3/4 images ($ImageTag)"
$acr = terraform "-chdir=$TfDir" output -raw acr_name
az acr build -r $acr -t "a2agw:$ImageTag" -f docker/Dockerfile $Root --no-logs -o none
az acr build -r $acr -t "a2agw-echo:$ImageTag" -f docker/echo-agent.Dockerfile $Root --no-logs -o none
$gw = az acr repository show -n $acr --image "a2agw:$ImageTag" --query digest -o tsv
$echo = az acr repository show -n $acr --image "a2agw-echo:$ImageTag" --query digest -o tsv
Write-Host "a2agw@$gw`na2agw-echo@$echo"

Write-Host '== 4/4 infrastructure and apps'
terraform "-chdir=$TfDir" apply '-input=false' @approve "-var=gateway_image=a2agw@$gw" "-var=echo_image=a2agw-echo@$echo"
$url = terraform "-chdir=$TfDir" output -raw gateway_url
Wait-GatewayReady $url
Write-Host "gateway: $url  (A2AGW_DEPLOYED_URL for tests/test_deployed.py)"
