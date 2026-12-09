; Data.O.G Windows x64 免管理员权限安装包脚本 (Inno Setup 6)
; 特点：
; 1. PrivilegesRequired=lowest：全程零 UAC 管理员弹窗，默认安装至 %LOCALAPPDATA%\Programs\DataOG；
; 2. 严格遵守 Layer 1 无状态程序包铁律：覆盖安装/卸载绝不触碰用户私有保险箱 (~/.dataog) 与工作区数据；
; 3. 若用户此前已将 DataOG-Wiki-Offline-*.zip 的 wiki/ 文件夹解压至安装目录，覆盖升级自动完整保留。

#ifndef AppVersion
  #define AppVersion "4.9.1"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\DataOG"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef OutputBaseFilename
  #define OutputBaseFilename "DataOG-Setup-Windows-x64-v" + AppVersion
#endif
#ifndef IconFile
  #define IconFile "..\static\dataog.ico"
#endif

[Setup]
AppId={{8F6E2B7A-4C93-4D6D-9B25-D47A06490001}
AppName=Data.O.G
AppVersion={#AppVersion}
AppVerName=Data.O.G v{#AppVersion}
AppPublisher=Data.O.G
AppPublisherURL=https://github.com/artxom/DataOG
AppSupportURL=https://github.com/artxom/DataOG/issues
AppUpdatesURL=https://github.com/artxom/DataOG/releases
DefaultDirName={localappdata}\Programs\DataOG
DefaultGroupName=Data.O.G
DisableProgramGroupPage=yes
DirExistsWarning=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
WizardStyle=modern
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\DataOG.exe
UninstallDisplayName=Data.O.G v{#AppVersion}
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
Compression=lzma2/fast
SolidCompression=no
CloseApplications=yes
RestartApplications=no
ChangesEnvironment=no

[Languages]
#ifdef HasZhCn
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Data.O.G"; Filename: "{app}\DataOG.exe"; WorkingDir: "{app}"; Comment: "Data.O.G 多功能数据工程与治理工作台"
Name: "{autoprograms}\Uninstall Data.O.G"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Data.O.G"; Filename: "{app}\DataOG.exe"; WorkingDir: "{app}"; Tasks: desktopicon; Comment: "Data.O.G 多功能数据工程与治理工作台"

[Run]
Filename: "{app}\DataOG.exe"; Description: "{cm:LaunchProgram,Data.O.G}"; Flags: nowait postinstall skipifsilent
