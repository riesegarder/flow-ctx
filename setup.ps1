# One-time setup of the wanted-opb CLIs (tasks, dfiles, flow) on a Windows machine.
# Safe to re-run. Puts the MAIN checkout's tools/cli folders on the user PATH (so worktrees
# and branches all use the same copy), drops old C:\Tools copies of the same tools from PATH,
# and reports what is still missing. It never writes secrets.
#
#   powershell -ExecutionPolicy Bypass -File tools\cli\setup.ps1 [-DfilesHome <path>] [-FlowHome <path>]
#
# Data paths are per device: D:\opb\... when the machine has a D: drive, else %LOCALAPPDATA%\opb\...

param([string]$DfilesHome, [string]$FlowHome)

$dataRoot = if (Test-Path 'D:\') { 'D:\opb' } else { Join-Path $env:LOCALAPPDATA 'opb' }
if (-not $DfilesHome) { $DfilesHome = Join-Path $dataRoot 'discord-files' }
if (-not $FlowHome) { $FlowHome = Join-Path $dataRoot 'flow' }

$ErrorActionPreference = 'Stop'
$main = (git -C $PSScriptRoot worktree list --porcelain | Select-Object -First 1) -replace '^worktree ', ''
$cli = Join-Path ($main -replace '/', '\') 'tools\cli'
if (-not (Test-Path (Join-Path $cli 'tasks\tasks.py'))) {
    Write-Host "The main checkout ($main) has no tools\cli yet. Merge/pull the branch that adds it there, then re-run." -ForegroundColor Red
    exit 1
}

# PATH: our three tools + the third-party CLIs they call, old C:\Tools copies of ours removed
$want = @('tasks', 'dfiles', 'flow' | ForEach-Object { Join-Path $cli $_ })
$extra = @('C:\Tools\trello-cli', 'C:\Tools\DCE-CLI') | Where-Object { Test-Path $_ }
$old = @('C:\Tools\tasks', 'C:\Tools\dfiles', 'C:\Tools\flow')
$path = [Environment]::GetEnvironmentVariable('Path', 'User') -split ';' | Where-Object { $_ -and ($old -notcontains $_.TrimEnd('\')) }
foreach ($p in $want + $extra) { if ($path -notcontains $p) { $path += $p } }
[Environment]::SetEnvironmentVariable('Path', ($path -join ';'), 'User')
Write-Host "PATH ok: $($want -join ', ')" -ForegroundColor Green

if (-not [Environment]::GetEnvironmentVariable('DFILES_HOME', 'User')) {
    [Environment]::SetEnvironmentVariable('DFILES_HOME', $DfilesHome, 'User')
    Write-Host "DFILES_HOME set to $DfilesHome"
}
New-Item -ItemType Directory -Force ([Environment]::GetEnvironmentVariable('DFILES_HOME', 'User')) | Out-Null
if (-not [Environment]::GetEnvironmentVariable('FLOW_HOME', 'User')) {
    [Environment]::SetEnvironmentVariable('FLOW_HOME', $FlowHome, 'User')
    Write-Host "FLOW_HOME set to $FlowHome"
}
New-Item -ItemType Directory -Force ([Environment]::GetEnvironmentVariable('FLOW_HOME', 'User')) | Out-Null

# Report what's still missing
$todo = @()
foreach ($exe in 'python', 'git', 'rojo', 'stylua', 'trello', 'dce') {
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue) -and -not ($extra | Where-Object { Test-Path (Join-Path $_ "$exe.exe") })) { $todo += "install $exe (on PATH)" }
}
foreach ($v in 'TRELLO_API_KEY', 'TRELLO_TOKEN', 'TASKS_DISCORD_BOT_TOKEN') {
    if (-not [Environment]::GetEnvironmentVariable($v, 'User')) { $todo += "set user env var $v" }
}
if (-not (Test-Path (Join-Path $main '.tasks.json'))) { $todo += "copy .tasks.json to $main (fix its 'captures' path)" }
if (-not (Test-Path (Join-Path ([Environment]::GetEnvironmentVariable('DFILES_HOME', 'User')) 'config.json'))) { $todo += "copy dfiles config.json into DFILES_HOME, then: dfiles fetch" }
$flowCfg = Join-Path ([Environment]::GetEnvironmentVariable('FLOW_HOME', 'User')) 'config.json'
if (-not (Test-Path $flowCfg) -or -not ((Get-Content $flowCfg -Raw | ConvertFrom-Json).slots.PSObject.Properties.Name)) { $todo += "add this machine's own scratch places: flow slot s3 <placeId> (and add the id to servePlaceIds in default.project.json)" }

if ($todo) { Write-Host "`nStill to do:" -ForegroundColor Yellow; $todo | ForEach-Object { Write-Host "  - $_" } }
else { Write-Host "`nAll set." -ForegroundColor Green }
Write-Host "Open a NEW terminal so PATH/env changes apply."
