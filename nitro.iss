[Setup]
AppName=Nitro
AppVersion=1.0.2
DefaultDirName={localappdata}\Programs\Nitro
DefaultGroupName=Nitro
SetupIconFile=nitro.ico
UninstallDisplayIcon={app}\Nitro.exe
OutputDir=installer
OutputBaseFilename=Nitro
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
DisableProgramGroupPage=yes

[Languages]
Name: "italian"; MessagesFile: "compiler:Languages\Italian.isl"

[Tasks]
Name: "desktopicon"; Description: "Crea un'icona sul desktop"; GroupDescription: "Opzioni aggiuntive:"
Name: "autostart"; Description: "Avvia Nitro automaticamente quando accendo il computer"; GroupDescription: "Opzioni aggiuntive:"

[Files]
Source: "dist\Nitro.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "nitro.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Nitro"; Filename: "{app}\Nitro.exe"; IconFilename: "{app}\nitro.ico"
Name: "{userdesktop}\Nitro"; Filename: "{app}\Nitro.exe"; IconFilename: "{app}\nitro.ico"; Tasks: desktopicon
Name: "{userstartup}\Nitro"; Filename: "{app}\Nitro.exe"; IconFilename: "{app}\nitro.ico"; Tasks: autostart

[Run]
Filename: "{app}\Nitro.exe"; Description: "Avvia Nitro adesso"; Flags: nowait postinstall skipifsilent
