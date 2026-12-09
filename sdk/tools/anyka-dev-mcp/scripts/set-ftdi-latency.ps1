<#
.SYNOPSIS
  Set the FTDI USB-serial latency timer (default 16 ms) for a COM port.

.DESCRIPTION
  UART/YMODEM upgrades are stop-and-wait: every block costs one host<->board
  round trip, and the FTDI driver holds received bytes until its latency timer
  expires. At the 16 ms default a 128-byte block takes ~16.8 ms, so KERNEL
  950,976 B needs 124.9 s; at 1 ms with 1 KB YMODEM frames it takes 17.2 s.

  Windows resets the value when the device is re-enumerated (replug, driver
  reinstall, USB port change), so re-check it whenever transfers get slow:
  a 1 KB block over ~20 ms, or a 128 B block around 17 ms, means it is back at 16.

  Writes HKLM -> must run from an elevated PowerShell. The driver reads the
  value when the port is opened, so reopen the serial port afterwards with
  scripts\restart_mcp.py (stop/start + waits until the port and the raw-TCP
  relay :8771 are back up, instead of a bare `anyka-dev-mcp stop/start`).

.PARAMETER PortName
  COM port to configure, e.g. COM8. Optional when exactly one FTDI port exists.

.PARAMETER LatencyMs
  New latency timer in milliseconds. Default 1.

.PARAMETER DryRun
  Report the current value and what would change; write nothing.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File set-ftdi-latency.ps1 -PortName COM8

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File set-ftdi-latency.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$PortName,
    [ValidateRange(1, 255)][int]$LatencyMs = 1,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $DryRun) {
    throw 'Elevation required: this writes HKLM. Re-run from an elevated PowerShell (or add -DryRun).'
}

$ports = @(
    Get-CimInstance Win32_PnPEntity -ErrorAction SilentlyContinue |
        Where-Object { $_.PNPDeviceID -like 'FTDIBUS\*' -and $_.Name -match '\(COM\d+\)' } |
        ForEach-Object {
            [pscustomobject]@{
                PortName    = [regex]::Match($_.Name, '\((COM\d+)\)').Groups[1].Value
                PNPDeviceID = $_.PNPDeviceID
                Friendly    = $_.Name
            }
        }
)
if ($ports.Count -eq 0) {
    throw 'No FTDI USB serial port found (expected PNPDeviceID FTDIBUS\VID_0403+...).'
}
if ($PortName) {
    $target = $ports | Where-Object { $_.PortName -ieq $PortName }
    if (-not $target) {
        throw ("{0} is not an FTDI port. FTDI ports: {1}" -f $PortName, (($ports.PortName) -join ', '))
    }
} elseif ($ports.Count -eq 1) {
    $target = $ports[0]
} else {
    throw ("Multiple FTDI ports ({0}); re-run with -PortName <COMx>." -f (($ports.PortName) -join ', '))
}

$key = 'HKLM:\SYSTEM\CurrentControlSet\Enum\{0}\Device Parameters' -f $target.PNPDeviceID
if (-not (Test-Path $key)) {
    throw "Registry key not found: $key"
}

$before = (Get-ItemProperty -Path $key -Name LatencyTimer -ErrorAction SilentlyContinue).LatencyTimer
$beforeText = if ($null -eq $before) { 'unset (driver default 16)' } else { "$before ms" }

Write-Output ("{0}  {1}" -f $target.PortName, $target.Friendly)
Write-Output ("  key     : {0}" -f $key)
Write-Output ("  current : {0}" -f $beforeText)

if ($null -ne $before -and [int]$before -eq $LatencyMs) {
    Write-Output ("  already {0} ms - no change written" -f $LatencyMs)
    return
} elseif ($DryRun) {
    Write-Output ("  would set: {0} ms (DryRun)" -f $LatencyMs)
    return
} else {
    Set-ItemProperty -Path $key -Name LatencyTimer -Value $LatencyMs -Type DWord
    $after = (Get-ItemProperty -Path $key -Name LatencyTimer).LatencyTimer
    Write-Output ("  set     : {0} -> {1} ms" -f $beforeText, $after)
}

Write-Output ''
Write-Output 'The driver applies LatencyTimer when the port is opened, so reopen the serial'
Write-Output 'port with the skill restart script (it re-checks this value before starting,'
Write-Output 'so a single restart is enough):'
Write-Output ('  "{0}\.anyka-dev-mcp-venv\Scripts\python.exe" "{1}" --port {2}' -f
    $env:USERPROFILE, (Join-Path $PSScriptRoot 'restart_mcp.py'), $target.PortName)
