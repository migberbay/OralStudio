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

$driverDownloadUrl = 'https://www.nvidia.com/en-us/drivers/'
$nvidiaSmiPath = (Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue).Source
if (-not $nvidiaSmiPath) {
    $commonNvidiaSmi = Join-Path ${env:ProgramFiles} 'NVIDIA Corporation\NVSMI\nvidia-smi.exe'
    if (Test-Path -LiteralPath $commonNvidiaSmi) {
        $nvidiaSmiPath = $commonNvidiaSmi
    }
}
$cudaReady = $false
if ($nvidiaSmiPath) {
    & $nvidiaSmiPath --query-gpu=name,memory.total --format=csv,noheader,nounits *> $null
    $cudaReady = $LASTEXITCODE -eq 0
}
if (-not $cudaReady) {
    Write-Warning 'NVIDIA CUDA was not detected through nvidia-smi.'
    Write-Host 'GPU transcription requires a current NVIDIA driver. Download one here:' -ForegroundColor Yellow
    Write-Host "  $driverDownloadUrl" -ForegroundColor Cyan
    Write-Host 'Installation will continue; without a compatible NVIDIA driver, the app will use CPU transcription.'
}

$pythonInstallCandidates = @(
    (Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python*\python.exe" -File -ErrorAction SilentlyContinue),
    (Get-ChildItem "$env:ProgramFiles\Python*\python.exe" -File -ErrorAction SilentlyContinue),
    (Get-ChildItem "${env:ProgramFiles(x86)}\Python*\python.exe" -File -ErrorAction SilentlyContinue)
) | Where-Object { $_ }
$pythonLauncherWorks = $false
$pythonLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
if ($pythonLauncher) {
    & $pythonLauncher.Source -3 --version *> $null
    $pythonLauncherWorks = $LASTEXITCODE -eq 0
}

if ($pythonInstallCandidates.Count -eq 0 -and -not $pythonLauncherWorks) {
    Write-Host 'Python not found. Installing Python 3.12...' -ForegroundColor Yellow
    winget install --id Python.Python.3.12 --exact --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) { throw 'Python installation failed through winget.' }
}

if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
    Write-Host 'Node.js not found. Installing the current Node.js LTS...' -ForegroundColor Yellow
    winget install --id OpenJS.NodeJS.LTS --exact --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) { throw 'Node.js installation failed through winget.' }
}

# winget changes are not visible to the current PowerShell process immediately.
Add-ExistingPath 'C:\Program Files\nodejs'
Get-ChildItem "$env:LOCALAPPDATA\Programs\Python" -Directory -ErrorAction SilentlyContinue | ForEach-Object {
    Add-ExistingPath $_.FullName
}

$pythonExecutable = $null
$pythonArgs = @()

# Do not trust the WindowsApps Microsoft Store execution alias. Resolve the
# real interpreter installed by winget, even when this process has a stale PATH.
$pythonCandidates = @(
    (Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python*\python.exe" -File -ErrorAction SilentlyContinue),
    (Get-ChildItem "$env:ProgramFiles\Python*\python.exe" -File -ErrorAction SilentlyContinue),
    (Get-ChildItem "${env:ProgramFiles(x86)}\Python*\python.exe" -File -ErrorAction SilentlyContinue)
) | Where-Object { $_ } | Sort-Object FullName -Descending
if ($pythonCandidates.Count -gt 0) {
    $pythonExecutable = $pythonCandidates[0].FullName
} else {
    $pyCommand = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyCommand) {
        & $pyCommand.Source -3 --version *> $null
        if ($LASTEXITCODE -eq 0) {
            $pythonExecutable = $pyCommand.Source
            $pythonArgs = @('-3')
        }
    }
}
if (-not $pythonExecutable) {
    throw 'A usable Python installation was not found after winget completed. Restart Windows once so the installer can refresh PATH, then run install.cmd again.'
}

$npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $npm) { throw 'Node.js/npm installation was not found. Restart this terminal and run install.cmd again.' }

$venvPython = Join-Path $projectDirectory '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host 'Creating the project Python environment...' -ForegroundColor Yellow
    & $pythonExecutable @pythonArgs -m venv (Join-Path $projectDirectory '.venv')
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
        throw "Could not create the project Python environment using $pythonExecutable."
    }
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
