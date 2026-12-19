<#
.SYNOPSIS
  Remove A2A Gateway from the lab: everything in its own Terraform state (apps, identity,
  Key Vault, the a2agw database and its Entra admin on the shared server, Entra apps).
  MCP Gateway's platform and MiniBank stay. Image repositories in the shared registry are
  removed with -Images.
#>
param([switch] $AutoApprove, [switch] $Images)
. "$PSScriptRoot/lab-common.ps1"
[string[]] $approve = @(); if ($AutoApprove) { $approve = @('-auto-approve') }
Initialize-LabTerraform
$acr = terraform "-chdir=$TfDir" output -raw acr_name
$zero = 'sha256:' + ('0' * 64)
terraform "-chdir=$TfDir" destroy '-input=false' @approve "-var=gateway_image=a2agw@$zero" "-var=echo_image=a2agw-echo@$zero" "-var=payment_hold_image=a2agw-payment-hold@$zero"
if ($Images -and $acr) {
  foreach ($r in 'a2agw', 'a2agw-echo', 'a2agw-payment-hold') { az acr repository delete -n $acr --repository $r --yes -o none }
}
