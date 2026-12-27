; Nativarr Worker installer (Inno Setup 6). Built by .github/workflows/windows.yml:
;   iscc /DAppVersion=0.8.1 packaging\windows\installer.iss
; Installs for the current user only (no admin prompt) into %LOCALAPPDATA%\Programs\Nativarr Worker,
; so the worker keeps working whatever happens to the Downloads folder. Running a newer Setup upgrades
; in place. Settings and the log live in %APPDATA%\Nativarr Worker and survive upgrades; the uninstaller
; offers a checkbox to delete them too (silent uninstalls keep them unless given /DELETEDATA=1).
; The worker updates itself by running this Setup with /VERYSILENT /AUTOUPDATE=1, which starts it again after.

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
; After an automatic update (silent), start the worker again.
Filename: "{app}\{#AppExe}"; Flags: nowait; Check: IsAutoUpdate

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/IM ""{#AppExe}"" /F"; Flags: runhidden; RunOnceId: "StopWorker"

[Code]
var
  DeleteData: Boolean;

function IsAutoUpdate(): Boolean;
begin
  Result := ExpandConstant('{param:AUTOUPDATE|0}') = '1';
end;

function AskToDeleteData(): Integer;
{ 1 = delete, 0 = keep, -1 = cancel the uninstall }
var
  Form: TSetupForm;
  Text: TNewStaticText;
  Check: TNewCheckBox;
  OkButton, CancelButton: TNewButton;
begin
  Result := 0;
#if VER >= 0x06060000
  Form := CreateCustomForm(ScaleX(420), ScaleY(150), False, False);
#else
  Form := CreateCustomForm();
  Form.ClientWidth := ScaleX(420);
  Form.ClientHeight := ScaleY(150);
#endif
  try
    Form.Caption := 'Uninstall {#AppName}';
    Text := TNewStaticText.Create(Form);
    Text.Parent := Form;
    Text.Left := ScaleX(16);
    Text.Top := ScaleY(16);
    Text.Width := Form.ClientWidth - ScaleX(32);
    Text.WordWrap := True;
    Text.Caption := '{#AppName} will be removed from this computer.';
    Check := TNewCheckBox.Create(Form);
    Check.Parent := Form;
    Check.Left := ScaleX(16);
    Check.Top := ScaleY(48);
    Check.Width := Form.ClientWidth - ScaleX(32);
    Check.Height := ScaleY(36);
    Check.Caption := 'Also delete my settings, logs and temporary files' + #13#10 +
                     '(leave unticked to keep them for a reinstall)';
    Check.Checked := False;
    OkButton := TNewButton.Create(Form);
    OkButton.Parent := Form;
    OkButton.Caption := 'Uninstall';
    OkButton.Width := ScaleX(90);
    OkButton.Height := ScaleY(26);
    OkButton.Left := Form.ClientWidth - ScaleX(16 + 90 + 8 + 90);
    OkButton.Top := Form.ClientHeight - ScaleY(16 + 26);
    OkButton.ModalResult := mrOk;
    OkButton.Default := True;
    CancelButton := TNewButton.Create(Form);
    CancelButton.Parent := Form;
    CancelButton.Caption := 'Cancel';
    CancelButton.Width := ScaleX(90);
    CancelButton.Height := ScaleY(26);
    CancelButton.Left := Form.ClientWidth - ScaleX(16 + 90);
    CancelButton.Top := OkButton.Top;
    CancelButton.ModalResult := mrCancel;
    CancelButton.Cancel := True;
    if Form.ShowModal() = mrOk then
    begin
      if Check.Checked then
        Result := 1;
    end
    else
      Result := -1;
  finally
    Form.Free();
  end;
end;

function InitializeUninstall(): Boolean;
var
  Answer: Integer;
begin
  Result := True;
  DeleteData := ExpandConstant('{param:DELETEDATA|0}') = '1';
  if UninstallSilent() then
    Exit;
  try
    Answer := AskToDeleteData();
  except
    { If the custom window can't be shown, ask with a plain message instead. }
    case MsgBox('Also delete your settings, logs and temporary files?' + #13#10#13#10 +
                'Yes: delete them.  No: keep them for a reinstall.', mbConfirmation, MB_YESNOCANCEL) of
      IDYES: Answer := 1;
      IDNO: Answer := 0;
    else
      Answer := -1;
    end;
  end;
  if Answer < 0 then
    Result := False
  else
    DeleteData := Answer = 1;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usPostUninstall) and DeleteData then
  begin
    DelTree(ExpandConstant('{userappdata}\{#AppName}'), True, True, True);
    DelTree(AddBackslash(GetEnv('TEMP')) + '{#AppName}', True, True, True);
  end;
end;
