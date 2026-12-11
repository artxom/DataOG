; Data.O.G Windows x64 纯中文免管理员权限安装包脚本 (Inno Setup 6)
; 特点：
; 1. PrivilegesRequired=lowest：全程零 UAC 管理员弹窗，默认安装至 %LOCALAPPDATA%\Programs\DataOG；
; 2. 100% 简体中文界面（内置 UTF-8 BOM ChineseSimplified.isl，零英文混杂）；
; 3. DisableWelcomePage=no：开启欢迎页，呈现欢迎词、浏览器建议与最低版本、作者联系方式（与「关于 Data.O.G」一致）；
; 4. 启动后将原版默认桌面壁纸等比铺满当前屏幕并低音量播放《晨景 (Morning Mood)》背景音乐（附随时静音按钮）；
; 5. 严格遵守 Layer 1 无状态程序包铁律：覆盖安装/卸载绝不触碰用户私有保险箱 (~/.dataog) 与工作区数据，自动保留已放入的 wiki/ 目录。

#ifndef AppVersion
  #define AppVersion "5.1.0"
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
#ifndef ZhCnIslFile
  #define ZhCnIslFile "ChineseSimplified.isl"
#endif
#ifndef BgmFile
  #if FileExists("assets\setup_bgm_custom.mp3")
    #define BgmFile "assets\setup_bgm_custom.mp3"
  #elif FileExists("assets\morning_mood_cc0.mp3")
    #define BgmFile "assets\morning_mood_cc0.mp3"
  #endif
#endif

[Setup]
AppId={{8F6E2B7A-4C93-4D6D-9B25-D47A06490001}
AppName=Data.O.G
AppVersion={#AppVersion}
AppVerName=Data.O.G v{#AppVersion}
AppPublisher=Data.O.G (artxom)
AppPublisherURL=https://github.com/artxom/DataOG
AppSupportURL=https://github.com/artxom/DataOG/issues
AppUpdatesURL=https://github.com/artxom/DataOG/releases
DefaultDirName={localappdata}\Programs\DataOG
DefaultGroupName=Data.O.G
DisableWelcomePage=no
DisableProgramGroupPage=yes
DirExistsWarning=no
ShowLanguageDialog=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
WizardStyle=modern
WizardSizePercent=120,130
WizardImageStretch=yes
#ifdef WizardSideBmpFile
WizardImageFile={#WizardSideBmpFile}
#endif
#ifdef SmallLogoBmpFile
WizardSmallImageFile={#SmallLogoBmpFile}
#endif
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\DataOG.exe
UninstallDisplayName=Data.O.G v{#AppVersion}
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
Compression=lzma2/fast
SolidCompression=no
CloseApplications=force
RestartApplications=no
ChangesEnvironment=no

[Languages]
Name: "chinesesimplified"; MessagesFile: "{#ZhCnIslFile}"

[Messages]
SetupAppTitle=Data.O.G 安装程序
SetupWindowTitle=安装 Data.O.G v{#AppVersion}
WelcomeLabel1=欢迎安装 Data.O.G v{#AppVersion}
WelcomeLabel2=欢迎使用 Data.O.G —— macOS 桌面级多功能数据工程与治理一体化工作台。%n%n内置数据探查、数据标准落标、跨库数据比对、多邻国智能翻译与 AI 数据助手；采用「无状态程序包 × 本地私有保险箱 × 团队工作区」三层安全分离架构，升级覆盖零数据丢失。
FinishedHeadingLabel=Data.O.G v{#AppVersion} 已安装完成
FinishedLabelNoIcons=Data.O.G 已安装到您的计算机。感谢使用，祝您数据工程与治理工作顺心高效！
FinishedLabel=Data.O.G 已安装到您的计算机。感谢使用，您可以勾选下方选项立即启动 Data.O.G，或通过桌面快捷方式随时打开。

[CustomMessages]
BrowserNoticeTitle=浏览器环境提示
BrowserNoticeBody=建议下载最新的 Chrome 或 FireFox 浏览器，使用旧版浏览器可能导致部分功能异常或 UI 界面错乱。%n建议最低运行版本：Chrome 111+ / FireFox 121+（兼容 Edge 111+）
AuthorNoticeTitle=关于 Data.O.G 与作者联系
AuthorNoticeBody=作者：artxom（莫政辉）    联系电话：131-6111-4561%n电子邮箱：artxom@outlook.com    项目主页：github.com/artxom/DataOG%n安装、激活或使用过程中如有任何问题与建议，欢迎随时联系作者。
BgmMuteBtn=静音背景音乐
BgmPlayBtn=播放背景音乐

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#ifdef WallpaperBmpFile
Source: "{#WallpaperBmpFile}"; DestName: "setup_wallpaper.bmp"; Flags: dontcopy
#endif
#ifdef BgmFile
Source: "{#BgmFile}"; DestName: "setup_bgm.mp3"; Flags: dontcopy
#endif

[Icons]
Name: "{autoprograms}\Data.O.G"; Filename: "{app}\DataOG.exe"; WorkingDir: "{app}"; Comment: "Data.O.G 多功能数据工程与治理工作台"
Name: "{autoprograms}\卸载 Data.O.G"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Data.O.G"; Filename: "{app}\DataOG.exe"; WorkingDir: "{app}"; Tasks: desktopicon; Comment: "Data.O.G 多功能数据工程与治理工作台"

[Run]
Filename: "{app}\DataOG.exe"; Description: "{cm:LaunchProgram,Data.O.G}"; Flags: nowait postinstall skipifsilent

[Code]
type
  HMONITOR = THandle;
  TMonitorInfo = record
    cbSize: DWORD;
    rcMonitor: TRect;
    rcWork: TRect;
    dwFlags: DWORD;
  end;

const
  MONITOR_DEFAULTTONEAREST = $00000002;
  SM_CXSCREEN = 0;
  SM_CYSCREEN = 1;
  GWL_EXSTYLE = -20;
  WS_EX_TOOLWINDOW = $00000080;
  WS_EX_APPWINDOW = $00040000;
  SWP_NOACTIVATE = $0010;
  SWP_SHOWWINDOW = $0040;
  SW_RESTORE = 9;
  BGM_LOW_VOLUME = 220;

function mciSendStringW(lpstrCommand: String; lpstrReturnString: String; uReturnLength: Cardinal; hWndCallback: HWND): Cardinal;
  external 'mciSendStringW@winmm.dll stdcall';
function GetSystemMetrics(nIndex: Integer): Integer;
  external 'GetSystemMetrics@user32.dll stdcall';
function MonitorFromWindow(hwnd: HWND; dwFlags: DWORD): HMONITOR;
  external 'MonitorFromWindow@user32.dll stdcall';
function GetMonitorInfoW(hMonitor: HMONITOR; var lpmi: TMonitorInfo): BOOL;
  external 'GetMonitorInfoW@user32.dll stdcall';
function GetWindowLongW(hWnd: HWND; nIndex: Integer): Longint;
  external 'GetWindowLongW@user32.dll stdcall';
function SetWindowLongW(hWnd: HWND; nIndex: Integer; dwNewLong: Longint): Longint;
  external 'SetWindowLongW@user32.dll stdcall';
function SetWindowPos(hWnd: HWND; hWndInsertAfter: HWND; X, Y, cx, cy: Integer; uFlags: Cardinal): BOOL;
  external 'SetWindowPos@user32.dll stdcall';
function SetForegroundWindow(hWnd: HWND): BOOL;
  external 'SetForegroundWindow@user32.dll stdcall';
function IsIconic(hWnd: HWND): BOOL;
  external 'IsIconic@user32.dll stdcall';
function ShowWindow(hWnd: HWND; nCmdShow: Integer): BOOL;
  external 'ShowWindow@user32.dll stdcall';

var
  BackdropForm: TSetupForm;
  BackdropVisible: Boolean;
  WizardCentered: Boolean;
  MonLeft: Integer;
  MonTop: Integer;
  MonWidth: Integer;
  MonHeight: Integer;
  BgmOpened: Boolean;
  BgmPaused: Boolean;
  MusicBtn: TNewButton;

procedure ResolveCurrentMonitorBounds();
var
  MonHandle: HMONITOR;
  MonInfo: TMonitorInfo;
begin
  MonLeft := 0;
  MonTop := 0;
  MonWidth := GetSystemMetrics(SM_CXSCREEN);
  MonHeight := GetSystemMetrics(SM_CYSCREEN);
  if MonWidth <= 0 then MonWidth := 1920;
  if MonHeight <= 0 then MonHeight := 1080;

  MonHandle := MonitorFromWindow(WizardForm.Handle, MONITOR_DEFAULTTONEAREST);
  if MonHandle <> 0 then
  begin
    MonInfo.cbSize := SizeOf(MonInfo);
    if GetMonitorInfoW(MonHandle, MonInfo) then
    begin
      if (MonInfo.rcMonitor.Right > MonInfo.rcMonitor.Left) and
         (MonInfo.rcMonitor.Bottom > MonInfo.rcMonitor.Top) then
      begin
        MonLeft := MonInfo.rcMonitor.Left;
        MonTop := MonInfo.rcMonitor.Top;
        MonWidth := MonInfo.rcMonitor.Right - MonInfo.rcMonitor.Left;
        MonHeight := MonInfo.rcMonitor.Bottom - MonInfo.rcMonitor.Top;
      end;
    end;
  end;
end;

procedure SyncBackdropBehindWizard();
begin
  if (BackdropForm <> nil) and BackdropVisible then
  begin
    SetWindowPos(
      BackdropForm.Handle,
      WizardForm.Handle,
      MonLeft,
      MonTop,
      MonWidth,
      MonHeight,
      SWP_NOACTIVATE or SWP_SHOWWINDOW
    );
  end;
end;

procedure BackdropFormFocusWizard(Sender: TObject);
begin
  if IsIconic(WizardForm.Handle) then
    ShowWindow(WizardForm.Handle, SW_RESTORE);
  SyncBackdropBehindWizard();
  SetForegroundWindow(WizardForm.Handle);
end;

procedure InitFullscreenWallpaperBackdrop();
#ifdef WallpaperBmpFile
var
  WpPath: String;
  BgImage: TBitmapImage;
  ImgW, ImgH, DrawW, DrawH: Integer;
  ExStyle: Longint;
#endif
begin
  BackdropForm := nil;
  BackdropVisible := False;
  WizardCentered := False;
  if WizardSilent() then Exit;

#ifdef WallpaperBmpFile
  ResolveCurrentMonitorBounds();
  try
    ExtractTemporaryFile('setup_wallpaper.bmp');
    WpPath := ExpandConstant('{tmp}\setup_wallpaper.bmp');
    if not FileExists(WpPath) then Exit;

#if VER >= 0x06060000
    BackdropForm := CreateCustomForm(100, 100, True, True);
#else
    BackdropForm := CreateCustomForm();
#endif
    BackdropForm.Position := poDesigned;
    BackdropForm.BorderStyle := bsNone;
    BackdropForm.Color := $00261B14;
    BackdropForm.Left := MonLeft;
    BackdropForm.Top := MonTop;
    BackdropForm.Width := MonWidth;
    BackdropForm.Height := MonHeight;

    { 隐藏背景幕布的任务栏与 Alt-Tab 占位，仅保留 Data.O.G 安装向导主窗口 }
    ExStyle := GetWindowLongW(BackdropForm.Handle, GWL_EXSTYLE);
    ExStyle := (ExStyle or WS_EX_TOOLWINDOW) and (not WS_EX_APPWINDOW);
    SetWindowLongW(BackdropForm.Handle, GWL_EXSTYLE, ExStyle);

    BgImage := TBitmapImage.Create(BackdropForm);
    BgImage.Parent := BackdropForm;
    BgImage.AutoSize := False;
    BgImage.Stretch := True;
    BgImage.Bitmap.LoadFromFile(WpPath);
    ImgW := BgImage.Bitmap.Width;
    ImgH := BgImage.Bitmap.Height;
    if (ImgW > 0) and (ImgH > 0) and (MonWidth > 0) and (MonHeight > 0) then
    begin
      { 等比覆盖铺满当前屏幕 (background-size: cover)，绝不变形拉伸或留黑边 }
      if (ImgW * MonHeight) >= (MonWidth * ImgH) then
      begin
        DrawH := MonHeight;
        DrawW := (ImgW * MonHeight) div ImgH;
      end
      else
      begin
        DrawW := MonWidth;
        DrawH := (ImgH * MonWidth) div ImgW;
      end;
      BgImage.Left := (MonWidth - DrawW) div 2;
      BgImage.Top := (MonHeight - DrawH) div 2;
      BgImage.Width := DrawW;
      BgImage.Height := DrawH;
    end
    else
    begin
      BgImage.Left := 0;
      BgImage.Top := 0;
      BgImage.Width := MonWidth;
      BgImage.Height := MonHeight;
    end;

    BackdropForm.OnActivate := @BackdropFormFocusWizard;
    BackdropForm.OnClick := @BackdropFormFocusWizard;
    BgImage.OnClick := @BackdropFormFocusWizard;

    BackdropForm.Show();
    BackdropVisible := True;
    SetWindowPos(
      BackdropForm.Handle,
      0,
      MonLeft,
      MonTop,
      MonWidth,
      MonHeight,
      SWP_NOACTIVATE or SWP_SHOWWINDOW
    );

    { 将安装向导居中悬浮在当前屏幕中央 }
    WizardForm.Position := poDesigned;
    WizardForm.Left := MonLeft + ((MonWidth - WizardForm.Width) div 2);
    WizardForm.Top := MonTop + ((MonHeight - WizardForm.Height) div 2);
    SyncBackdropBehindWizard();
  except
    if BackdropForm <> nil then
    begin
      BackdropForm.Free();
      BackdropForm := nil;
    end;
    BackdropVisible := False;
  end;
#endif
end;

procedure MusicBtnClick(Sender: TObject);
begin
  if not BgmOpened then Exit;
  if BgmPaused then
  begin
    mciSendStringW('setaudio dataog_bgm volume to ' + IntToStr(BGM_LOW_VOLUME), '', 0, 0);
    mciSendStringW('resume dataog_bgm', '', 0, 0);
    BgmPaused := False;
    if MusicBtn <> nil then
      MusicBtn.Caption := ExpandConstant('{cm:BgmMuteBtn}');
  end
  else
  begin
    mciSendStringW('pause dataog_bgm', '', 0, 0);
    BgmPaused := True;
    if MusicBtn <> nil then
      MusicBtn.Caption := ExpandConstant('{cm:BgmPlayBtn}');
  end;
end;

procedure InitBackgroundMusic();
#ifdef BgmFile
var
  BgmPath: String;
  MciRes: Cardinal;
#endif
begin
  BgmOpened := False;
  BgmPaused := False;
  MusicBtn := nil;
  if WizardSilent() then Exit;

#ifdef BgmFile
  try
    ExtractTemporaryFile('setup_bgm.mp3');
    BgmPath := ExpandConstant('{tmp}\setup_bgm.mp3');
    if not FileExists(BgmPath) then Exit;

    MciRes := mciSendStringW('open "' + BgmPath + '" type mpegvideo alias dataog_bgm', '', 0, 0);
    if MciRes = 0 then
    begin
      BgmOpened := True;
      mciSendStringW('setaudio dataog_bgm volume to ' + IntToStr(BGM_LOW_VOLUME), '', 0, 0);
      mciSendStringW('play dataog_bgm repeat', '', 0, 0);

      MusicBtn := TNewButton.Create(WizardForm);
      MusicBtn.Parent := WizardForm;
      MusicBtn.Left := ScaleX(16);
      MusicBtn.Top := WizardForm.CancelButton.Top;
      MusicBtn.Width := ScaleX(116);
      MusicBtn.Height := WizardForm.CancelButton.Height;
      MusicBtn.Anchors := [akLeft, akBottom];
      MusicBtn.Caption := ExpandConstant('{cm:BgmMuteBtn}');
      MusicBtn.OnClick := @MusicBtnClick;
    end;
  except
    BgmOpened := False;
  end;
#endif
end;

procedure StopBackgroundMusic();
begin
  if BgmOpened then
  begin
    mciSendStringW('stop dataog_bgm', '', 0, 0);
    mciSendStringW('close dataog_bgm', '', 0, 0);
    BgmOpened := False;
    BgmPaused := False;
  end;
end;

procedure InitWelcomeCards();
var
  CurTop: Integer;
  CardLeft: Integer;
  CardWidth: Integer;
  Div1, Div2: TBevel;
  BrowserTitle, BrowserBody: TLabel;
  AuthorTitle, AuthorBody: TLabel;
begin
  CardLeft := WizardForm.WelcomeLabel2.Left;
  CardWidth := WizardForm.WelcomeLabel2.Width;
  WizardForm.WelcomeLabel2.WordWrap := True;
  WizardForm.WelcomeLabel2.AutoSize := True;
  CurTop := WizardForm.WelcomeLabel2.Top + WizardForm.WelcomeLabel2.Height + ScaleY(14);

  { 区块 1：浏览器环境建议与最低版本号 }
  Div1 := TBevel.Create(WizardForm);
  Div1.Parent := WizardForm.WelcomePage;
  Div1.Shape := bsTopLine;
  Div1.Left := CardLeft;
  Div1.Top := CurTop;
  Div1.Width := CardWidth;
  Div1.Height := ScaleY(2);
  CurTop := CurTop + ScaleY(8);

  BrowserTitle := TLabel.Create(WizardForm);
  BrowserTitle.Parent := WizardForm.WelcomePage;
  BrowserTitle.Transparent := True;
  BrowserTitle.AutoSize := True;
  BrowserTitle.Left := CardLeft;
  BrowserTitle.Top := CurTop;
  BrowserTitle.Caption := ExpandConstant('{cm:BrowserNoticeTitle}');
  BrowserTitle.Font.Style := [fsBold];
  BrowserTitle.Font.Color := $00E37100;
  CurTop := CurTop + BrowserTitle.Height + ScaleY(4);

  BrowserBody := TLabel.Create(WizardForm);
  BrowserBody.Parent := WizardForm.WelcomePage;
  BrowserBody.Transparent := True;
  BrowserBody.AutoSize := False;
  BrowserBody.WordWrap := True;
  BrowserBody.Left := CardLeft;
  BrowserBody.Top := CurTop;
  BrowserBody.Width := CardWidth;
  BrowserBody.Caption := ExpandConstant('{cm:BrowserNoticeBody}');
  BrowserBody.AutoSize := True;
  CurTop := CurTop + BrowserBody.Height + ScaleY(12);

  { 区块 2：关于 Data.O.G 与作者联系方式 }
  Div2 := TBevel.Create(WizardForm);
  Div2.Parent := WizardForm.WelcomePage;
  Div2.Shape := bsTopLine;
  Div2.Left := CardLeft;
  Div2.Top := CurTop;
  Div2.Width := CardWidth;
  Div2.Height := ScaleY(2);
  CurTop := CurTop + ScaleY(8);

  AuthorTitle := TLabel.Create(WizardForm);
  AuthorTitle.Parent := WizardForm.WelcomePage;
  AuthorTitle.Transparent := True;
  AuthorTitle.AutoSize := True;
  AuthorTitle.Left := CardLeft;
  AuthorTitle.Top := CurTop;
  AuthorTitle.Caption := ExpandConstant('{cm:AuthorNoticeTitle}');
  AuthorTitle.Font.Style := [fsBold];
  AuthorTitle.Font.Color := $00665544;
  CurTop := CurTop + AuthorTitle.Height + ScaleY(4);

  AuthorBody := TLabel.Create(WizardForm);
  AuthorBody.Parent := WizardForm.WelcomePage;
  AuthorBody.Transparent := True;
  AuthorBody.AutoSize := False;
  AuthorBody.WordWrap := True;
  AuthorBody.Left := CardLeft;
  AuthorBody.Top := CurTop;
  AuthorBody.Width := CardWidth;
  AuthorBody.Caption := ExpandConstant('{cm:AuthorNoticeBody}');
  AuthorBody.AutoSize := True;
end;

procedure InitializeWizard();
begin
  InitWelcomeCards();
  InitFullscreenWallpaperBackdrop();
  InitBackgroundMusic();
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (not WizardCentered) and BackdropVisible then
  begin
    WizardCentered := True;
    WizardForm.Left := MonLeft + ((MonWidth - WizardForm.Width) div 2);
    WizardForm.Top := MonTop + ((MonHeight - WizardForm.Height) div 2);
  end;
  SyncBackdropBehindWizard();
end;

procedure DeinitializeSetup();
begin
  StopBackgroundMusic();
  if BackdropForm <> nil then
  begin
    BackdropVisible := False;
    BackdropForm.Hide();
    BackdropForm.Free();
    BackdropForm := nil;
  end;
end;
