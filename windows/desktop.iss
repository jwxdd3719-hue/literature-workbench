#define AppTitle "文献工作台 " + AppVersion

[Setup]
AppId={{B6389243-95FF-41CB-8796-39FA29272AE1}
AppName={#AppTitle}
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\LiteratureWorkbench-{#AppVersion}
DefaultGroupName={#AppTitle}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
MinVersion=10.0.22000
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
OutputBaseFilename=LiteratureWorkbench-{#AppVersion}-Windows-x64-Setup
SetupIconFile=workbench.ico
UninstallDisplayIcon={app}\LiteratureWorkbench.exe
CloseApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "{#Application}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "workbench.ico"; DestDir: "{app}"; DestName: "workbench-{#AppVersion}.ico"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppTitle}"; Filename: "{app}\LiteratureWorkbench.exe"; IconFilename: "{app}\workbench-{#AppVersion}.ico"
Name: "{userdesktop}\{#AppTitle}"; Filename: "{app}\LiteratureWorkbench.exe"; IconFilename: "{app}\workbench-{#AppVersion}.ico"

[Run]
Filename: "{app}\LiteratureWorkbench.exe"; Description: "打开文献工作台"; Flags: postinstall nowait skipifsilent unchecked

[Code]
function WebViewVersion(Root: Integer; Key: String): Boolean;
var
  Version: String;
begin
  Result := RegQueryStringValue(Root, Key, 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0');
end;

function InitializeSetup(): Boolean;
var
  Client: String;
begin
  Client := 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  Result := WebViewVersion(HKLM32, Client) or WebViewVersion(HKCU, Client);
  if not Result then
    MsgBox('请先安装 Microsoft Edge WebView2 Evergreen Runtime，再运行文献工作台安装程序。', mbError, MB_OK);
end;
