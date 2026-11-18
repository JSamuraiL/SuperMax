param([string]$Destination = '')
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
docker compose --profile tools run --rm backup
if ($LASTEXITCODE -ne 0) { throw 'Backup failed. No success assumed.' }
if ($Destination) {
    if (-not (Test-Path $Destination)) { throw 'External destination does not exist.' }
    Copy-Item backups/*.enc,backups/*.sha256 -Destination $Destination -Force
    Write-Host 'Encrypted backups copied to external destination.'
} else {
    Write-Warning 'Backup is only on this PC. Copy encrypted files and deletions.latest.enc to another device.'
}
