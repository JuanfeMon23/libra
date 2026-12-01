# Prueba de humo de la infraestructura de observabilidad: levanta, espera salud y verifica por API.
# Sale con código distinto de 0 si algo falla. Uso: powershell -File infra/scripts/smoke.ps1
$ErrorActionPreference = 'Stop'
$infraDir = Split-Path $PSScriptRoot -Parent
$composeFile = Join-Path $infraDir 'compose.yaml'
$grafanaUrl = 'http://127.0.0.1:3900'
$otlpTracesUrl = 'http://127.0.0.1:4318/v1/traces'
$expectedDatasourceUids = @('loki', 'prometheus', 'tempo', 'ying-harness')
$expectedDashboardUids = @('libra-apps-red', 'ying-harness', 'claude-code')
$failures = New-Object System.Collections.Generic.List[string]

$dockerBin = 'C:\Program Files\Docker\Docker\resources\bin'
if (-not (Get-Command docker -ErrorAction SilentlyContinue) -and (Test-Path $dockerBin)) { $env:PATH += ";$dockerBin" }

function Write-Check([string]$name, [bool]$passed, [string]$detail = '') {
    $label = if ($passed) { 'OK   ' } else { 'FALLA' }
    Write-Host "$label $name $detail"
    if (-not $passed) { $failures.Add($name) }
}

function Invoke-Grafana([string]$path) {
    Invoke-RestMethod -Uri "$grafanaUrl$path" -TimeoutSec 20
}

function New-HexId([int]$bytes) {
    $buffer = New-Object byte[] $bytes
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buffer)
    -join ($buffer | ForEach-Object { $_.ToString('x2') })
}

function New-TestSpan([string]$traceId, [hashtable]$extraAttributes) {
    $attributes = @(@{ key = 'keep'; value = @{ stringValue = 'ok' } })
    foreach ($attributeName in $extraAttributes.Keys) {
        $attributes += @{ key = $attributeName; value = @{ stringValue = $extraAttributes[$attributeName] } }
    }
    $startNanos = [int64]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) * 1000000
    @{ resourceSpans = @(@{
        resource = @{ attributes = @(@{ key = 'service.name'; value = @{ stringValue = 'libra-smoke' } }) }
        scopeSpans = @(@{ spans = @(@{
            traceId = $traceId; spanId = (New-HexId 8); name = 'GET /smoke'; kind = 2
            startTimeUnixNano = "$startNanos"; endTimeUnixNano = "$($startNanos + 40000000)"
            attributes = $attributes
        }) })
    }) } | ConvertTo-Json -Depth 10
}

function Wait-ServiceHealthy([string]$serviceName) {
    $containerId = (docker compose -f $composeFile ps -q $serviceName).Trim()
    $healthStatus = ''
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        $healthStatus = (docker inspect -f '{{.State.Health.Status}}' $containerId).Trim()
        if ($healthStatus -eq 'healthy') { break }
        Start-Sleep -Seconds 5
    }
    Write-Check "$serviceName healthy" ($healthStatus -eq 'healthy') "($healthStatus)"
    return ($healthStatus -eq 'healthy')
}

# 1. Levantar y esperar salud
if (-not (Test-Path (Join-Path $infraDir '.env'))) { & (Join-Path $PSScriptRoot 'write-env.ps1') }
docker compose -f $composeFile up -d | Out-Null
$harnessDbHealthy = Wait-ServiceHealthy 'harness-db'
$lgtmHealthy = Wait-ServiceHealthy 'lgtm'
if (-not ($harnessDbHealthy -and $lgtmHealthy)) { exit 1 }

# 1b. Esquema del harness y red compartida
$eventsTable = (docker compose -f $composeFile exec -T harness-db psql -U ying_telemetry -d ying_telemetry -tAc "SELECT to_regclass('public.events')").Trim()
Write-Check 'esquema presente (tabla events)' ($eventsTable -eq 'events')
$partitionCount = (docker compose -f $composeFile exec -T harness-db psql -U ying_telemetry -d ying_telemetry -tAc "SELECT count(*) FROM pg_inherits WHERE inhparent = 'events'::regclass").Trim()
Write-Check 'particiones mensuales creadas' ([int]$partitionCount -ge 1) "($partitionCount)"
$libraNetwork = (docker network inspect libra --format '{{range .Containers}}{{.Name}} {{end}}')
Write-Check 'red libra con lgtm y harness-db' ($libraNetwork -match 'lgtm' -and $libraNetwork -match 'harness-db') "($libraNetwork)"

# 2. Grafana
$grafanaHealth = Invoke-WebRequest -Uri "$grafanaUrl/api/health" -UseBasicParsing -TimeoutSec 20
Write-Check 'Grafana /api/health 200' ($grafanaHealth.StatusCode -eq 200)

# 3. Spans de prueba por OTLP HTTP: uno limpio y uno con datos sensibles
$cleanTraceId = New-HexId 16
$sensitiveTraceId = New-HexId 16
$sensitiveAttributes = @{ 'user.email' = 'paciente@example.com'; 'http.url' = 'http://svc/path?token=SECRETO123'; 'db.statement' = "SELECT * FROM t WHERE doc = 'ABC123' AND id = 42" }
foreach ($span in @(@{ id = $cleanTraceId; attrs = @{} }, @{ id = $sensitiveTraceId; attrs = $sensitiveAttributes })) {
    $null = Invoke-RestMethod -Uri $otlpTracesUrl -Method Post -ContentType 'application/json' -Body (New-TestSpan $span.id $span.attrs)
}
Write-Check 'OTLP HTTP 4318 acepta spans' $true

function Get-TempoTrace([string]$traceId) {
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        try { return (Invoke-WebRequest -Uri "$grafanaUrl/api/datasources/proxy/uid/tempo/api/traces/$traceId" -UseBasicParsing -TimeoutSec 20).Content }
        catch { Start-Sleep -Seconds 3 }
    }
    return $null
}
$cleanTrace = Get-TempoTrace $cleanTraceId
Write-Check 'traza limpia aparece en Tempo' ($null -ne $cleanTrace -and $cleanTrace -match 'GET /smoke')
$sensitiveTrace = Get-TempoTrace $sensitiveTraceId
Write-Check 'traza sensible aparece en Tempo' ($null -ne $sensitiveTrace)
if ($sensitiveTrace) {
    Write-Check 'user.email redactado' ($sensitiveTrace -notmatch 'user\.email' -and $sensitiveTrace -notmatch 'paciente@example')
    Write-Check 'query de http.url redactada' ($sensitiveTrace -notmatch 'SECRETO123')
    Write-Check 'literales de db.statement redactados' ($sensitiveTrace -notmatch 'ABC123' -and $sensitiveTrace -match 'doc = \?')
    Write-Check 'atributos no sensibles intactos' ($sensitiveTrace -match '"keep"')
}

# 4. Fuentes de datos y su salud
$datasources = @(Invoke-Grafana '/api/datasources')
$foundDatasourceUids = @($datasources | ForEach-Object { $_.uid } | Sort-Object)
Write-Check 'fuentes de datos = 4 esperadas' (($foundDatasourceUids -join ',') -eq ($expectedDatasourceUids -join ',')) "($($foundDatasourceUids -join ', '))"
foreach ($datasourceUid in $expectedDatasourceUids) {
    try {
        $datasourceHealth = Invoke-Grafana "/api/datasources/uid/$datasourceUid/health"
        Write-Check "fuente $datasourceUid responde a Test" ($datasourceHealth.status -eq 'OK') "($($datasourceHealth.message))"
    } catch {
        Write-Check "fuente $datasourceUid responde a Test" $false "($($_.Exception.Message))"
    }
}

# 5. Tableros
$dashboards = @(Invoke-Grafana '/api/search?type=dash-db')
$foundDashboardUids = @($dashboards | ForEach-Object { $_.uid })
foreach ($dashboardUid in $expectedDashboardUids) {
    Write-Check "tablero $dashboardUid provisionado" ($foundDashboardUids -contains $dashboardUid)
}

if ($failures.Count -gt 0) {
    Write-Host "`n$($failures.Count) comprobaciones fallaron."
    exit 1
}
Write-Host "`nTodo en verde."
exit 0
