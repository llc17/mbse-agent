if ($env:V13_PYTHON) {
    $pyBin = $env:V13_PYTHON
} elseif (Test-Path (Join-Path $PSScriptRoot '.venv\Scripts\python.exe')) {
    $pyBin = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
} elseif (Test-Path (Join-Path $PSScriptRoot '..\week11\.venv\Scripts\python.exe')) {
    $pyBin = Join-Path $PSScriptRoot '..\week11\.venv\Scripts\python.exe'
} else {
    $pyBin = 'python'
}
$prevCliCmd = $env:V13_CLI_CMD
$env:V13_CLI_CMD = '.\v13.ps1'
try {
    & $pyBin -X utf8 -B (Join-Path $PSScriptRoot 'v13.py') @args
    $exitCode = $LASTEXITCODE
} finally {
    if ($null -eq $prevCliCmd) {
        Remove-Item Env:V13_CLI_CMD -ErrorAction SilentlyContinue
    } else {
        $env:V13_CLI_CMD = $prevCliCmd
    }
}
exit $exitCode
