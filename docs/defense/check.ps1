# Read-only checks for the two existing Docker stacks on the demo laptop.
$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot '..\..')
try {
    docker compose ps db api collector
    if ($LASTEXITCODE) { throw 'Check Docker Desktop and the AIOps stack.' }
    docker compose -f compose.defense.yaml ps
    if ($LASTEXITCODE) { throw 'Check the defense stack.' }

    foreach ($port in 8000, 8016) {
        $api = "http://127.0.0.1:$port"
        $health = Invoke-RestMethod "$api/health" -TimeoutSec 10
        if ($health.status -ne 'healthy') { throw "API $port is unhealthy." }
        $incidents = Invoke-RestMethod "$api/incidents" -TimeoutSec 10
        Write-Output "API $port healthy. Incident list returned $($incidents.Count) entries."
    }

    $sentinel = Invoke-RestMethod 'http://127.0.0.1:8001/health' -TimeoutSec 5
    if ($sentinel.status -notin 'ok','healthy') { throw 'Sentinel health check failed.' }
    $sql = @"
SELECT CASE WHEN m.value=1 AND m.collected_at >= NOW() - INTERVAL '2 minutes'
            THEN 'OK' ELSE 'CHECK' END, m.collected_at
FROM metrics m JOIN services s ON s.id=m.service_id
WHERE s.name='sentinel' AND m.name='up' ORDER BY m.collected_at DESC LIMIT 1;
"@
    $sample = docker compose exec -T db psql -X -At -U aiops -d aiops -c $sql
    if ($LASTEXITCODE -or $sample -notlike 'OK|*') {
        throw "No fresh Sentinel up=1 sample. Check the collector or wait for its next scrape. $sample"
    }
    Write-Output "Sentinel health passed. Latest up=1 sample at $($sample.Split('|')[1])."

    $pipeline = Invoke-RestMethod 'http://127.0.0.1:8000/services/sentinel/pipeline-anomalies?limit=1' -TimeoutSec 10
    if ($pipeline.version -ne 'pipeline_robust_v3' -or !$pipeline.stages[0].comparison.mad.status -or
        !$pipeline.stages[0].comparison.calibrated_mad.status -or $pipeline.affects_incident -ne $false) {
        throw 'Check the pipeline advisory worker and its recorded stage assessments.'
    }
    $pipeline.history | Format-Table stage,observations,successful,needed_for_minimum,needed_for_calibration -AutoSize

    $expected = @('handler_exceptions_total','database_duration_seconds','','',
                  'handler_exceptions_total','database_duration_seconds','handler_cpu_seconds','','')
    $results = foreach ($id in 161..169) {
        $url = "http://127.0.0.1:8016/incidents/$id/diagnosis/shadow"
        $r = Invoke-RestMethod $url -TimeoutSec 20
        $cause = $expected[$id - 161]
        $status = if ($cause) { 'suggestion' } else { 'insufficient_evidence' }
        if ($r.incident_id -ne $id -or $r.mode -ne 'shadow' -or
            $r.affects_incident -ne $false -or $r.status -ne $status -or
            !$r.comparison -or [string]$r.comparison.hybrid -ne $cause) {
            throw "Unexpected result for incident $id. Inspect $url"
        }
        $apiUrl = "http://127.0.0.1:8016/incidents/$id/diagnosis?include_advisory=true"
        $advice = (Invoke-RestMethod $apiUrl -TimeoutSec 20).advisory
        $ml = if ($id -eq 162) { '' } else { $cause }
        if ($advice.mode -ne 'advisory' -or $advice.affects_incident -ne $false -or
            $advice.status -ne $status -or !$advice.evaluated_at -or
            [string]$advice.comparison.ml -ne $ml -or [string]$advice.comparison.hybrid -ne $cause) {
            throw "Unexpected recorded advisory for incident $id. Inspect $apiUrl"
        }
        [PSCustomObject]@{Incident=$id; Decision=$advice.status; ML=$advice.comparison.ml; Hybrid=$advice.comparison.hybrid}
    }
    $results | Format-Table -AutoSize
    Write-Output 'Rehearsal passed. Show 166 and 168 using the replay or port 8016.'
} finally {
    Pop-Location
}
