# Puts a shortcut to start_dashboard.bat in your Windows Startup folder so the
# dashboard starts when you log in. No admin rights needed.
# To undo: delete "GEX Dashboard.lnk" from shell:startup.
$bat = Join-Path $PSScriptRoot 'start_dashboard.bat'
$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'GEX Dashboard.lnk'
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = $bat
$s.WorkingDirectory = $PSScriptRoot
$s.WindowStyle = 7   # minimized
$s.Save()
Write-Output "Created $lnk"
