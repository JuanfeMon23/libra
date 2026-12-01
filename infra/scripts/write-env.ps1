# Genera infra/.env con las contraseñas que falten (sin imprimirlas) y registra la de ying_telemetry
# en pgpass.conf como localhost:5442:ying_telemetry:ying_telemetry:<pw>. No toca otras líneas de pgpass.
$ErrorActionPreference = 'Stop'
$envPath = Join-Path (Split-Path $PSScriptRoot -Parent) '.env'
$pgpassPath = Join-Path $env:APPDATA 'postgresql\pgpass.conf'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function New-RandomPassword {
    $buffer = New-Object byte[] 24
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buffer)
    [Convert]::ToBase64String($buffer).Replace('+', 'A').Replace('/', 'B').TrimEnd('=')
}

$values = [ordered]@{ POSTGRES_PASSWORD = ''; YING_TELEMETRY_PASSWORD = '' }
if (Test-Path -LiteralPath $envPath) {
    foreach ($line in Get-Content -LiteralPath $envPath) {
        if ($line -match '^(POSTGRES_PASSWORD|YING_TELEMETRY_PASSWORD)=(.*)$') { $values[$Matches[1]] = $Matches[2] }
    }
}
foreach ($name in @($values.Keys)) {
    if ([string]::IsNullOrEmpty($values[$name])) { $values[$name] = New-RandomPassword }
}
$envText = ($values.Keys | ForEach-Object { "$_=$($values[$_])" }) -join "`n"
[System.IO.File]::WriteAllText($envPath, "$envText`n", $utf8NoBom)

# pgpass: añade o actualiza solo la línea del puerto 5442
$pgpassLine = "localhost:5442:ying_telemetry:ying_telemetry:$($values.YING_TELEMETRY_PASSWORD)"
$pgpassDirectory = Split-Path $pgpassPath -Parent
if (-not (Test-Path -LiteralPath $pgpassDirectory)) { New-Item -ItemType Directory -Path $pgpassDirectory | Out-Null }
$existingLines = @()
if (Test-Path -LiteralPath $pgpassPath) { $existingLines = @(Get-Content -LiteralPath $pgpassPath) }
$updatedLines = New-Object System.Collections.Generic.List[string]
$replaced = $false
foreach ($line in $existingLines) {
    if ($line -like 'localhost:5442:ying_telemetry:ying_telemetry:*') {
        if (-not $replaced) { $updatedLines.Add($pgpassLine); $replaced = $true }
    } else { $updatedLines.Add($line) }
}
if (-not $replaced) { $updatedLines.Add($pgpassLine) }
[System.IO.File]::WriteAllText($pgpassPath, (($updatedLines -join "`n") + "`n"), $utf8NoBom)

Write-Host "Escrito $envPath (POSTGRES_PASSWORD y YING_TELEMETRY_PASSWORD definidos)."
Write-Host 'pgpass.conf: línea localhost:5442:ying_telemetry:ying_telemetry:<pw> añadida o actualizada.'
