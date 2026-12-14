# Run PowerShell as Administrator.
# Opens the Soulseek listen ports and the Lidarr bridge port.
# An existing rule is updated in place. If this process cannot change the
# firewall, the rule is left as it is. Nothing is deleted first.
# The installed app keeps config.toml in %LOCALAPPDATA%\Rummagarr.
# A script install keeps it beside this file. Missing config uses
# 2234, 2235, and -BridgePort (default 8788).
param(
    [int]$BridgePort = 8788
)
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path

function Get-TomlInt([string]$text, [string]$key, [int]$default) {
    if ($text -match "(?m)^\s*$key\s*=\s*(\d+)") { return [int]$Matches[1] }
    return $default
}

function Get-BridgePort([string]$text, [int]$default) {
    if ($text -match '(?s)\[bridge\].*?(?m)^\s*port\s*=\s*(\d+)') { return [int]$Matches[1] }
    return $default
}

$configPath = Join-Path $env:LOCALAPPDATA "Rummagarr\config.toml"
if (-not (Test-Path $configPath)) {
    $configPath = Join-Path $Root "config.toml"
}

$listen = 2234
$obfs = 2235
if (Test-Path $configPath) {
    $toml = Get-Content $configPath -Raw
    $listen = Get-TomlInt $toml "listen_port" 2234
    $obfs = Get-TomlInt $toml "obfuscated_port" 2235
    $BridgePort = Get-BridgePort $toml $BridgePort
}

$script:updateFailed = 0

function Save-RuleResult([string]$Name, [int]$Code, [string]$OkText) {
    if ($Code -eq 0) {
        Write-Host $OkText
        return
    }
    Write-Host "Left firewall rule $Name unchanged"
    if ($script:updateFailed -eq 0) {
        $script:updateFailed = $Code
    }
}

function Update-PortRule([string]$Name, [int]$Port, [string]$OkText) {
    # set updates a rule that already exists and does not remove it.
    # add creates it when set finds nothing. If neither is allowed, the rule stays.
    netsh advfirewall firewall set rule name="$Name" new dir=in action=allow protocol=TCP localport=$Port > $null
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        netsh advfirewall firewall add rule name="$Name" dir=in action=allow protocol=TCP localport=$Port > $null
        $code = $LASTEXITCODE
    }
    Save-RuleResult $Name $code $OkText
}

foreach ($port in @($listen, $obfs)) {
    Update-PortRule "Rummagarr TCP $port" $port "Allowed inbound TCP $port"
}

$bridgeName = "Rummagarr Bridge $BridgePort"
Update-PortRule $bridgeName $BridgePort "Allowed inbound TCP $BridgePort for the Lidarr bridge"

$exe = Join-Path $Root "Rummagarr.exe"
if (Test-Path $exe) {
    netsh advfirewall firewall set rule name="Rummagarr" new dir=in action=allow program="$exe" enable=yes > $null
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        netsh advfirewall firewall add rule name="Rummagarr" dir=in action=allow program="$exe" enable=yes > $null
        $code = $LASTEXITCODE
    }
    Save-RuleResult "Rummagarr" $code "Allowed $exe"
}

Write-Host "If this PC is behind a router, also forward TCP $listen and $obfs to this machine."
Write-Host "Lidarr on another PC uses this PC's Tailscale address and bridge port $BridgePort."
if ($script:updateFailed -ne 0) {
    exit $script:updateFailed
}
exit 0
