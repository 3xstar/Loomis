#define LoomisVersion "1.1.0"

[Setup]
AppId={{9C743281-8BB2-401D-B255-80ECB5303DF4}
AppName=Loomis
AppVersion={#LoomisVersion}
AppPublisher=3xstar
DefaultDirName={localappdata}\Programs\Loomis
DefaultGroupName=Loomis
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
OutputBaseFilename=Loomis-Setup-v{#LoomisVersion}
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

english.ProtectedDataDir=Choose an installation folder outside %LOCALAPPDATA%\Loomis. That directory contains your projects and application data.
russian.ProtectedDataDir=Выберите папку установки вне %LOCALAPPDATA%\Loomis. В этом каталоге хранятся проекты и данные приложения.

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
Name: "{userdesktop}\Loomis"; Filename: "{app}\Loomis.exe"; WorkingDir: "{app}"; Tasks: desktopicon
Name: "{userprograms}\Loomis"; Filename: "{app}\Loomis.exe"; WorkingDir: "{app}"; Tasks: startmenuicon

[Run]
Filename: "{app}\Loomis.exe"; WorkingDir: "{app}"; Description: "{cm:LaunchLoomis}"; Flags: nowait postinstall skipifsilent


[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  AppDir, DataDir: String;
begin
  Result := '';
  AppDir := AddBackslash(ExpandFileName(ExpandConstant('{app}')));
  DataDir := AddBackslash(ExpandFileName(ExpandConstant('{localappdata}\Loomis')));
  if CompareText(Copy(AppDir, 1, Length(DataDir)), DataDir) = 0 then
    Result := ExpandConstant('{cm:ProtectedDataDir}');
end;
