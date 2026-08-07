$ErrorActionPreference = 'Stop'
$projectDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $projectDirectory

function Add-ExistingPath([string]$path) {
    if ((Test-Path -LiteralPath $path) -and ($env:Path -notlike "*$path*")) {
        $env:Path = "$path;$env:Path"
    }
}

Write-Host 'Oral Studio installer' -ForegroundColor Cyan
Write-Host "Project: $projectDirectory"
Write-Host ''

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    throw 'Windows Package Manager (winget) was not found. Install App Installer from the Microsoft Store, then run install.cmd again.'
}

if (-not (Get-Command py -ErrorAction SilentlyContinue) -and -not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host 'Python not found. Installing Python 3.12...' -ForegroundColor Yellow
    winget install --id Python.Python.3.12 --exact --accept-source-agreements --accept-package-agreements
}

if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
    Write-Host 'Node.js not found. Installing the current Node.js LTS...' -ForegroundColor Yellow
    winget install --id OpenJS.NodeJS.LTS --exact --accept-source-agreements --accept-package-agreements
}

# winget changes are not visible to the current PowerShell process immediately.
Add-ExistingPath 'C:\Program Files\nodejs'
Get-ChildItem "$env:LOCALAPPDATA\Programs\Python" -Directory -ErrorAction SilentlyContinue | ForEach-Object {
    Add-ExistingPath $_.FullName
}

$python = Get-Command py -ErrorAction SilentlyContinue
if ($python) {
    $pythonArgs = @('-3')
    $pythonExecutable = 'py'
} else {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $python) { throw 'Python installation was not found. Restart this terminal and run install.cmd again.' }
    $pythonArgs = @()
    $pythonExecutable = 'python'
}

$npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $npm) { throw 'Node.js/npm installation was not found. Restart this terminal and run install.cmd again.' }

$venvPython = Join-Path $projectDirectory '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host 'Creating the project Python environment...' -ForegroundColor Yellow
    & $pythonExecutable @pythonArgs -m venv (Join-Path $projectDirectory '.venv')
}

Write-Host 'Installing Python dependencies (including CUDA speech inference packages)...' -ForegroundColor Yellow
& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r (Join-Path $projectDirectory 'requirements.txt')

Write-Host 'Installing frontend dependencies...' -ForegroundColor Yellow
& $npm.Source ci

Write-Host 'Building the frontend to verify the installation...' -ForegroundColor Yellow
& $npm.Source run build

Write-Host ''
Write-Host 'Installation complete.' -ForegroundColor Green
Write-Host 'Run start-dev.cmd to launch the Vite frontend and FastAPI backend.'
Write-Host 'The large Whisper model is downloaded on first transcription and requires several GB of disk space.'
