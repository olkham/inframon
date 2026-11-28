<#
.SYNOPSIS
    Run the InfraMonitor node agent natively on Windows, or install it as a startup task.

.DESCRIPTION
    Docker Desktop on Windows runs containers inside a Linux VM, so a containerized agent would
    report the VM's metrics instead of the host's. This script runs agent.py directly on the host:
    it creates a Python virtual environment next to agent.py, installs requirements, and starts
    the agent (foreground), or registers a Scheduled Task that starts it at boot as SYSTEM.

.EXAMPLE
    .\node-agent.ps1 -MqttHost 192.168.1.50
    Run in the foreground (Ctrl+C to stop).

.EXAMPLE
    .\node-agent.ps1 -MqttHost 192.168.1.50 -Install
    (Elevated) Install and start as a background Scheduled Task that runs at startup.

.EXAMPLE
    .\node-agent.ps1 -Uninstall
    (Elevated) Stop and remove the Scheduled Task.
#>
[CmdletBinding()]
param(
    [string]$MqttHost = $(if ($env:MQTT_HOST) { $env:MQTT_HOST } else { "localhost" }),
    [int]$MqttPort = $(if ($env:MQTT_PORT) { [int]$env:MQTT_PORT } else { 1883 }),
    [string]$MqttUsername = $env:MQTT_USERNAME,
    [string]$MqttPassword = $env:MQTT_PASSWORD,
    [string]$TopicPrefix = $(if ($env:MQTT_TOPIC_PREFIX) { $env:MQTT_TOPIC_PREFIX } else { "inframonitor" }),
    [string]$NodeName = $env:NODE_NAME,
    [int]$ReportInterval = $(if ($env:REPORT_INTERVAL) { [int]$env:REPORT_INTERVAL } else { 10 }),
    # Comma-separated drives/paths with optional labels, e.g. "C:\,D:\Data:Data". Empty = all fixed drives.
    [string]$StoragePaths = $env:STORAGE_PATHS,
    [string]$LogLevel = $(if ($env:LOG_LEVEL) { $env:LOG_LEVEL } else { "INFO" }),
    [switch]$Install,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$TaskName = "InfraMonitor Node Agent"
$AgentDir = Split-Path -Parent $PSScriptRoot
$AgentPy = Join-Path $AgentDir "agent.py"
$VenvDir = Join-Path $AgentDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

function Test-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $identity).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Assert-Admin([string]$Action) {
    if (-not (Test-Admin)) {
        throw "$Action requires an elevated PowerShell (Run as Administrator)."
    }
}

if ($Uninstall) {
    Assert-Admin "-Uninstall"
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
    } else {
        Write-Host "Scheduled task '$TaskName' is not installed."
    }
    return
}

# --- Python virtual environment -------------------------------------------------------------
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtual environment in $VenvDir ..."
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 -m venv $VenvDir
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python -m venv $VenvDir
    } else {
        throw "Python 3.10+ not found. Install it from https://www.python.org/downloads/windows/ and re-run."
    }
    if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
}

& $VenvPython -m pip install --quiet --disable-pip-version-check -r (Join-Path $AgentDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Failed to install node agent requirements." }

# --- Install as Scheduled Task ----------------------------------------------------------------
if ($Install) {
    Assert-Admin "-Install"

    $argList = @(
        "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`"",
        "-MqttHost", "`"$MqttHost`"",
        "-MqttPort", $MqttPort,
        "-TopicPrefix", "`"$TopicPrefix`"",
        "-ReportInterval", $ReportInterval,
        "-LogLevel", $LogLevel
    )
    if ($NodeName) { $argList += @("-NodeName", "`"$NodeName`"") }
    if ($StoragePaths) { $argList += @("-StoragePaths", "`"$StoragePaths`"") }
    if ($MqttUsername) { $argList += @("-MqttUsername", "`"$MqttUsername`"") }
    if ($MqttPassword) { $argList += @("-MqttPassword", "`"$MqttPassword`"") }

    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($argList -join " ") -WorkingDirectory $AgentDir
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew

    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Principal $principal -Settings $settings `
        -Description "Publishes host CPU/RAM/GPU/storage metrics to InfraMonitor over MQTT." | Out-Null
    Start-ScheduledTask -TaskName $TaskName

    Write-Host "Installed and started scheduled task '$TaskName' (MQTT $MqttHost`:$MqttPort)."
    Write-Host "Check status with: Get-ScheduledTask -TaskName '$TaskName' | Get-ScheduledTaskInfo"
    return
}

# --- Run in the foreground --------------------------------------------------------------------
$env:MQTT_HOST = $MqttHost
$env:MQTT_PORT = "$MqttPort"
$env:MQTT_USERNAME = $MqttUsername
$env:MQTT_PASSWORD = $MqttPassword
$env:MQTT_TOPIC_PREFIX = $TopicPrefix
$env:NODE_NAME = $NodeName
$env:REPORT_INTERVAL = "$ReportInterval"
$env:STORAGE_PATHS = $StoragePaths
$env:LOG_LEVEL = $LogLevel
$env:PYTHONUNBUFFERED = "1"

& $VenvPython -u $AgentPy
exit $LASTEXITCODE
