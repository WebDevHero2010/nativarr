# The installer test (install, self-test, automatic update, uninstall, delete-data).
# Run by the Windows workflow in its own PowerShell with output to a file, so programs it leaves
# running can't hold the workflow step open. $PWD is the folder with Nativarr-Worker-Setup.exe.
$ErrorActionPreference = "Stop"
# Set-PSDebug -Trace 1 shows every line as it runs, for finding a hang
# Never Start-Process -Wait here: it also waits for anything the program leaves running (the worker
# Setup starts, the uninstaller's temp copy), with no time limit, and hung this step now and then.
function Wait-Done($p, $what) {
  "$(Get-Date -Format T) Waiting for: $what"
  if (-not $p.WaitForExit(300000)) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue; throw "$what didn't finish in 5 minutes" }
  $p.WaitForExit()  # fills in ExitCode
}
# The uninstaller finishes from a temporary copy of itself (_iu*.tmp), after unins000.exe has exited.
# A reinstall started before it's done gets its new files deleted.
# Inno Setup names the uninstaller unins000.exe, or unins001.exe if the last one's files were still there.
function Uninstaller { (Get-ChildItem "$app\unins*.exe" | Sort-Object LastWriteTime | Select-Object -Last 1).FullName }
function Wait-Uninstaller {
  for ($i = 0; $i -lt 120; $i++) {
    if (-not (Get-Process | Where-Object { $_.Name -match "^_iu|^unins" })) { return }
    Start-Sleep 1
  }
  throw "The uninstaller was still running after 2 minutes"
}
$p = Start-Process -FilePath ".\Nativarr-Worker-Setup.exe" -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/TASKS=startup", "/LOG=$PWD\install.log" -PassThru
Wait-Done $p "Install"
if ($p.ExitCode -ne 0) { Get-Content install.log -Tail 30; throw "Install failed: $($p.ExitCode)" }
$app = "$env:LOCALAPPDATA\Programs\Nativarr Worker"
foreach ($f in "Nativarr Worker.exe", "ffmpeg\ffmpeg.exe", "handbrake\HandBrakeCLI.exe") {
  if (-not (Test-Path "$app\$f")) { throw "Missing after install: $f" }
}
$run = (Get-ItemProperty "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run")."Nativarr Worker"
if ($run -notlike "*Programs\Nativarr Worker*") { throw "Startup entry wrong: $run" }
Get-Process "Nativarr Worker" -ErrorAction SilentlyContinue | Stop-Process -Force
$p = Start-Process -FilePath "$app\Nativarr Worker.exe" -ArgumentList "--self-test", "$PWD\installed-selftest.json" -PassThru
Wait-Done $p "The installed app's self-test"
if ($p.ExitCode -ne 0) { Get-Content installed-selftest.json; throw "Installed app self-test failed" }
# Automatic update: the worker runs the Setup silently with /AUTOUPDATE=1, and it must start again after.
Get-Process "Nativarr Worker" -ErrorAction SilentlyContinue | Stop-Process -Force
# -Wait would also wait for the worker Setup starts at the end, forever: wait for Setup itself only.
$p = Start-Process -FilePath ".\Nativarr-Worker-Setup.exe" -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/AUTOUPDATE=1", "/LOG=$PWD\update.log" -PassThru
if (-not $p.WaitForExit(300000)) { throw "Auto-update Setup didn't finish in 5 minutes" }
if ($p.ExitCode -ne 0) { Get-Content update.log -Tail 30; throw "Auto-update install failed: $($p.ExitCode)" }
$started = $false
for ($i = 0; $i -lt 30 -and -not $started; $i++) { Start-Sleep 1; $started = [bool](Get-Process "Nativarr Worker" -ErrorAction SilentlyContinue) }
if (-not $started) { Get-Content update.log -Tail 30; throw "The worker didn't start again after an automatic update" }
Get-Process "Nativarr Worker" -ErrorAction SilentlyContinue | Stop-Process -Force
"$(Get-Date -Format T) Auto-update restart OK"
# Settings survive a normal (silent) uninstall...
$data = "$env:APPDATA\Nativarr Worker"
New-Item -ItemType Directory -Force $data | Out-Null
Set-Content "$data\worker.json" '{"server": "http://nas:8484"}'
$p = Start-Process -FilePath (Uninstaller) -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES" -PassThru
Wait-Done $p "Uninstall"
Wait-Uninstaller
for ($i = 0; $i -lt 60 -and (Test-Path "$app\Nativarr Worker.exe"); $i++) { Start-Sleep 1 }  # it finishes from a temp copy
if (Test-Path "$app\Nativarr Worker.exe") { throw "Uninstall left the program behind" }
$run = (Get-ItemProperty "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -ErrorAction SilentlyContinue)."Nativarr Worker"
if ($run) { throw "Uninstall left the startup entry" }
if (-not (Test-Path "$data\worker.json")) { throw "A normal uninstall deleted the settings" }
# ...and go with the "delete my settings" choice (/DELETEDATA=1 when silent).
$p = Start-Process -FilePath ".\Nativarr-Worker-Setup.exe" -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=$PWD\reinstall.log" -PassThru
Wait-Done $p "Reinstall"
if ($p.ExitCode -ne 0 -or -not (Uninstaller)) {
  "Reinstall exit code: $($p.ExitCode)"
  Get-ChildItem $app -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name
  Get-Process | Where-Object { $_.Name -match "Nativarr|unins|_iu|Setup|\.tmp" } | Select-Object Id, Name, Path | Format-Table -AutoSize | Out-String
  Get-Content reinstall.log -Tail 40 -ErrorAction SilentlyContinue
  throw "Reinstall didn't put the program back"
}
Get-Process "Nativarr Worker" -ErrorAction SilentlyContinue | Stop-Process -Force
$p = Start-Process -FilePath (Uninstaller) -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/DELETEDATA=1" -PassThru
Wait-Done $p "Uninstall with delete-data"
Wait-Uninstaller
for ($i = 0; $i -lt 60 -and (Test-Path $data); $i++) { Start-Sleep 1 }
if (Test-Path $data) { throw "Uninstall with delete-data left the settings folder" }
"$(Get-Date -Format T) Installer OK"
