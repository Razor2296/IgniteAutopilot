; Ignite Autopilot — Windows installer (Inno Setup 6), same design as Ignite Chat's packaging\setup_installer.iss.
; Source : PyInstaller onedir folder passed as /DSourceDir (built in %TEMP% by packaging\build_installer.ps1)
; Output : release\IgniteAutopilot_Setup.exe (gitignored; CI publishes it to the rolling "installer-latest" pre-release)
;
; - Per-user install under %LOCALAPPDATA%\Programs\Ignite Autopilot (no admin)
; - User data stays in %LOCALAPPDATA%\IgniteAutopilot (threads, activity, logs, tokens) across reinstalls
; - Optional autostart: the engine (watchers, notifications) starts with Windows, windowless
; - No secrets ship: keys come from Key Vault through the signed-in Azure CLI

#ifndef SourceDir
  #define SourceDir "..\build\dist\Ignite Autopilot"
#endif
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define MyAppName "Ignite Autopilot"
#define MyAppPublisher "Ignite"
#define MyAppURL "https://github.com/Razor2296/IgniteAutopilot"
#define MyAppExeName "Ignite Autopilot.exe"
#define MyAppId "{{6E3B8F2A-4C1D-4E7B-9A55-2F1C0D7A9B31}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppVerName={#MyAppName} {#AppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputBaseFilename=IgniteAutopilot_Setup
SetupIconFile=..\app\desktop\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
MinVersion=10.0
CloseApplications=yes
CloseApplicationsFilter={#MyAppExeName}
RestartApplications=no
VersionInfoVersion={#AppVersion}.0
VersionInfoDescription={#MyAppName} Setup
SetupLogging=yes
; The language picked here is the app's language (window, engine messages, agent replies); always ask.
ShowLanguageDialog=yes
UsePreviousLanguage=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"

[CustomMessages]
english.AutostartTask=Start the Autopilot engine with Windows (watchers and notifications)
spanish.AutostartTask=Iniciar el motor de Autopilot al encender Windows (vigilantes y avisos)
english.StartupGroup=Startup
spanish.StartupGroup=Inicio
english.InstallWebView2=Install Microsoft Edge WebView2 Runtime (missing)
spanish.InstallWebView2=Instalar Microsoft Edge WebView2 Runtime (falta)
english.DbtVenvStatus=Preparing the reconciliation dbt environment
spanish.DbtVenvStatus=Preparando el entorno dbt de conciliación
english.DbtVenvFailed=The dbt environment could not be prepared. Reconciliation needs %LOCALAPPDATA%\IgniteAutopilot\dbt-venv. See logs\dbt-venv-install.log in that folder.
spanish.DbtVenvFailed=No se pudo preparar el entorno dbt. La conciliación necesita %LOCALAPPDATA%\IgniteAutopilot\dbt-venv. Revisa logs\dbt-venv-install.log en esa carpeta.

english.McpOwner=Configure personal approvals for Autopilot MCP
spanish.McpOwner=Configurar aprobaciones personales para Autopilot MCP
english.McpProfiles=Autopilot MCP - IDE settings
spanish.McpProfiles=Autopilot MCP - Configuración para IDE

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce
Name: "autostart"; Description: "{cm:AutostartTask}"; GroupDescription: "{cm:StartupGroup}"; Flags: checkedonce

[Dirs]
Name: "{localappdata}\IgniteAutopilot"

; Refresh only the bundled dbt models. Inno otherwise keeps old paths after a move.
[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal\dbt_objects\models"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion; Excludes: ".env,.env.*"
Source: "Install-DbtVenv.ps1"; Flags: dontcopy

[Icons]
Name: "{group}\Autopilot MCP"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--run-module mcp_servers.shared.ide_client --replace"
Name: "{group}\{cm:McpProfiles}"; Filename: "{sys}\explorer.exe"; Parameters: """{localappdata}\IgniteAutopilot\mcp-clients"""
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "IgniteAutopilotEngine"; ValueData: """{app}\{#MyAppExeName}"" --engine"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--run-module mcp_servers.shared.ide_client --install"; Flags: runasoriginaluser waituntilterminated
Filename: "{app}\{#MyAppExeName}"; Parameters: "--run-module mcp_servers.shared.ide_client --enroll"; Description: "{cm:McpOwner}"; Flags: postinstall runasoriginaluser skipifsilent waituntilterminated
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent
Filename: "https://go.microsoft.com/fwlink/p/?LinkId=2124703"; Description: "{cm:InstallWebView2}"; Flags: postinstall shellexec skipifsilent unchecked; Check: not IsWebView2RuntimeInstalled

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /T /IM ""{#MyAppExeName}"""; Flags: runhidden; RunOnceId: "StopAutopilot"

[Code]
function IsWebView2RuntimeInstalled: Boolean;
begin
  Result :=
    RegKeyExists(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}') or
    RegKeyExists(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}') or
    RegKeyExists(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  { The engine runs in the background: stop it so its files can be replaced. }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM "{#MyAppExeName}"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := '';
end;

function AppLanguageCode: String;
begin
  if ActiveLanguage = 'spanish' then
    Result := 'es'
  else
    Result := 'en';
end;

procedure EnsureDbtVenv;
var
  ResultCode: Integer;
begin
  { Same folder the MCP and run_dbt.ps1 already use. The script keeps an existing dbt.exe. }
  WizardForm.StatusLabel.Caption := CustomMessage('DbtVenvStatus');
  ExtractTemporaryFile('Install-DbtVenv.ps1');
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      '-NoProfile -ExecutionPolicy Bypass -File "' + ExpandConstant('{tmp}\Install-DbtVenv.ps1') + '"',
      '', SW_HIDE, ewWaitUntilTerminated, ResultCode) or (ResultCode <> 0) then
    MsgBox(CustomMessage('DbtVenvFailed'), mbError, MB_OK);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  { The engine applies this once (AUTOPILOT_LANGUAGE in the user .env) and deletes the file. }
  if CurStep = ssPostInstall then
  begin
    SaveStringToFile(ExpandConstant('{localappdata}\IgniteAutopilot\install_language'), AppLanguageCode, False);
    EnsureDbtVenv;
  end;
end;
