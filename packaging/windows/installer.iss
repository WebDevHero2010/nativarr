; Nativarr Worker installer (Inno Setup 6). Built by .github/workflows/windows.yml:
;   iscc /DAppVersion=0.8.1 packaging\windows\installer.iss
; Installs for the current user only (no admin prompt) into %LOCALAPPDATA%\Programs\Nativarr Worker,
; so the worker keeps working whatever happens to the Downloads folder. Running a newer Setup upgrades
; in place. Settings and the log live in %APPDATA%\Nativarr Worker and survive upgrades and uninstalls.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppName "Nativarr Worker"
#define AppExe "Nativarr Worker.exe"

[Setup]
; Keep this AppId forever: it's how Windows recognises later versions as upgrades of this one.
AppId={{6A0F3C2E-5B8D-4E61-9D27-8C4B1F7E2A93}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Nativarr
AppPublisherURL=https://github.com/WebDevHero2010/nativarr
AppSupportURL=https://github.com/WebDevHero2010/nativarr#remote-workers
DefaultDirName={localappdata}\Programs\{#AppName}
DisableDirPage=auto
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\..\dist
OutputBaseFilename=Nativarr-Worker-Setup
SetupIconFile=..\..\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Close a running worker before replacing its files (it hands its job back to the NAS on the way out).
CloseApplications=force
RestartApplications=no

[Tasks]
Name: "startup"; Description: "Start {#AppName} when I sign in to Windows"
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[InstallDelete]
; Old program libraries from an earlier version; settings are elsewhere and untouched.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\..\dist\{#AppName}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#AppName}"; ValueData: """{app}\{#AppExe}"""; Flags: uninsdeletevalue; Tasks: startup

[Run]
Filename: "{app}\{#AppExe}"; Description: "Start {#AppName} now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/IM ""{#AppExe}"" /F"; Flags: runhidden; RunOnceId: "StopWorker"
