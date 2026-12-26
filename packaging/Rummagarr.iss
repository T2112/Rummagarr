; Inno Setup script for Rummagarr.
; Build with scripts/build_windows.ps1, which passes /DMyAppVersion from VERSION.
;
; AppId stays the same as the Lidarr Soulseek installer so this setup upgrades
; that install in place. UsePreviousAppDir keeps the existing program folder.
; Installs that already live in {localappdata}\Programs\Lidarr Soulseek stay
; there. A new install uses DefaultDirName.
;
; AppMutex is LidarrSoulseekMutex for an interactive install, so an open 1.9.4
; window still has to be closed. A silent install does not use that mutex:
; /SUPPRESSMSGBOXES answers "Rummagarr is currently running" with Cancel and
; Setup exits with code 1. CloseApplications=force closes the open program
; instead. RestartApplications is off because the silent [Run] entry starts
; the new version once.

#ifndef MyAppVersion
#define MyAppVersion "1.11.0"
#endif

#define MyAppName "Rummagarr"
#define MyAppPublisher "T2112"
#define MyAppExeName "Rummagarr.exe"

[Setup]
AppId={{7C3E9A2B-5F14-4D8E-9A6C-2B1F0E4D8A77}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\Rummagarr
DefaultGroupName=Rummagarr
DisableProgramGroupPage=yes
OutputDir=..\dist
OutputBaseFilename=Rummagarr-Setup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=rummagarr.ico
PrivilegesRequired=lowest
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
UsePreviousAppDir=yes
AppMutex={code:GetAppMutex}
CloseApplications=force
RestartApplications=no
UninstallDisplayIcon={app}\{#MyAppExeName}
LicenseFile=..\LICENSE.txt
; Settings, state.sqlite3, and the log now live in {localappdata}\Rummagarr.
; The app copies them from {localappdata}\Lidarr Soulseek on first launch
; when the new folder has no config.toml yet.

[Tasks]
Name: startup; Description: "Start Rummagarr when I sign in to Windows"; Flags: unchecked
Name: firewall; Description: "Allow Rummagarr through Windows Firewall so Lidarr on another PC can connect"; Flags: unchecked

[InstallDelete]
Type: files; Name: "{app}\LidarrSoulseek.exe"
Type: files; Name: "{autoprograms}\Lidarr Soulseek.lnk"
Type: files; Name: "{userstartup}\Lidarr Soulseek.lnk"
Type: files; Name: "{userdesktop}\Lidarr Soulseek.lnk"

[Files]
Source: "..\dist\Rummagarr\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\open-firewall.ps1"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Rummagarr"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\Rummagarr"; Filename: "{app}\{#MyAppExeName}"
Name: "{userstartup}\Rummagarr"; Filename: "{app}\{#MyAppExeName}"; Tasks: startup

[Run]
; Interactive setup still offers the launch checkbox. A silent upgrade from the
; app (Update now) must start the new version on its own.
Filename: "{app}\{#MyAppExeName}"; Description: "Launch Rummagarr"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#MyAppExeName}"; Flags: nowait skipifnotsilent

[Code]
function SilentInstall: Boolean;
var
  Index: Integer;
  Flag: String;
begin
  { The running-app check expands AppMutex before the wizard opens, so this
    reads the command line. /SILENT and /VERYSILENT both count. }
  Result := False;
  for Index := 1 to ParamCount do
  begin
    Flag := Uppercase(ParamStr(Index));
    if (Flag = '/SILENT') or (Flag = '/VERYSILENT') then
    begin
      Result := True;
      Exit;
    end;
  end;
end;

function GetAppMutex(Param: String): String;
begin
  { Skip the running-app box during a silent install. That box defaults to
    Cancel when message boxes are suppressed, and Setup then exits 1.
    CloseApplications=force closes the program instead. }
  if SilentInstall then
    Result := ''
  else
    Result := 'LidarrSoulseekMutex';
end;

procedure InstallFirewallRule;
var
  ErrorCode: Integer;
  Script: String;
  Params: String;
begin
  Script := ExpandConstant('{app}\open-firewall.ps1');
  Params := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + Script + '" -BridgePort 8788';
  if SilentInstall then
  begin
    { silent-firewall: no message box. A non-zero exit is a failure and is
      not logged as finished. The script exits with the netsh code when a
      rule cannot be updated. An existing rule is left as it is. }
    if not ShellExec('', 'powershell.exe', Params, '', SW_HIDE, ewWaitUntilTerminated, ErrorCode) then
      Log('Firewall task: PowerShell did not start. Existing rules were left unchanged.')
    else if ErrorCode <> 0 then
      Log('Firewall task: failed with exit code ' + IntToStr(ErrorCode) + '. Existing rules were left unchanged.')
    else
      Log('Firewall task: finished without a message box.');
    Exit;
  end;
  if MsgBox('Windows will ask for approval to allow Rummagarr through the firewall so Lidarr on another PC can connect.', mbConfirmation, MB_YESNO) <> IDYES then
    Exit;
  if not ShellExec('runas', 'powershell.exe', '-NoProfile -ExecutionPolicy Bypass -File "' + Script + '" -BridgePort 8788', '', SW_SHOWNORMAL, ewWaitUntilTerminated, ErrorCode) then
    MsgBox('The firewall prompt did not open. Use Settings, Bridge, Allow in Windows Firewall after Rummagarr starts.', mbInformation, MB_OK);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep <> ssPostInstall then
    Exit;
  if not WizardIsTaskSelected('firewall') then
    Exit;
  InstallFirewallRule;
end;
