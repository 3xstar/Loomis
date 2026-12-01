#define LoomisVersion "1.0.0"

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
english.DeleteUserData=Also delete saved projects, added models, and the database from %LOCALAPPDATA%\Loomis?
russian.DeleteUserData=Также удалить сохранённые проекты, добавленные модели и базу данных из %LOCALAPPDATA%\Loomis?

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopShortcut}"
Name: "startmenuicon"; Description: "{cm:StartMenuShortcut}"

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
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if (CurUninstallStep = usUninstall) and (not UninstallSilent) then
  begin
    DataDir := ExpandConstant('{localappdata}\Loomis');
    if DirExists(DataDir) then
      if MsgBox(CustomMessage('DeleteUserData'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
  end;
end;
