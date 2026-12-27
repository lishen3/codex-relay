<#
.SYNOPSIS
    One-click installer for codex-relay (Windows Edition) + Antigravity autoloop skill.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\windows\install.ps1
#>
$ErrorActionPreference = "Stop"

Write-Host "=== codex-relay Windows Installer ===" -ForegroundColor Cyan

# 1. Verify Python 3.10+
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    throw "Python 3.10+ not found on PATH. Install Python from https://www.python.org/downloads/windows/ first."
}
$pyVer = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
Write-Host "[ok] Python $pyVer ($($pythonCmd.Source))" -ForegroundColor Green

# 2. Install codex-relay editable from repo root
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Push-Location $repoRoot
try {
    & python -m pip install --upgrade pip
    & python -m pip install -e ".[dev]"
} finally {
    Pop-Location
}

# 3. Verify codex-relay entrypoint
$relayExe = Get-Command codex-relay -ErrorAction SilentlyContinue
if ($relayExe) {
    $relayVer = & codex-relay --version
    Write-Host "[ok] Installed $relayVer ($($relayExe.Source))" -ForegroundColor Green
} else {
    Write-Host "[warn] codex-relay installed, but Python Scripts dir is not on PATH. You can invoke: python -m codex_relay.cli" -ForegroundColor Yellow
}

# 4. Install Antigravity global autoloop skill into %USERPROFILE%\.gemini\config\skills
$skillSrc = Join-Path $repoRoot "skills\codex-relay-autoloop\SKILL.md"
$skillDstDir = Join-Path $env:USERPROFILE ".gemini\config\skills\codex-relay-autoloop"
if (Test-Path $skillSrc) {
    New-Item -ItemType Directory -Force -Path $skillDstDir | Out-Null
    Copy-Item -Force $skillSrc (Join-Path $skillDstDir "SKILL.md")
    Write-Host "[ok] Installed Antigravity skill -> $skillDstDir\SKILL.md" -ForegroundColor Green
}

# 5. Check cua-driver.exe availability
$cuaExe = Get-Command cua-driver.exe -ErrorAction SilentlyContinue
if (-not $cuaExe) {
    $cuaExe = Get-Command cua-driver -ErrorAction SilentlyContinue
}
if ($cuaExe) {
    Write-Host "[ok] Found cua-driver -> $($cuaExe.Source)" -ForegroundColor Green
} else {
    Write-Host "[warn] cua-driver.exe not found on PATH. Install cua-driver for Windows before running codex-relay doctor." -ForegroundColor Yellow
}

# 6. Print ready-to-paste Windows MCP config snippet
Write-Host ""
Write-Host "Add this to %USERPROFILE%\.gemini\config\mcp_config.json:" -ForegroundColor Cyan
@"
{
  "mcpServers": {
    "codex-relay": {
      "command": "codex-relay",
      "args": ["--platform", "windows", "mcp"],
      "env": {
        "CODEX_RELAY_PLATFORM": "windows"
      }
    }
  }
}
"@ | Write-Host

Write-Host ""
Write-Host "Next step: open Codex Desktop on Windows (keep visible, not minimized) and run:" -ForegroundColor Cyan
Write-Host "  codex-relay --platform windows doctor" -ForegroundColor White
