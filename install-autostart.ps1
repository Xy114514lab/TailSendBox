# Installs a Windows Startup shortcut that silently launches start-daemon.vbs.
$ErrorActionPreference = 'Stop'

$appDir   = $PSScriptRoot
$vbsPath  = Join-Path $appDir 'start-daemon.vbs'
$wscript  = Join-Path $env:WINDIR 'System32\wscript.exe'
$startup  = [Environment]::GetFolderPath('Startup')
$linkPath = Join-Path $startup 'TailSendBox.lnk'

if (-not (Test-Path -LiteralPath $vbsPath)) {
    throw "Launcher script not found: $vbsPath"
}
if (-not (Test-Path -LiteralPath $wscript)) {
    throw "wscript.exe not found: $wscript"
}
if (-not (Test-Path -LiteralPath $startup)) {
    New-Item -ItemType Directory -Path $startup -Force | Out-Null
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($linkPath)
$shortcut.TargetPath = $wscript
$shortcut.Arguments = '"' + $vbsPath + '"'
$shortcut.WorkingDirectory = $appDir
$shortcut.Description = 'TailSendBox background service'
$shortcut.WindowStyle = 7
try {
    $shortcut.IconLocation = "$env:WINDIR\System32\shell32.dll,42"
} catch {
    # Icon is optional.
}
$shortcut.Save()

Write-Host "Created startup shortcut: $linkPath"
Write-Host "Delete that shortcut anytime to disable autostart."
