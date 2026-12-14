#requires -Version 7.2
param(
    [Parameter(Mandatory)] [string] $DeviceProfile,
    [string] $SimHub = "${env:ProgramFiles(x86)}\SimHub",
    [int] [ValidateRange(1,65535)] $AppPort = 8765,
    [int] [ValidateRange(1,65535)] $SimHubPort = 8888
)
$ErrorActionPreference = 'Stop'
if (Get-Process SimHubWPF -ErrorAction SilentlyContinue) { throw 'Close SimHub before installing the DT5 profile.' }
$name = 'F1 25 Race Engineer'
$common = Join-Path $SimHub 'PluginsData\Common'
$devices = Join-Path $common 'Devices'
$indexPath = Join-Path $devices 'index.json'
$studioPath = Join-Path $common 'DashStudioSettings_2.json'
$profile = Get-Content -LiteralPath $DeviceProfile -Raw | ConvertFrom-Json -AsHashtable
if ($profile.CustomName -ne 'SIMDT DT5' -or $profile.DeviceTypeID -ne 'A0F5B5C2-0E56-45A5-A60E-7B22D25BDFCB') { throw 'Expected the SIMDT DT5 monitor profile.' }
$id = ([guid] $profile.InstanceId).ToString()
$profilePath = Join-Path $devices "$id\settings.json"
$index = Get-Content -LiteralPath $indexPath -Raw | ConvertFrom-Json -AsHashtable
if (Test-Path -LiteralPath $profilePath) {
    $profile = Get-Content -LiteralPath $profilePath -Raw | ConvertFrom-Json -AsHashtable
}
[void] [Reflection.Assembly]::LoadFrom((Join-Path $SimHub 'WoteverCommon.dll'))
Add-Type -AssemblyName System.Windows.Forms
if (-not ('DT5.DisplayContext' -as [type])) {
    Add-Type -Namespace DT5 -Name DisplayContext -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern System.IntPtr SetThreadDpiAwarenessContext(System.IntPtr context);
'@
}
$originalDpi = [DT5.DisplayContext]::SetThreadDpiAwarenessContext([intptr](-4))
try {
    $boundsByDevice = @{}
    foreach ($s in [System.Windows.Forms.Screen]::AllScreens) { $boundsByDevice[$s.DeviceName] = $s }
} finally {
    [void] [DT5.DisplayContext]::SetThreadDpiAwarenessContext($originalDpi)
}
$screens = @([WoteverCommon.MonitorExtendedInfos.MonitorHelper]::AttachedMonitors |
    Where-Object { $_.EdidFriendlyName -eq 'USBDISPLAY' -and !$_.IsPrimary -and $boundsByDevice[$_.DeviceName].Bounds.Width -eq 800 -and $boundsByDevice[$_.DeviceName].Bounds.Height -eq 480 })
if ($screens.Count -ne 1) { throw 'Expected one extended 800x480 USBDISPLAY monitor.' }
$screen = $screens[0]
$monitor = $profile.Settings.Dashboard.TargetMonitor.Monitor
foreach ($key in @($monitor.Keys)) {
    $value = $screen.$key
    if ($key -in 'Bounds','WorkingArea') {
        $value = $boundsByDevice[$screen.DeviceName].$key
        $value = '{0}, {1}, {2}, {3}' -f $value.X,$value.Y,$value.Width,$value.Height
    }
    $monitor[$key] = $value
}
$profile.Settings.Dashboard.Dashboard = $name
$profile.Settings.Dashboard.StartMode = 0
$profile.Settings.Dashboard.TargetLocationMode = 0
if ($id -notin $index.Instances.InstanceId) {
    $index.Instances = @($index.Instances) + @{InstanceId=$id; DeviceTypeName=$profile.DeviceTypeName}
}
$studio = Get-Content -LiteralPath $studioPath -Raw | ConvertFrom-Json -AsHashtable
if (!$studio.DashParameters.Contains($name)) { $studio.DashParameters[$name] = @{} }
$studio.DashParameters[$name].RenderMode = 2
$studio.DashParameters[$name].UseWebEngine = $true

$templateDir = Join-Path $SimHub "DashTemplates\$name"
$templatePath = Join-Path $templateDir "$name.djson"
$bridgePath = Join-Path $SimHub 'Web\f125-ddu.html'
$backup = Join-Path $env:LOCALAPPDATA ('F125Manager\DT5-backups\' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
[void] (New-Item -ItemType Directory -Force -Path $backup,$templateDir,(Split-Path $profilePath))
foreach ($file in $indexPath,$studioPath,$profilePath,$templatePath,$bridgePath) {
    if (Test-Path -LiteralPath $file) { Copy-Item -LiteralPath $file -Destination $backup }
}
function Write-Config([string] $path, [string] $content) {
    $temp = "$path.$PID.tmp"
    [IO.File]::WriteAllText($temp, $content)
    [IO.File]::Move($temp, $path, $true)
}
$template = (Get-Content -LiteralPath (Join-Path $PSScriptRoot "$name.djson") -Raw).Replace('127.0.0.1:8888', "127.0.0.1:$SimHubPort")
$bridge = (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'f125-ddu.html') -Raw).Replace('127.0.0.1:8765', "127.0.0.1:$AppPort")
Write-Config $templatePath $template
Write-Config $bridgePath $bridge
Write-Config $profilePath (ConvertTo-Json $profile -Depth 100 -Compress)
Write-Config $studioPath (ConvertTo-Json $studio -Depth 100)
Write-Config $indexPath (ConvertTo-Json $index -Depth 20)
Write-Output "$name -> $($screen.DeviceName) ($($monitor.Bounds)). Backup: $backup"
