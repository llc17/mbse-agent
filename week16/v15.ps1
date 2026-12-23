$__prevOutEnc = $null
try {
    $__prevOutEnc = [Console]::OutputEncoding
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$__exitCode = 0
try {
    $__py = Get-Command python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1
    if (-not $__py -and (Test-Path 'D:\tools\python\python.exe')) {
        $__py = 'D:\tools\python\python.exe'
    }
    if (-not $__py) {
        Write-Error "未找到可用的 python 可执行文件。"
        exit 1
    }
    & $__py -X utf8 -B (Join-Path $PSScriptRoot 'v15.py') @args
    $__exitCode = $LASTEXITCODE
} finally {
    if ($null -ne $__prevOutEnc) {
        try {
            [Console]::OutputEncoding = $__prevOutEnc
        } catch {}
    }
}
exit $__exitCode
