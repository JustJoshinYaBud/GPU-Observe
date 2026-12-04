; GPU Observe - Inno Setup script (produces dist\GPU-Observe-<version>.<build>-Setup.exe)
;
; Build with:  tools\build-installer.bat
; or directly: ISCC.exe /DAppVersion=1.1 install\gpu-observe.iss
;
; Per-user install by default (no admin): %LOCALAPPDATA%\Programs\GPU-Observe.
; An administrator can still choose an all-users install from the wizard.

#ifndef AppVersion
  #define AppVersion "1.1"
#endif
#ifndef AppBuild
  #define AppBuild "0"
#endif

#define AppName "GPU Observe"
#define AppExe "GPU-Observe.exe"
#define AppPublisher "GPU Observe contributors"
#define AppURL "https://github.com/JustJoshinYaBud/GPU-Observe"
#define AppId "{{B7E3B6A2-5C4D-4E1F-9A0C-2D8F5A6E7B10}"

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}.{#AppBuild}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}
AppUpdatesURL={#AppURL}/releases
VersionInfoVersion={#AppVersion}.{#AppBuild}.0
SetupIconFile=..\assets\gpu-observe.ico
DefaultDirName={localappdata}\Programs\GPU-Observe
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=GPU-Observe-{#AppVersion}.{#AppBuild}-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\{#AppExe}
CloseApplications=yes
RestartApplications=no
; The app owns this mutex; Setup can see a running window even when Restart
; Manager cannot, and asks the user to close it before replacing files.
AppMutex=Local\GPU-Observe-single-instance
; No "Finished" page: the wizard closes as soon as the files are in place and
; the app is launched, instead of leaving a setup.tmp process waiting for a
; Finish click (multiple open wizards looked like a pile of SET*.tmp copies).
DisableFinishedPage=yes
SetupLogging=yes
AllowNoIcons=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
; The Start Menu shortcut is always created (see [Icons]); the Desktop one is
; offered in the wizard and checked by default - untick it to skip it.
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
; No postinstall: with no Finished page this runs at the end of installation,
; launches the app without waiting, and lets the Setup process exit.
Filename: "{app}\{#AppExe}"; Flags: nowait skipifsilent

[UninstallDelete]
; runtime files the app creates next to itself
Type: files; Name: "{app}\gpu-observe.ini"
Type: files; Name: "{app}\gpu-observe.log"
Type: dirifempty; Name: "{app}"
