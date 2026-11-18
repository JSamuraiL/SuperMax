$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Force -Path secrets,backups | Out-Null
function New-RandomSecret {
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return [Convert]::ToBase64String($bytes).Replace('+','-').Replace('/','_')
}
$values = @{
    'master_key' = (New-RandomSecret)
    'backup_key' = (New-RandomSecret)
    'db_admin_password' = (New-RandomSecret).TrimEnd('=')
    'db_bot_password' = (New-RandomSecret).TrimEnd('=')
    'db_worker_password' = (New-RandomSecret).TrimEnd('=')
    'bot_token' = 'PASTE_BOTFATHER_TOKEN_HERE'
}
$utf8 = New-Object System.Text.UTF8Encoding($false)
foreach ($name in $values.Keys) {
    $path = Join-Path (Get-Location) "secrets/$name.txt"
    if (-not (Test-Path $path)) { [IO.File]::WriteAllText($path, $values[$name], $utf8) }
}
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# Remove inherited permissions; keep the current Windows account and SYSTEM.
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls secrets /inheritance:r /grant:r "${account}:(OI)(CI)F" 'SYSTEM:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict secret folder permissions.' }
Write-Host 'Setup complete. Existing secrets were NOT overwritten.'
Write-Host 'Edit secrets/bot_token.txt in Notepad; paste the BotFather token, save and close.'
Write-Host 'Do not share the secrets folder. Store master_key and backup_key separately from backups.'
