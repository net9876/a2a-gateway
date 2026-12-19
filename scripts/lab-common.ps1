# Shared helpers for the lab-*.ps1 scripts (dot-sourced). Pattern from MCP Gateway.
# Needs: az (signed in), terraform, infra/terraform/envs/minibank-lab/backend.local.hcl and
# terraform.tfvars (both git-ignored; see the *.example files).
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$Root = Split-Path -Parent $PSScriptRoot
$TfDir = Join-Path $Root 'infra/terraform/envs/minibank-lab'

function Initialize-LabTerraform {
  terraform "-chdir=$TfDir" init '-backend-config=backend.local.hcl' '-input=false' | Out-Null
}

function Get-LabOutputs {
  $json = terraform "-chdir=$TfDir" output -json lab
  if (-not $json) { throw 'no lab outputs: is the lab deployed? run scripts/lab-deploy.ps1' }
  return $json | ConvertFrom-Json
}

# 256 random bits, base64url.
function New-RandomKey {
  $bytes = [byte[]]::new(32); [Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
  return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

# Sets a Key Vault secret through a temporary file, so the value is never on a command line.
function Set-VaultSecret([string] $Vault, [string] $Name, [string] $Value) {
  $tmp = New-TemporaryFile
  try {
    Set-Content -Path $tmp -Value $Value -NoNewline -Encoding utf8NoBOM
    az keyvault secret set --vault-name $Vault --name $Name --file $tmp --encoding utf-8 -o none
  } finally { Remove-Item $tmp -Force }
}

function Wait-GatewayReady([string] $Url, [int] $Seconds = 300) {
  $deadline = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $deadline) {
    try {
      if ((Invoke-WebRequest -Uri "$Url/readyz" -TimeoutSec 20 -SkipHttpErrorCheck).StatusCode -eq 200) {
        Write-Host "ready: $Url"
        return
      }
    } catch { }
    Start-Sleep -Seconds 10
  }
  throw "gateway not ready after $Seconds s: $Url"
}
