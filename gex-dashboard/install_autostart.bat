@echo off
rem Makes the GEX dashboard start by itself every time you log in (shortcut in your Startup folder, no admin needed).
rem Run uninstall_autostart.bat to undo.
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath(Startup)+\GEX Dashboard.lnk); $s.TargetPath=%~dp0start_dashboard.bat; $s.WorkingDirectory=%~dp0; $s.WindowStyle=7; $s.Save()"
echo Done. The dashboard will start when you log in.
pause
