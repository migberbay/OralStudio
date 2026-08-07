$projectDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path

$frontendCommand = "Set-Location -LiteralPath '$projectDirectory'; `$env:Path = 'C:\Program Files\nodejs;' + `$env:Path; npm run dev"
$venvPython = Join-Path $projectDirectory '.venv\Scripts\python.exe'
$backendPython = if (Test-Path -LiteralPath $venvPython) { $venvPython } else { 'python' }
$backendCommand = "Set-Location -LiteralPath '$projectDirectory'; & '$backendPython' -m uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000"

$frontendProcess = Start-Process powershell.exe -PassThru -ArgumentList @(
    '-NoExit',
    '-NoProfile',
    '-Command',
    $frontendCommand
)

$backendProcess = Start-Process powershell.exe -PassThru -ArgumentList @(
    '-NoExit',
    '-NoProfile',
    '-Command',
    $backendCommand
)

Write-Host 'Started Vite and FastAPI in separate terminals.'
Write-Host 'Open https://<this-computer-LAN-IP>:5173 from another computer.'
Write-Host 'The first visit may show a certificate warning; continue once to trust this local development certificate.'
Write-Host 'Press Ctrl+C here, or close this launcher, to stop both servers.'

try {
    while (-not $frontendProcess.HasExited -and -not $backendProcess.HasExited) {
        Start-Sleep -Milliseconds 500
    }
}
finally {
    foreach ($process in @($frontendProcess, $backendProcess)) {
        if ($process -and -not $process.HasExited) {
            & taskkill.exe /PID $process.Id /T /F | Out-Null
        }
    }
}
