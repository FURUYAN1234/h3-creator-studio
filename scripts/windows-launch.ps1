param([string]$Mode)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
# A caller using PowerShell 7 can pass its module path on to Windows PowerShell.
foreach ($module in @('Microsoft.PowerShell.Utility', 'Microsoft.PowerShell.Management')) {
    Import-Module (Join-Path $PSHOME "Modules/$module/$module.psd1")
}
$forward = @($args)
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$runtime = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'YUZU-Creator-Studio/WindowsRuntime'))
$venv = Join-Path $root '.venv'
$studioPython = Join-Path $venv 'Scripts/python.exe'
$requirements = Join-Path $root 'requirements.txt'

# SHA-256 values from the publishers' immutable GitHub release asset metadata.
$packages = @{
    uv = @{
        Url = 'https://github.com/astral-sh/uv/releases/download/0.13.13/uv-x86_64-pc-windows-msvc.zip'
        Sha256 = 'b656d0fee47bfac6d2656743c74131b248aaadcfa7359fa0b0c05b07d8ed576a'
        Files = @('uv.exe')
        Directory = ''
    }
    git = @{
        Url = 'https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/MinGit-2.56.1.2-64-bit.zip'
        Sha256 = 'e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28'
        Files = @('cmd/git.exe')
        Directory = ''
    }
    ffmpeg = @{
        Url = 'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip'
        Sha256 = 'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd'
        Files = @('bin/ffmpeg.exe', 'bin/ffprobe.exe')
        Directory = 'ffmpeg-9.1-essentials_build'
    }
}

function Prepend-Path([string]$Directory) {
    $env:PATH = $Directory + [IO.Path]::PathSeparator + $env:PATH
}

function Get-Application([string]$Name) {
    $command = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Path }
}

function Invoke-Checked([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Executable failed with exit code $LASTEXITCODE." }
}

function Test-InstalledPackage([string]$Directory, [string[]]$Files) {
    $record = Join-Path $Directory 'verified.json'
    if (-not (Test-Path -LiteralPath $record -PathType Leaf)) { return $false }
    try {
        $fileHashes = Get-Content -LiteralPath $record -Raw | ConvertFrom-Json
        foreach ($entry in $Files) {
            $file = Join-Path $Directory $entry
            $property = $fileHashes.PSObject.Properties[$entry]
            if (-not $property -or -not (Test-Path -LiteralPath $file -PathType Leaf) -or
                (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $property.Value) { return $false }
        }
        return $true
    } catch { return $false }
}

function Install-PinnedPackage([string]$Name) {
    $pin = $packages[$Name]
    $target = Join-Path $runtime ($Name + '-' + $pin.Sha256.Substring(0, 12))
    $primary = Join-Path $target $pin.Files[0]
    if (Test-InstalledPackage $target $pin.Files) { return $primary }

    $id = [Guid]::NewGuid().ToString('N')
    $archive = Join-Path $runtime ($id + '.zip')
    $staging = Join-Path $runtime ($id + '.pending')
    try {
        Write-Host "Downloading and verifying $Name ..."
        Invoke-WebRequest -Uri $pin.Url -OutFile $archive -UseBasicParsing -TimeoutSec 180
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $pin.Sha256) {
            throw "The $Name archive did not match the expected SHA-256."
        }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        # ExtractToDirectory checks entry containment. The ZIP itself is pinned before extraction.
        [IO.Compression.ZipFile]::ExtractToDirectory($archive, $staging)
        $content = if ($pin.Directory) { Join-Path $staging $pin.Directory } else { $staging }
        $fileHashes = [ordered]@{}
        foreach ($entry in $pin.Files) {
            $file = Join-Path $content $entry
            $fileHashes[$entry] = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash
        }
        $fileHashes | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $content 'verified.json') -Encoding ascii
        if (Test-Path -LiteralPath $target) {
            Move-Item -LiteralPath $target -Destination (Join-Path $runtime ($Name + '-' + $id + '.previous'))
        }
        Move-Item -LiteralPath $content -Destination $target
        return $primary
    } finally {
        if (Test-Path -LiteralPath $archive) { Remove-Item -LiteralPath $archive -Force }
        if (Test-Path -LiteralPath $staging) {
            $resolvedStage = (Resolve-Path -LiteralPath $staging).ProviderPath
            if (-not $resolvedStage.StartsWith($runtime + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'The temporary dependency directory is outside the launcher cache.'
            }
            Remove-Item -LiteralPath $resolvedStage -Recurse -Force
        }
    }
}

function Find-CompatiblePython([string]$Program, [string[]]$Prefix = @()) {
    if (-not $Program) { return }
    $ErrorActionPreference = 'Continue'
    $check = "import struct,sys; assert sys.implementation.name=='cpython' and sys.version_info[:2]==(3,12) and struct.calcsize('P')==8; print(sys.executable)"
    $found = & $Program @Prefix -I -c $check 2>$null | Select-Object -Last 1
    if ($LASTEXITCODE -eq 0 -and $found -and (Test-Path -LiteralPath $found -PathType Leaf)) { return $found }
}

function Confirm-StudioImports {
    if (-not (Test-Path -LiteralPath $studioPython -PathType Leaf)) { return $false }
    $ErrorActionPreference = 'Continue'
    & $studioPython -I -c 'import fastapi, uvicorn, httpx, psutil, PIL, python_multipart, huggingface_hub, py7zr, multivolumefile' *> $null
    return $LASTEXITCODE -eq 0
}

$held = $false
$mutex = $null
Push-Location -LiteralPath $root
try {
    # A simple script parameter keeps native options such as --port in $args.
    if ($Mode -notin @('Run', 'Setup')) { throw 'Expected launch mode Run or Setup.' }
    if ($env:PROCESSOR_ARCHITECTURE -ne 'AMD64' -and $env:PROCESSOR_ARCHITEW6432 -ne 'AMD64') {
        throw 'This Windows launcher requires x64 Windows.'
    }
    New-Item -ItemType Directory -Path $runtime -Force | Out-Null
    $mutex = New-Object Threading.Mutex($false, 'Local\YUZU-Creator-Studio-WindowsSetup')
    try { $held = $mutex.WaitOne(30000) } catch [Threading.AbandonedMutexException] { $held = $true }
    if (-not $held) { throw 'Studio setup is already running in another window.' }

    $git = Get-Application 'git.exe'
    if (-not $git) { Prepend-Path (Split-Path (Install-PinnedPackage 'git')) }
    if (-not (Get-Application 'ffmpeg.exe') -or -not (Get-Application 'ffprobe.exe')) {
        Prepend-Path (Split-Path (Install-PinnedPackage 'ffmpeg'))
    }
    $uv = Get-Application 'uv.exe'
    if (-not $uv) { $uv = Install-PinnedPackage 'uv'; Prepend-Path (Split-Path $uv) }

    $basePython = Find-CompatiblePython (Get-Application 'python.exe')
    if (-not $basePython) { $basePython = Find-CompatiblePython (Get-Application 'py.exe') @('-3.12') }
    if (-not $basePython) {
        $ErrorActionPreference = 'Continue'
        $candidate = & $uv --no-config python find --no-python-downloads --system 3.12 2>$null | Select-Object -Last 1
        $ErrorActionPreference = 'Stop'
        $basePython = Find-CompatiblePython $candidate
    }
    if (-not $basePython) {
        # Ship the trusted download catalog with the pinned uv release. Keep catalog
        # overrides and the managed installation isolated from the user's other uv projects.
        $uv = Install-PinnedPackage 'uv'
        Prepend-Path (Split-Path $uv)
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $runtime 'python'
        Remove-Item Env:UV_PYTHON_INSTALL_MIRROR,Env:UV_PYTHON_DOWNLOADS_JSON_URL,Env:UV_PYTHON_CPYTHON_BUILD -ErrorAction SilentlyContinue
        $env:UV_PYTHON_DOWNLOADS = 'manual'
        Write-Host 'Preparing the Python 3.12 runtime ...'
        Invoke-Checked $uv @('--no-config', 'python', 'install', '--no-bin', '3.12')
        $candidate = & $uv --no-config python find --managed-python --no-python-downloads --system 3.12 | Select-Object -Last 1
        $basePython = Find-CompatiblePython $candidate
        if (-not $basePython) { throw 'The managed Python 3.12 runtime did not pass its probe.' }
    }
    Prepend-Path (Split-Path $basePython)
    $env:UV_PYTHON_DOWNLOADS = 'never'

    $importsReady = Confirm-StudioImports
    if (-not $importsReady -and (Test-Path -LiteralPath $venv)) {
        $coreReady = $false
        if (Test-Path -LiteralPath $studioPython -PathType Leaf) {
            $ErrorActionPreference = 'Continue'
            & $studioPython -I -c 'import sys; assert sys.version_info >= (3, 11)' *> $null
            $coreReady = $LASTEXITCODE -eq 0
            $ErrorActionPreference = 'Stop'
        }
        if (-not $coreReady) {
            $entry = Get-Item -LiteralPath $venv -Force
            if (-not $entry.PSIsContainer -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'The invalid studio environment is linked or is not a directory.'
            }
            Move-Item -LiteralPath $venv -Destination (Join-Path $root ('.venv.incomplete-' + [Guid]::NewGuid().ToString('N')))
        }
    }
    if (-not (Test-Path -LiteralPath $studioPython -PathType Leaf)) {
        Write-Host 'Creating the studio environment ...'
        Invoke-Checked $uv @('venv', '--python', $basePython, $venv)
    }
    $receipt = Join-Path $venv 'studio-requirements.sha256'
    $digest = (Get-FileHash -LiteralPath $requirements -Algorithm SHA256).Hash
    if ($Mode -eq 'Setup' -or -not (Test-Path -LiteralPath $receipt -PathType Leaf) -or
        (Get-Content -LiteralPath $receipt -Raw).Trim() -ne $digest -or -not $importsReady) {
        Write-Host 'Installing studio dependencies ...'
        Invoke-Checked $uv @('pip', 'install', '--python', $studioPython, '-r', $requirements)
        if (-not (Confirm-StudioImports)) { throw 'The studio Python dependencies did not pass their import checks.' }
        Set-Content -LiteralPath $receipt -Value $digest -Encoding ascii
    }

    $setup = Join-Path $root 'scripts/setup.py'
    if ($Mode -eq 'Setup') {
        & $studioPython $setup --windows-launcher-manual @forward
        exit $LASTEXITCODE
    } elseif ('--help' -notin $forward -and '-h' -notin $forward) {
        $setupArguments = @($setup, '--windows-launcher')
        if ('--no-models' -in $forward) {
            $setupArguments += '--no-models'
            $forward = @($forward | Where-Object { $_ -ne '--no-models' })
            if (-not $forward.Count) { $forward = @('--open') }
        }
        Invoke-Checked $studioPython $setupArguments
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($held) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
    Pop-Location
}

if ($Mode -eq 'Run') {
    Push-Location -LiteralPath $root
    try {
        & $studioPython -m studio.main @forward
        exit $LASTEXITCODE
    } finally { Pop-Location }
}
