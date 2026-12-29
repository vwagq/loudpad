; Inno Setup 6 script for LoudPad
; Сборка: ISCC.exe /DAppVersion=1.2.1 LoudPad.iss

#define MyAppName "LoudPad"
#ifndef AppVersion
  #define AppVersion "1.2.1"
#endif
#define MyAppPublisher "vwagq"
#define MyAppURL "https://github.com/vwagq/loudpad"
#define MyAppExeName "LoudPad.exe"
; AppId НЕ менять: тот же идентификатор, что в 1.0.0, благодаря чему установщик
; 1.2.1 ставится поверх прошлых версий (1.0.0–1.2.0) как обычное обновление.
#define MyAppId "{{6D7E0E0A-3B1E-4F4C-9E0C-2B8A4C1D5F77}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppVerName={#MyAppName} {#AppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}/releases
AppComments=Звуковая панель и аудиомикшер: голос гарнитуры и звуки в один виртуальный микрофон
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableWelcomePage=no
AllowNoIcons=yes
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=commandline
OutputDir=..\dist
OutputBaseFilename=LoudPad-Setup-{#AppVersion}
SetupIconFile=assets\loudpad.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
WizardStyle=modern
WizardImageFile=assets\wizard.bmp
WizardSmallImageFile=assets\wizard-small.bmp
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
CloseApplications=yes
RestartApplications=no
SetupLogging=yes
VersionInfoVersion={#AppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription=LoudPad soundboard installer
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#AppVersion}

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce

[Files]
; Основная программа: exe + _internal (PyQt6, Python, numpy, scipy, sounddevice, soundfile, ffmpeg, rnnoise)
Source: "..\dist\LoudPad\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; Официальный пакет VB-CABLE Driver Pack 46 — кладём БЕЗ ИЗМЕНЕНИЙ, как отдельную программу.
; Драйвер устанавливается только через собственный установщик VB-Audio (ярлык в меню «Пуск»
; или галочка на последней странице мастера). Тихая/автоматическая установка не выполняется.
Source: "..\vbcable\*"; DestDir: "{app}\vbcable"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\CHANGELOG.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Comment: "LoudPad — звуки в микрофон"
Name: "{group}\Установить VB-CABLE (для звука в микрофон)"; Filename: "{app}\vbcable\VBCABLE_Setup_x64.exe"; Comment: "Официальный установщик драйвера VB-Audio Virtual Cable (отдельная программа)"; Check: not IsVBCableInstalled
Name: "{group}\Удалить {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Comment: "LoudPad — звуки в микрофон"; Tasks: desktopicon

[Run]
; shellexec + runascurrentuser: установщик уже запущен от администратора, поэтому
; LoudPad и установщик VB-CABLE стартуют сразу, без ошибки 740 и лишнего UAC.
; При установке в режиме /CURRENTUSER (без прав админа) shellexec сам покажет UAC.
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent shellexec runascurrentuser
Filename: "{app}\vbcable\VBCABLE_Setup_x64.exe"; Description: "Установить виртуальный аудиокабель VB-CABLE (отдельный установщик VB-Audio; затем перезагрузите компьютер)"; Flags: nowait postinstall skipifsilent shellexec runascurrentuser; Check: not IsVBCableInstalled

[Code]
function IsVBCableInstalled(): Boolean;
begin
  { Драйвер VB-CABLE регистрирует службу VBAudioVACMME (в старых версиях — VBAudioVACWDM). }
  Result := RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\VBAudioVACMME') or
            RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\VBAudioVACWDM');
end;
