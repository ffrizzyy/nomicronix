# Copy the live paper ledger from this Windows machine to the VPS, then stop
# the local scheduler. Run from the repository root:
#
#   powershell -ExecutionPolicy Bypass -File deploy\copy-ledger.ps1 -HostName 203.0.113.10
#
# Safe to re-run: it checkpoints the WAL files before copying. If the copy
# fails, re-enable the local task with:
#   Enable-ScheduledTask -TaskName "Nomicronix paper cycle"

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$HostName,
    [string]$User = "root",
    [string]$KeyPath = "$env:USERPROFILE\.ssh\nomicronix_vps",
    [string]$RemoteDir = "/opt/nomicronix/app/data",
    [string]$TaskName = "Nomicronix paper cycle"
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$files = @("delivery.sqlite", "risk.sqlite", "market.sqlite", "deliveries.jsonl")
foreach ($file in $files) {
    if (-not (Test-Path (Join-Path "data" $file))) {
        throw "missing data\$file"
    }
}
if (-not (Test-Path $KeyPath)) {
    throw "missing SSH key: $KeyPath"
}

Write-Host "==> stopping the Windows task"
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Disable-ScheduledTask -TaskName $TaskName | Out-Null
    Start-Sleep -Seconds 3
    Write-Host "    stopped and disabled: $TaskName"
} else {
    Write-Host "    task not found; continuing"
}

Write-Host "==> checkpointing SQLite WAL files"
$python = Join-Path $repo ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = "python"
}
$checkpoint = @'
import sqlite3
for name in ("delivery", "risk", "market"):
    connection = sqlite3.connect(f"data/{name}.sqlite")
    connection.execute("pragma wal_checkpoint(TRUNCATE)")
    connection.close()
    print(f"    checkpointed {name}")
'@
& $python -c $checkpoint
if ($LASTEXITCODE -ne 0) {
    throw "checkpoint failed; the local task is disabled, re-enable it before retrying"
}

Write-Host "==> preparing $RemoteDir on ${User}@${HostName}"
& ssh -i $KeyPath -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 `
    "${User}@${HostName}" "install -d -o nomicronix -g nomicronix '$RemoteDir'"
if ($LASTEXITCODE -ne 0) {
    throw "could not create $RemoteDir"
}

Write-Host "==> copying the ledger"
foreach ($file in $files) {
    $source = "data/$file"
    & scp -i $KeyPath -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 `
        $source "${User}@${HostName}:$RemoteDir/$file"
    if ($LASTEXITCODE -ne 0) {
        throw "scp failed for $file"
    }
    Write-Host "    $file"
}

& ssh -i $KeyPath -o StrictHostKeyChecking=accept-new `
    "${User}@${HostName}" "chown -R nomicronix:nomicronix '$RemoteDir' && ls -lh '$RemoteDir'"
if ($LASTEXITCODE -ne 0) {
    throw "chown failed"
}

Write-Host ""
Write-Host "Ledger copied. On the VPS:"
Write-Host "  systemctl start nomicronix-paper.service"
Write-Host "  journalctl -u nomicronix-paper -n 80 --no-pager"
Write-Host "  systemctl enable --now nomicronix-paper.timer"
