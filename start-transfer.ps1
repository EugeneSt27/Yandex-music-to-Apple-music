$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python environment .venv is missing. See README.md.'
}

$dataDir = Join-Path $PSScriptRoot 'data'
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
$log = Join-Path $dataDir ('transfer-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '.log')
Start-Transcript -Path $log | Out-Null
try {
    Write-Host "Run log: $log"
    & $python -m music_transfer transfer-songs @args
    $result = $LASTEXITCODE
    Write-Host "Exit code: $result"
} finally {
    Stop-Transcript | Out-Null
}
exit $result
