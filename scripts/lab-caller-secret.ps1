<#
.SYNOPSIS
  Lab only: a short-lived client secret for a lab caller app (a2agw-orchestrator-lab or
  a2agw-admin-lab), printed once. It never enters Terraform state or the repo: put it in
  the git-ignored .env (A2AGW_LAB_ORCHESTRATOR_SECRET / A2AGW_LAB_ADMIN_SECRET).
.EXAMPLE
  ./scripts/lab-caller-secret.ps1 -Caller orchestrator -Days 7
#>
param(
  [Parameter(Mandatory)] [ValidateSet('orchestrator', 'admin')] [string] $Caller,
  [int] $Days = 7
)
. "$PSScriptRoot/lab-common.ps1"
Initialize-LabTerraform
$lab = Get-LabOutputs
$id = if ($Caller -eq 'admin') { $lab.admin_client } else { $lab.orchestrator_client }
$end = (Get-Date).ToUniversalTime().AddDays($Days).ToString('yyyy-MM-ddTHH:mm:ssZ')
$secret = az ad app credential reset --id $id --append --display-name "a2agw-lab $(Get-Date -Format yyyyMMdd)" --end-date $end --query password -o tsv
if (-not $secret) { throw 'credential reset failed' }
Write-Host "Secret for a2agw-$Caller-lab (expires $end). Shown once:"
Write-Output $secret
