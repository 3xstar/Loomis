#define LoomisVersion "1.2.0"
#define LoomisChannel "beta.2"

[Setup]
AppId={{E7198D3A-0C98-47F3-9766-B78568F83EA1}
AppName=Loomis Beta
AppVersion={#LoomisVersion}-{#LoomisChannel}
AppPublisher=3xstar
DefaultDirName={localappdata}\Programs\Loomis Beta
DefaultGroupName=Loomis Beta
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableWelcomePage=no
DisableDirPage=no
DisableProgramGroupPage=yes
DisableReadyPage=yes
WizardStyle=modern
WizardImageFile=installer_assets\wizard_large.bmp
WizardSmallImageFile=installer_assets\wizard_small.bmp
ShowLanguageDialog=auto
SetupIconFile=..\build\loomis.ico
UninstallDisplayIcon={app}\Loomis.exe
OutputDir=..\release
OutputBaseFilename=Loomis-Setup-v{#LoomisVersion}-{#LoomisChannel}
Compression=lzma2/ultra64
SolidCompression=yes
CompressionThreads=auto

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[CustomMessages]
english.DesktopShortcut=Create a desktop shortcut
english.StartMenuShortcut=Add a Start menu shortcut
english.LaunchLoomis=Launch Loomis
russian.DesktopShortcut=Создать значок на Рабочем столе
russian.StartMenuShortcut=Добавить значок в меню «Пуск»
russian.LaunchLoomis=Запустить Loomis

english.ProtectedDataDir=Choose a separate folder outside existing Loomis installations and profile folders.
russian.ProtectedDataDir=Выберите отдельную папку вне действующей установки и профилей Loomis.

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopShortcut}"
Name: "startmenuicon"; Description: "{cm:StartMenuShortcut}"

[InstallDelete]
Type: files; Name: "{app}\_internal\loomis_relay_secret"

[Files]
Source: "..\dist\Loomis\Loomis.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\Loomis\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\dist\Loomis\.env.example"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\Loomis\relay_endpoint.json"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\Loomis\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{userdesktop}\Loomis Beta"; Filename: "{app}\Loomis.exe"; WorkingDir: "{app}"; Tasks: desktopicon
Name: "{userprograms}\Loomis Beta"; Filename: "{app}\Loomis.exe"; WorkingDir: "{app}"; Tasks: startmenuicon

[Run]
Filename: "{app}\Loomis.exe"; WorkingDir: "{app}"; Description: "{cm:LaunchLoomis}"; Flags: nowait postinstall skipifsilent


[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  AppDir, DataDir, BetaData, ImportedData, StableApp: String;
begin
  Result := '';
  AppDir := AddBackslash(ExpandFileName(ExpandConstant('{app}')));
  DataDir := AddBackslash(ExpandFileName(ExpandConstant('{localappdata}\Loomis')));
  BetaData := AddBackslash(ExpandFileName(ExpandConstant('{localappdata}\Loomis-Beta')));
  ImportedData := AddBackslash(ExpandFileName(ExpandConstant('{localappdata}\Loomis-From-Beta')));
  StableApp := AddBackslash(ExpandFileName(ExpandConstant('{localappdata}\Programs\Loomis')));
  if (CompareText(Copy(AppDir, 1, Length(DataDir)), DataDir) = 0) or
     (CompareText(Copy(AppDir, 1, Length(BetaData)), BetaData) = 0) or
     (CompareText(Copy(AppDir, 1, Length(ImportedData)), ImportedData) = 0) or
     (CompareText(Copy(AppDir, 1, Length(StableApp)), StableApp) = 0) then
    Result := ExpandConstant('{cm:ProtectedDataDir}');
end;
