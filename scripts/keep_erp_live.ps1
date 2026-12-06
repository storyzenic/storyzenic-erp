<#
.SYNOPSIS
Keeps StoryZenic Digital ERP running continuously on http://localhost:5050 under Windows + WSL2 Docker (local dev only).
.PARAMETER ErpPath
Linux path of the repository inside WSL (for example /home/<user>/storyzenic-erp). Falls back to $env:STORYZENIC_ERP_PATH.
#>
param(
    [string]$Distro = "Ubuntu",
    [string]$ErpPath = $env:STORYZENIC_ERP_PATH
)

if (-not $ErpPath) {
    Write-Error "Pass -ErpPath or set STORYZENIC_ERP_PATH (Linux path of the repo inside WSL)."
    exit 1
}

Write-Host "[StoryZenic ERP] Starting Docker Compose services ($Distro)..." -ForegroundColor Yellow
$loop = 'docker compose up -d && while true; do curl -fsS http://127.0.0.1:5050/healthz >/dev/null 2>&1 || docker compose up -d; sleep 25; done'
wsl -d $Distro --cd $ErpPath -- bash -c $loop
