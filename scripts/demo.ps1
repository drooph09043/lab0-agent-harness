<#
    The 60-second demo, scripted so it is repeatable rather than a lucky take.

        powershell -ExecutionPolicy Bypass -File scripts\demo.ps1

    What it proves, in order:

      1. a clean run of 8 order-to-cash tasks, 16 configuration steps
      2. the same run hard-killed at the step that posts to the GL, in the
         window where the ERP has committed and the journal has not
      3. a resume that skips the 9 completed steps, re-issues only the
         interrupted one, and is deduped by the ERP
      4. the ERP's own audit log showing no duplicate GL posting

    The ERP runs as its own process throughout. Resuming into a target that
    restarted alongside the agent would prove nothing.
#>

[CmdletBinding()]
param(
    [int]$Port = 8099,
    [switch]$KeepState
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'

$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$url      = "http://127.0.0.1:$Port"
$demoDir  = Join-Path $repo '.runs\demo'
$erpDir   = Join-Path $demoDir 'erp'
$env:MOCKERP_DATA_DIR = $erpDir
$env:HARNESS_RUNS_DIR = $demoDir
$env:MOCKERP_URL      = $url

# Global step 10 is the create_order that posts 50,000 to the GL.
$CrashStep = 10
$runId = 'demo'

function Write-Banner([string]$Text) {
    Write-Host ''
    Write-Host ('=' * 74) -ForegroundColor DarkGray
    Write-Host "  $Text" -ForegroundColor Cyan
    Write-Host ('=' * 74) -ForegroundColor DarkGray
}

# Deliberately not a function that returns the exit code: a PowerShell function
# returns stdout and the return value as one collection, so the comparison would
# be made against the harness output rather than its exit status.
function Get-GlPostings {
    $response = Invoke-RestMethod -Uri "$url/entities/gl_postings" -TimeoutSec 10
    return @($response.rows)
}

# ---------------------------------------------------------------- the ERP

if (-not $KeepState -and (Test-Path $demoDir)) {
    Remove-Item -Recurse -Force $demoDir -Confirm:$false
}
New-Item -ItemType Directory -Force -Path $erpDir | Out-Null

Write-Banner 'Starting the mock ERP as a separate process'
$erp = Start-Process -FilePath 'python' `
    -ArgumentList @('-m', 'uvicorn', 'mockerp.app:app',
                    '--host', '127.0.0.1', '--port', "$Port",
                    '--log-level', 'error') `
    -WorkingDirectory $repo -PassThru -NoNewWindow

try {
    $deadline = (Get-Date).AddSeconds(30)
    $up = $false
    while ((Get-Date) -lt $deadline) {
        if ($erp.HasExited) { throw "the ERP exited with code $($erp.ExitCode)" }
        try {
            Invoke-RestMethod -Uri "$url/describe" -TimeoutSec 1 | Out-Null
            $up = $true
            break
        } catch {
            Start-Sleep -Milliseconds 200
        }
    }
    if (-not $up) { throw "the ERP did not come up on $url" }
    Write-Host "  ERP listening on $url (pid $($erp.Id))" -ForegroundColor Green

    # ------------------------------------------------------- 1. clean run

    Write-Banner '1/4  Clean run: 8 order-to-cash tasks, 16 configuration steps'
    & python -m harness.cli run --run-id "$runId-clean" --url $url
    if ($LASTEXITCODE -ne 0) {
        throw 'the clean run did not pass; stopping before the crash demo'
    }

    # ------------------------------------------------------- 2. hard kill

    Write-Banner "2/4  Same run, hard-killed at step $CrashStep (the GL posting)"
    Write-Host '  The kill is uncatchable: no finally blocks, no buffered flush.' -ForegroundColor DarkGray
    & python -m harness.cli run --run-id $runId --crash-at $CrashStep --url $url
    $crashCode = $LASTEXITCODE
    if ($crashCode -eq 0) { throw 'the harness was supposed to die, not finish' }
    Write-Host "  harness died with exit code $crashCode" -ForegroundColor Yellow

    $journal = Join-Path $demoDir "journal\$runId.jsonl"
    $lastRecord = (Get-Content $journal | Select-Object -Last 1 | ConvertFrom-Json)
    $postingsAfterCrash = Get-GlPostings

    Write-Host ''
    Write-Host '  The dangerous window, from both sides:' -ForegroundColor White
    Write-Host "    journal last record : $($lastRecord.kind) step=$($lastRecord.step) op=$($lastRecord.op)"
    Write-Host "    ERP already holds   : $($postingsAfterCrash.Count) GL posting(s) -> $(($postingsAfterCrash | ForEach-Object { "$($_.id)=$($_.amount)" }) -join ', ')"
    Write-Host '    the step was applied but never recorded as complete.' -ForegroundColor DarkGray

    # ---------------------------------------------------------- 3. resume

    Write-Banner '3/4  Resume: completed steps skipped, interrupted step re-issued'
    & python -m harness.cli resume --run-id $runId -v --url $url
    if ($LASTEXITCODE -ne 0) { throw 'the resume did not pass' }

    # ----------------------------------------------------------- 4. proof

    Write-Banner '4/4  Proof from the ERP audit log'
    & python -m harness.cli audit --url $url
    if ($LASTEXITCODE -ne 0) { throw 'could not read the audit log' }

    $final = Get-GlPostings
    $orderIds = @($final | ForEach-Object { $_.order_id })
    $distinct = @($orderIds | Select-Object -Unique)

    Write-Host ''
    Write-Host "  GL postings: $($final.Count)" -ForegroundColor White
    foreach ($posting in $final) {
        Write-Host "    $($posting.id)  order=$($posting.order_id)  amount=$($posting.amount)  period=$($posting.period)"
    }

    if ($orderIds.Count -ne $distinct.Count) {
        Write-Host ''
        Write-Host '  FAIL: an order carries more than one GL posting.' -ForegroundColor Red
        exit 1
    }

    Write-Host ''
    Write-Host '  PASS: the interrupted step was re-issued under its original' -ForegroundColor Green
    Write-Host '        idempotency key, deduped by the ERP, and no order ended' -ForegroundColor Green
    Write-Host '        up with a duplicate GL posting.' -ForegroundColor Green
    Write-Host ''
    Write-Host '  This guarantee is enforced by tests, not just this script:' -ForegroundColor DarkGray
    Write-Host '    python -m pytest tests/test_crash_resume.py -q' -ForegroundColor DarkGray
}
finally {
    if ($erp -and -not $erp.HasExited) {
        Stop-Process -Id $erp.Id -Force -Confirm:$false
        Write-Host ''
        Write-Host "  stopped the ERP (pid $($erp.Id))" -ForegroundColor DarkGray
    }
}
