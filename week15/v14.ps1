$__prevOutEnc = $null
try {
    $__prevOutEnc = [Console]::OutputEncoding
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$__exitCode = 0
try {
    & 'D:\tools\python\python.exe' -X utf8 -B (Join-Path $PSScriptRoot 'v14.py') @args
    $__exitCode = $LASTEXITCODE
} finally {
    if ($null -ne $__prevOutEnc) {
        try {
            [Console]::OutputEncoding = $__prevOutEnc
        } catch {}
    }
}
exit $__exitCode
