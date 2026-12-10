; Data.O.G Windows x64 免管理员权限安装包脚本 (Inno Setup 6)
; 特点：
; 1. PrivilegesRequired=lowest：全程零 UAC 管理员弹窗，默认安装至 %LOCALAPPDATA%\Programs\DataOG；
; 2. 严格遵守 Layer 1 无状态程序包铁律：覆盖安装/卸载绝不触碰用户私有保险箱 (~/.dataog) 与工作区数据；
; 3. 启动后将默认桌面壁纸全屏等比平铺于当前显示器并低音量播放《晨景 (Morning Mood)》背景音乐（支持随时静音）；
; 4. 安装欢迎页展示浏览器推荐与最低运行版本提示；覆盖升级自动完整保留用户已放入的 wiki/ 目录。

#ifndef AppVersion
  #define AppVersion "5.0.1"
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
CloseApplications=yes
RestartApplications=no
ChangesEnvironment=no

[Languages]
#ifdef HasZhCn
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
#ifdef HasZhCn
chinesesimplified.BrowserNoticeTitle=浏览器环境提示
chinesesimplified.BrowserNoticeBody=建议下载最新的 Chrome 或 FireFox 浏览器，使用旧版浏览器可能导致部分功能异常或 UI 界面错乱。%n建议最低运行版本：Chrome 111+ / FireFox 121+（兼容 Edge 111+）
chinesesimplified.BgmMuteBtn=静音背景音乐
chinesesimplified.BgmPlayBtn=播放背景音乐
#endif
english.BrowserNoticeTitle=浏览器环境提示 / Browser Tip
english.BrowserNoticeBody=建议下载最新的 Chrome 或 FireFox 浏览器，使用旧版浏览器可能导致部分功能异常或 UI 界面错乱。%n建议最低运行版本：Chrome 111+ / FireFox 121+（兼容 Edge 111+）
english.BgmMuteBtn=静音背景音乐
english.BgmPlayBtn=播放背景音乐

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
Name: "{autoprograms}\Uninstall Data.O.G"; Filename: "{uninstallexe}"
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
      SWP_NOACTIVATE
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
  if WizardSilent() then Exit;

#ifdef WallpaperBmpFile
  ResolveCurrentMonitorBounds();
  try
    ExtractTemporaryFile('setup_wallpaper.bmp');
    WpPath := ExpandConstant('{tmp}\setup_wallpaper.bmp');
    if not FileExists(WpPath) then Exit;

#if VER >= 0x06060000
    BackdropForm := CreateCustomForm(100, 100, False, False);
#else
    BackdropForm := CreateCustomForm();
#endif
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

    { 将安装向导居中悬浮在当前屏幕中央，并锁定壁纸幕布紧贴向导后层 }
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

procedure InitWelcomeBrowserNotice();
var
  Divider: TBevel;
  NoticeTitle: TLabel;
  NoticeBody: TLabel;
  NoticeHeight: Integer;
  NoticeTop: Integer;
begin
  NoticeHeight := ScaleY(92);
  NoticeTop := WizardForm.WelcomePage.ClientHeight - NoticeHeight - ScaleY(12);
  if NoticeTop < (WizardForm.WelcomeLabel2.Top + ScaleY(48)) then
    NoticeTop := WizardForm.WelcomeLabel2.Top + ScaleY(48);

  if (WizardForm.WelcomeLabel2.Top + WizardForm.WelcomeLabel2.Height) > (NoticeTop - ScaleY(8)) then
    WizardForm.WelcomeLabel2.Height := NoticeTop - WizardForm.WelcomeLabel2.Top - ScaleY(8);

  Divider := TBevel.Create(WizardForm);
  Divider.Parent := WizardForm.WelcomePage;
  Divider.Shape := bsTopLine;
  Divider.Left := WizardForm.WelcomeLabel2.Left;
  Divider.Top := NoticeTop;
  Divider.Width := WizardForm.WelcomeLabel2.Width;
  Divider.Height := ScaleY(2);

  NoticeTitle := TLabel.Create(WizardForm);
  NoticeTitle.Parent := WizardForm.WelcomePage;
  NoticeTitle.Transparent := True;
  NoticeTitle.Left := WizardForm.WelcomeLabel2.Left;
  NoticeTitle.Top := NoticeTop + ScaleY(8);
  NoticeTitle.Width := WizardForm.WelcomeLabel2.Width;
  NoticeTitle.Caption := ExpandConstant('{cm:BrowserNoticeTitle}');
  NoticeTitle.Font.Style := [fsBold];
  NoticeTitle.Font.Color := $00E37100;

  NoticeBody := TLabel.Create(WizardForm);
  NoticeBody.Parent := WizardForm.WelcomePage;
  NoticeBody.Transparent := True;
  NoticeBody.WordWrap := True;
  NoticeBody.AutoSize := False;
  NoticeBody.Left := WizardForm.WelcomeLabel2.Left;
  NoticeBody.Top := NoticeTop + ScaleY(26);
  NoticeBody.Width := WizardForm.WelcomeLabel2.Width;
  NoticeBody.Height := NoticeHeight - ScaleY(26);
  NoticeBody.Caption := ExpandConstant('{cm:BrowserNoticeBody}');
end;

procedure InitializeWizard();
begin
  InitWelcomeBrowserNotice();
  InitFullscreenWallpaperBackdrop();
  InitBackgroundMusic();
end;

procedure CurPageChanged(CurPageID: Integer);
begin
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
