<#
.SYNOPSIS
    One-time setup so merges to main deploy Ignite Autopilot to Azure Container Apps and Google Cloud Run.

.DESCRIPTION
    Idempotent. Secret values travel through temporary files that are deleted right away; nothing is printed.
      1. Key Vault kvigniteautopilot: creates AUTOPILOT-ENGINE-TOKEN (random 256-bit) if missing.
      2. GitHub repo secrets ACR_USERNAME / ACR_PASSWORD (push to igniteapisiuacr).
      3. Google Secret Manager: copies the engine token and provider keys from Key Vault as autopilot-* secrets
         and lets the Cloud Run runtime service account read them.
      4. Google keyless deploy: Workload Identity Federation pool/provider limited to this repository, a deployer
         service account (Cloud Run admin, Artifact Registry writer, act as the runtime SA), and the GitHub repo
         variables GCP_WORKLOAD_IDENTITY_PROVIDER / GCP_SERVICE_ACCOUNT.

.EXAMPLE
    .\scripts\Setup-CloudDeploy.ps1
#>
[CmdletBinding()]
param(
    [string]$Repo = 'Razor2296/IgniteAutopilot',
    [string]$Vault = 'kvigniteautopilot',
    [string]$Acr = 'igniteapisiuacr',
    [string]$GcpProject = 'ignite-502301',
    [string]$RuntimeServiceAccount = '272154940677-compute@developer.gserviceaccount.com',
    [string]$DeployerName = 'github-autopilot-deployer',
    [string]$PoolId = 'github',
    [string]$ProviderId = 'github-autopilot'
)

$ErrorActionPreference = 'Stop'

function New-TempFile([string]$Content) {
    $path = Join-Path $env:TEMP ("autopilot-setup-" + [guid]::NewGuid().ToString('N'))
    [IO.File]::WriteAllText($path, $Content, (New-Object Text.UTF8Encoding $false))
    return $path
}

function Get-VaultSecret([string]$Name) {
    $value = az keyvault secret show --vault-name $Vault --name $Name --query value -o tsv 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return $value
}

Write-Host '1/4 Engine token in Key Vault' -ForegroundColor Cyan
if (-not (Get-VaultSecret 'AUTOPILOT-ENGINE-TOKEN')) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    $file = New-TempFile ([Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_'))
    try { az keyvault secret set --vault-name $Vault --name AUTOPILOT-ENGINE-TOKEN --file $file --encoding utf-8 -o none } finally { Remove-Item $file -Force }
    Write-Host '   created AUTOPILOT-ENGINE-TOKEN'
} else { Write-Host '   AUTOPILOT-ENGINE-TOKEN already exists' }

Write-Host '2/4 GitHub secrets for the Azure registry' -ForegroundColor Cyan
$creds = az acr credential show -n $Acr --query '{u:username,p:passwords[0].value}' -o json | ConvertFrom-Json
$file = New-TempFile ("ACR_USERNAME=$($creds.u)`nACR_PASSWORD=$($creds.p)`n")
try { gh secret set -f $file --repo $Repo } finally { Remove-Item $file -Force; $creds = $null }

Write-Host '3/4 Google Secret Manager (copied from Key Vault)' -ForegroundColor Cyan
$map = [ordered]@{
    'AUTOPILOT-ENGINE-TOKEN' = 'autopilot-engine-token'; 'ANTHROPIC-API-KEY' = 'autopilot-anthropic-api-key'
    'GEMINI-API-KEY' = 'autopilot-gemini-api-key'; 'AZURE-OPENAI-API-KEY' = 'autopilot-azure-openai-api-key'
    'AZURE-OPENAI-ENDPOINT' = 'autopilot-azure-openai-endpoint'; 'GROK-API-KEY' = 'autopilot-grok-api-key'
    'PERPLEXITY-API-KEY' = 'autopilot-perplexity-api-key'
    'DEEPSEEK-API-KEY' = 'autopilot-deepseek-api-key'; 'AUTOPILOT-DATABASE-URL' = 'autopilot-database-url'
    'IGNITE-API-KEY' = 'autopilot-ignite-api-key'; 'AUTOPILOT-SMTP-PASSWORD' = 'autopilot-smtp-password'
    'AUTOPILOT-APIM-IGNITE-KEY' = 'autopilot-apim-ignite-key'
}
foreach ($kv in $map.Keys) {
    $gcp = $map[$kv]
    $value = Get-VaultSecret $kv
    if (-not $value) { Write-Host "   skip $gcp ($kv not in Key Vault)"; continue }
    gcloud secrets describe $gcp --project $GcpProject 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { gcloud secrets create $gcp --project $GcpProject --replication-policy automatic --quiet | Out-Null }
    $file = New-TempFile $value.Trim()
    try { gcloud secrets versions add $gcp --project $GcpProject --data-file $file --quiet | Out-Null } finally { Remove-Item $file -Force; $value = $null }
    gcloud secrets add-iam-policy-binding $gcp --project $GcpProject --member "serviceAccount:$RuntimeServiceAccount" --role roles/secretmanager.secretAccessor --quiet | Out-Null
    Write-Host "   $gcp updated"
}

Write-Host '4/4 Google keyless deploy from GitHub (Workload Identity Federation)' -ForegroundColor Cyan
$number = gcloud projects describe $GcpProject --format 'value(projectNumber)'
$deployer = "$DeployerName@$GcpProject.iam.gserviceaccount.com"
gcloud iam service-accounts describe $deployer --project $GcpProject 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { gcloud iam service-accounts create $DeployerName --project $GcpProject --display-name 'GitHub deploy: Ignite Autopilot' --quiet | Out-Null }
foreach ($role in 'roles/run.admin', 'roles/artifactregistry.writer', 'roles/secretmanager.viewer') {
    gcloud projects add-iam-policy-binding $GcpProject --member "serviceAccount:$deployer" --role $role --condition None --quiet | Out-Null
}
gcloud iam service-accounts add-iam-policy-binding $RuntimeServiceAccount --project $GcpProject --member "serviceAccount:$deployer" --role roles/iam.serviceAccountUser --quiet | Out-Null
gcloud iam workload-identity-pools describe $PoolId --project $GcpProject --location global 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { gcloud iam workload-identity-pools create $PoolId --project $GcpProject --location global --display-name 'GitHub Actions' --quiet | Out-Null }
gcloud iam workload-identity-pools providers describe $ProviderId --project $GcpProject --location global --workload-identity-pool $PoolId 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    gcloud iam workload-identity-pools providers create-oidc $ProviderId --project $GcpProject --location global --workload-identity-pool $PoolId `
        --issuer-uri 'https://token.actions.githubusercontent.com' `
        --attribute-mapping 'google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref' `
        --attribute-condition "assertion.repository == '$Repo'" --quiet | Out-Null
}
$principal = "principalSet://iam.googleapis.com/projects/$number/locations/global/workloadIdentityPools/$PoolId/attribute.repository/$Repo"
gcloud iam service-accounts add-iam-policy-binding $deployer --project $GcpProject --role roles/iam.workloadIdentityUser --member $principal --quiet | Out-Null
gh variable set GCP_WORKLOAD_IDENTITY_PROVIDER --repo $Repo --body "projects/$number/locations/global/workloadIdentityPools/$PoolId/providers/$ProviderId"
gh variable set GCP_SERVICE_ACCOUNT --repo $Repo --body $deployer

Write-Host 'Listo: el próximo merge a main despliega en Azure Container Apps y en Google Cloud Run.' -ForegroundColor Green
