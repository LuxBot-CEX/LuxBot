# LuxBot 1-Command Installer for Windows (PowerShell 5.1+ / PowerShell 7+)
# Usage: irm https://raw.githubusercontent.com/LuxBot-CEX/LuxBot/main/install.ps1 | iex

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$RepoZipUrl = if ($env:LUXBOT_ARCHIVE_URL) { $env:LUXBOT_ARCHIVE_URL } else { "https://github.com/LuxBot-CEX/LuxBot/archive/refs/heads/main.zip" }
$LuxHome = if ($env:LUXBOT_HOME) { $env:LUXBOT_HOME } else { Join-Path $HOME ".luxbot" }
$AppDir = Join-Path $LuxHome "app"
$BinDir = Join-Path $LuxHome "bin"

Write-Host ""
Write-Host "Installing LuxBot (Local CEX Futures Execution Client)..." -ForegroundColor Cyan

function Find-Python310 {
    $candidates = @("python", "py", "python3")
    $localPyRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $localPyRoot) {
        Get-ChildItem -Path $localPyRoot -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending |
            ForEach-Object {
                $exe = Join-Path $_.FullName "python.exe"
                if (Test-Path $exe) { $candidates += $exe }
            }
    }
    foreach ($cand in $candidates) {
        try {
            $cmd = Get-Command $cand -ErrorAction SilentlyContinue
            if (-not $cmd) { continue }
            if ($cmd.Source -like "*\WindowsApps\*") {
                # Skip Microsoft Store alias stub unless it resolves to a real interpreter
            }
            $out = & $cand -c "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $resolved = ($out | Select-Object -First 1).Trim()
                if ($resolved -and (Test-Path $resolved)) {
                    return $resolved
                }
            }
        } catch {
            continue
        }
    }
    return $null
}

$PyExe = Find-Python310
if (-not $PyExe) {
    Write-Host "ERROR: Python 3.10 or newer was not found on this machine." -ForegroundColor Red
    Write-Host "Install Python first with:  winget install -e --id Python.Python.3.12" -ForegroundColor Yellow
    Write-Host "Then re-run this installer." -ForegroundColor Yellow
    return
}

$PyVer = (& $PyExe -c "import platform; print(platform.python_version())").Trim()
Write-Host "  Python   : $PyExe (v$PyVer)"

$TmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("luxbot-install-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TmpRoot -Force | Out-Null
$ZipFile = Join-Path $TmpRoot "luxbot.zip"
$ExtractDir = Join-Path $TmpRoot "unz"

try {
    Write-Host "  Download : $RepoZipUrl"
    Invoke-WebRequest -Uri $RepoZipUrl -OutFile $ZipFile -UseBasicParsing

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipFile, $ExtractDir)

    $SrcRoot = Get-ChildItem -Path $ExtractDir -Directory | Select-Object -First 1
    if (-not $SrcRoot -or -not (Test-Path (Join-Path $SrcRoot.FullName "luxbot\__init__.py"))) {
        throw "Downloaded archive does not contain the luxbot package."
    }

    New-Item -ItemType Directory -Path $AppDir -Force | Out-Null
    New-Item -ItemType Directory -Path $BinDir -Force | Out-Null

    $TargetPkg = Join-Path $AppDir "luxbot"
    if (Test-Path $TargetPkg) {
        Remove-Item -Path $TargetPkg -Recurse -Force
    }
    Copy-Item -Path (Join-Path $SrcRoot.FullName "luxbot") -Destination $TargetPkg -Recurse -Force

    foreach ($meta in @("README.md", "LICENSE", "SECURITY.md", "pyproject.toml", "config.example.json")) {
        $srcMeta = Join-Path $SrcRoot.FullName $meta
        if (Test-Path $srcMeta) {
            Copy-Item -Path $srcMeta -Destination (Join-Path $AppDir $meta) -Force
        }
    }

    $CmdShim = Join-Path $BinDir "luxbot.cmd"
    $CmdContent = @(
        "@echo off",
        "setlocal",
        "set `"PYTHONUTF8=1`"",
        "set `"PYTHONIOENCODING=utf-8`"",
        "set `"PYTHONPATH=$AppDir`"",
        "`"$PyExe`" -m luxbot %*",
        "exit /b %ERRORLEVEL%"
    ) -join "`r`n"
    [System.IO.File]::WriteAllText($CmdShim, $CmdContent + "`r`n", [System.Text.Encoding]::ASCII)

    $PyPosix = $PyExe -replace "\\", "/"
    $AppPosix = $AppDir -replace "\\", "/"
    $ShShim = Join-Path $BinDir "luxbot"
    $ShContent = @(
        "#!/usr/bin/env sh",
        "export PYTHONUTF8=1",
        "export PYTHONIOENCODING=utf-8",
        "export PYTHONPATH=`"$AppPosix`"",
        "exec `"$PyPosix`" -m luxbot `"`$@`""
    ) -join "`n"
    [System.IO.File]::WriteAllText($ShShim, $ShContent + "`n", [System.Text.Encoding]::ASCII)

    # Prepend BinDir to current session PATH so `luxbot` resolves immediately ahead of any older shims
    $curParts = ($env:Path -split ";") | Where-Object { $_ -and ($_.TrimEnd("\") -ne $BinDir.TrimEnd("\")) }
    $env:Path = (@($BinDir) + $curParts) -join ";"

    if ($env:LUXBOT_NO_PATH -ne "1") {
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        $uParts = @()
        if ($userPath) {
            $uParts = ($userPath -split ";") | Where-Object { $_ -and ($_.TrimEnd("\") -ne $BinDir.TrimEnd("\")) }
        }
        $newUserPath = (@($BinDir) + $uParts) -join ";"
        if ($newUserPath -ne $userPath) {
            [Environment]::SetEnvironmentVariable("Path", $newUserPath, "User")
        }
    }

    $InstalledVer = (& $CmdShim --version).Trim()
    Write-Host ""
    Write-Host "=============================================================" -ForegroundColor Green
    Write-Host "  LuxBot installed successfully! ($InstalledVer)" -ForegroundColor Green
    Write-Host "  App Path : $AppDir"
    Write-Host "  Command  : luxbot"
    Write-Host "=============================================================" -ForegroundColor Green
    Write-Host "Type 'luxbot' to launch ('/' for commands, '/lang' for EN/VI)." -ForegroundColor Cyan
    Write-Host ""
} finally {
    if (Test-Path $TmpRoot) {
        Remove-Item -Path $TmpRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
