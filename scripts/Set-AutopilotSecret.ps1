<#
.SYNOPSIS
    Store an Ignite Autopilot secret in Key Vault without exposing it in the chat, history or process list.

.DESCRIPTION
    Prompts for the value as a hidden string (or reads it from a file, e.g. the Apple MusicKit .p8),
    writes it to a temporary file readable only by you, calls `az keyvault secret set --file`, and
    deletes the temporary file. Restart the Autopilot engine afterwards so MCP servers pick it up.

.EXAMPLE
    .\scripts\Set-AutopilotSecret.ps1 -Name STEAM-API-KEY
    .\scripts\Set-AutopilotSecret.ps1 -Name APPLE-MUSIC-PRIVATE-KEY -FromFile "$HOME\Downloads\AuthKey_ABC123.p8"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet(
        'STEAM-API-KEY', 'AUTOPILOT-APPROVAL-OWNERS',
        'APPLE-MUSIC-TEAM-ID', 'APPLE-MUSIC-KEY-ID', 'APPLE-MUSIC-PRIVATE-KEY',
        'SPOTIFY-CLIENT-ID', 'AUTOPILOT-SMTP-PASSWORD',
        'KIMI-API-KEY', 'MSFT-API-KEY', 'ZHIPU-API-KEY', 'PERPLEXITY-API-KEY'
    )]
    [string]$Name,

    [string]$FromFile,

    [string]$Vault = 'kvigniteautopilot'
)

$ErrorActionPreference = 'Stop'

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw 'Azure CLI (az) no está instalado o no está en el PATH.'
}

$tmp = Join-Path $env:TEMP ("autopilot-secret-" + [guid]::NewGuid().ToString('N') + '.txt')
try {
    if ($FromFile) {
        if (-not (Test-Path -LiteralPath $FromFile -PathType Leaf)) { throw "No existe el archivo $FromFile" }
        Copy-Item -LiteralPath $FromFile -Destination $tmp
    }
    else {
        $secure = Read-Host -Prompt "Valor para $Name (no se mostrará)" -AsSecureString
        $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
        if ([string]::IsNullOrWhiteSpace($plain)) { throw 'El valor está vacío; no se guardó nada.' }
        [IO.File]::WriteAllText($tmp, $plain.Trim(), (New-Object Text.UTF8Encoding $false))
        $plain = $null
    }

    az keyvault secret set --vault-name $Vault --name $Name --file $tmp --encoding utf-8 --output none
    if ($LASTEXITCODE -ne 0) { throw "az keyvault secret set falló ($LASTEXITCODE)." }
    Write-Host "Guardado $Name en $Vault. Reinicia Autopilot para que los conectores lo usen." -ForegroundColor Green
}
finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
}
