<#
    The second signal: connector parity.

        powershell -ExecutionPolicy Bypass -File scripts\parity.ps1

    Starts two independent ERPs, runs the identical eight-task suite through the
    REST connector against one and through a real Chromium browser against the
    other, then diffs the two final states.

    Two ERPs, not one: running both paths against a single target would grade
    the second run against state the first one created.

    The claim this tests is the architectural one. A large share of enterprise
    configuration has no usable API, so the runtime must not care which access
    path a system offers -- and the way to show that is an identical final state,
    not a diagram.

    Needs playwright:
        python -m pip install playwright
        python -m playwright install chromium
#>

[CmdletBinding()]
param(
    [int]$PortApi = 8101,
    [int]$PortUi = 8102,
    [switch]$Headed
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'

$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$root = Join-Path $repo '.runs\parity'
if (Test-Path $root) { Remove-Item -Recurse -Force $root -Confirm:$false }
New-Item -ItemType Directory -Force -Path $root | Out-Null

function Write-Banner([string]$Text) {
    Write-Host ''
    Write-Host ('=' * 74) -ForegroundColor DarkGray
    Write-Host "  $Text" -ForegroundColor Cyan
    Write-Host ('=' * 74) -ForegroundColor DarkGray
}

function Start-Erp([int]$Port, [string]$Label) {
    $dataDir = Join-Path $root "$Label\erp"
    New-Item -ItemType Directory -Force -Path $dataDir | Out-Null

    # Set the data dir here so the child inherits it. Start-Process -Environment
    # is PowerShell 7+, and this has to run on the 5.1 that ships with Windows.
    $env:MOCKERP_DATA_DIR = $dataDir
    $proc = Start-Process -FilePath 'python' `
        -ArgumentList @('-m', 'uvicorn', 'mockerp.app:app', '--host', '127.0.0.1',
                        '--port', "$Port", '--log-level', 'error') `
        -WorkingDirectory $repo -PassThru -NoNewWindow

    $url = "http://127.0.0.1:$Port"
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        if ($proc.HasExited) { throw "$Label ERP exited with $($proc.ExitCode)" }
        try {
            Invoke-RestMethod -Uri "$url/describe" -TimeoutSec 1 | Out-Null
            Write-Host "  $Label ERP on $url (pid $($proc.Id))" -ForegroundColor Green
            return @{ Proc = $proc; Url = $url; Label = $Label }
        } catch { Start-Sleep -Milliseconds 200 }
    }
    throw "$Label ERP did not come up on $url"
}

Write-Banner 'Starting two independent ERPs'
$erpApi = Start-Erp -Port $PortApi -Label 'api'
$erpUi = $null

try {
    $erpUi = Start-Erp -Port $PortUi -Label 'ui'

    $env:HARNESS_RUNS_DIR = $root

    Write-Banner '1/3  The suite through the REST connector'
    & python -m harness.cli run --run-id parity-api --connector api --url $erpApi.Url
    if ($LASTEXITCODE -ne 0) { throw 'the REST run did not pass' }

    Write-Banner '2/3  The same suite through a real Chromium browser'
    $uiArgs = @('-m', 'harness.cli', 'run', '--run-id', 'parity-ui',
                '--connector', 'ui', '--url', $erpUi.Url)
    if ($Headed) { $uiArgs += '--headed' }
    & python @uiArgs
    if ($LASTEXITCODE -ne 0) { throw 'the browser run did not pass' }

    Write-Banner '3/3  Diffing the two final states'
    $dumpApi = Join-Path $root 'state-api.json'
    $dumpUi = Join-Path $root 'state-ui.json'
    & python -m harness.cli dump --url $erpApi.Url | Set-Content -Path $dumpApi -Encoding utf8
    & python -m harness.cli dump --url $erpUi.Url  | Set-Content -Path $dumpUi  -Encoding utf8

    $diff = Compare-Object (Get-Content $dumpApi) (Get-Content $dumpUi)
    if ($diff) {
        Write-Host ''
        Write-Host '  FAIL: the two access paths produced different state.' -ForegroundColor Red
        $diff | Select-Object -First 40 | Format-Table -AutoSize | Out-String | Write-Host
        Write-Host "  full dumps: $dumpApi  /  $dumpUi" -ForegroundColor DarkGray
        exit 1
    }

    $lines = (Get-Content $dumpApi | Measure-Object -Line).Lines
    Write-Host ''
    Write-Host "  PASS: byte-identical state across $lines lines of ERP data." -ForegroundColor Green
    Write-Host '        REST and browser, same tasks, same result. The runtime' -ForegroundColor Green
    Write-Host '        was never told which connector it was handed.' -ForegroundColor Green
    Write-Host ''
    Write-Host '  Note the one honest difference, visible in the two scorecards:' -ForegroundColor DarkGray
    Write-Host '  the REST path lets the ERP absorb a duplicate submit, while the' -ForegroundColor DarkGray
    Write-Host '  browser path asks "did my last submit land?" first and never' -ForegroundColor DarkGray
    Write-Host '  sends one. Both are safe; only the mechanism differs.' -ForegroundColor DarkGray
    Write-Host ''
    Write-Host '  Enforced by tests, not just this script:' -ForegroundColor DarkGray
    Write-Host '    python -m pytest tests/test_parity.py -q' -ForegroundColor DarkGray
}
finally {
    foreach ($instance in @($erpApi, $erpUi)) {
        if ($instance -and -not $instance.Proc.HasExited) {
            Stop-Process -Id $instance.Proc.Id -Force -Confirm:$false
            Write-Host "  stopped the $($instance.Label) ERP" -ForegroundColor DarkGray
        }
    }
}
