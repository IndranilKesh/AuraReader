; AuraReader - Inno Setup script
; -------------------------------------------
; This is written by hand instead of using the Inno Setup Script Wizard,
; specifically to avoid the mistake that caused the "Failed to load Python
; DLL ... python314.dll ... LoadLibrary: The specified module could not be
; found" error: only the .exe itself was added to the installer, without
; the "_internal" folder PyInstaller builds alongside it - which is where
; python314.dll and every other DLL/data file the app actually needs at
; runtime actually live. The [Files] section below uses a wildcard with
; "recursesubdirs" so the ENTIRE PyInstaller output folder - main.exe AND
; _internal, with nothing left out - is always included, no matter how
; many files are inside it or how that changes between builds.
;
; BEFORE COMPILING THIS: build the app first (see the guide) so that
; dist\main\main.exe and dist\main\_internal\ both exist next to this
; script. If they don't exist yet, compiling this script will fail
; immediately and clearly tell you so, rather than silently produce a
; broken installer.
;
; This script also registers AuraReader as an available "Open with" /
; default-apps candidate for .pdf files (see the [Registry] section
; below) - entirely via HKCU (current user), requiring no administrator
; elevation, using the same per-user default-app registration approach
; Windows has fully supported since Windows 8. Registering this makes
; AuraReader ELIGIBLE to appear in "Open with" and in Settings > Apps >
; Default apps - Windows never silently makes anything the default on
; its own (blocked since Windows 8 for security reasons, even for an app
; doing this correctly). The user still has to pick AuraReader
; themselves once in that list, exactly like installing any other PDF
; reader (Adobe Reader, Foxit, etc. all work the same way) - see the
; note at the end of this file for the exact steps.
;
; --- Windows Defender / antivirus flagging this installer or main.exe ---
; This is an extremely common issue for PyInstaller-built apps
; specifically, and it is NOT something any setting in this .iss file
; (or main.spec) can fully fix by itself - it happens because BOTH
; main.exe and this installer's own .exe are unsigned. An unsigned,
; freshly-built executable that nobody else has run before has zero
; reputation with Microsoft SmartScreen and Defender's cloud-based
; heuristics, which is exactly the profile a lot of real malware also
; has - so it gets flagged "just in case", especially on machines with
; stricter/managed antivirus policies (which is likely what you're
; seeing described as "System controller" on Dell machines - that's
; very likely Dell's own bundled security suite, or a managed/corporate
; Defender policy, being extra cautious about unsigned software).
;
; What actually fixes this (roughly in order of effectiveness):
;   1. Get a code-signing certificate (from a Certificate Authority -
;      e.g. DigiCert, Sectigo, SSL.com) and sign BOTH dist\main\main.exe
;      AND this installer's own output .exe with it. An EV (Extended
;      Validation) certificate builds SmartScreen reputation almost
;      immediately; a standard (OV) certificate still helps a lot, but
;      can take longer to build reputation. See the SignTool directive
;      below - Inno Setup can sign the installer automatically as part
;      of compiling, once you have a certificate and have configured
;      signtool.exe.
;   2. Submit the built .exe/installer to Microsoft for analysis, even
;      before you have a certificate - this is free and often clears a
;      specific false-positive within a day or two:
;      https://www.microsoft.com/en-us/wdsi/filesubmission
;   3. main.spec now bundles WITHOUT UPX compression (upx=False) - UPX
;      packing is itself a strong heuristic signal antivirus engines
;      associate with malware, so turning it off (already done) removes
;      one contributing factor.
; None of these are something this installer can do to itself at
; install time - they all happen on YOUR build machine, before you
; distribute the installer.

#define MyAppName "AuraReader"
#define MyAppVersion "1.2.0"
#define MyAppPublisher "Indranil Kesh"
#define MyAppExeName "main.exe"
; The PyInstaller output folder for this app (see main.spec: name='main')
#define MyDistFolder "dist\main"

[Setup]
AppId={{8F2B6E1A-8C1D-4E9B-9A6F-6B7B7B0B2C11}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
; Removes the "Select Start Menu Folder" wizard page entirely - that
; page is exactly where the "Don't create a Start Menu folder"
; checkbox lives, so removing the page removes that option along with
; it. The Start Menu shortcuts themselves (see [Icons] below) are
; still created automatically, using DefaultGroupName above - this
; only removes the step where Setup would otherwise ask the user
; about it.
DisableProgramGroupPage=yes
AllowNoIcons=yes
; The License Agreement page itself is a CUSTOM page, built in [Code]
; below (see LicensePage / InitializeWizard / NextButtonClick) - NOT
; Inno Setup's native LicenseFile mechanism. This shows a short prompt
; plus a clickable "License Agreement" link that opens the full,
; styled license.html (the same file reachable later from AuraReader's
; own Help menu) in the user's default browser - closer to how many
; other installers present their terms, rather than pasting the whole
; document inline on its own wizard page. The accept/decline choice
; itself still works the same way as Inno's native page did: Next
; stays blocked until "I accept the agreement" is selected. See the
; [Code] section for the actual implementation and further comments.
OutputBaseFilename={#MyAppName}-Setup
Compression=lzma
SolidCompression=yes
RestartApplications=no
WizardStyle=modern
; This app is 64-bit only (matches a 64-bit Python build) - remove these
; two lines if you built with 32-bit Python instead.
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Once you have a code-signing certificate installed on this build
; machine (see the note above about Defender/antivirus flagging), sign
; the installer itself by uncommenting these two lines and replacing
; "MyCertName" with the certificate's actual name as installed in
; Windows' certificate store (or use signtool's /f + /p options with a
; .pfx file instead - see Inno Setup's own docs on the SignTool
; directive for the exact syntax either way). You'll ALSO still need to
; sign dist\main\main.exe itself separately, as its own build step,
; before running this script - signing only the installer does not
; also sign the .exe inside it.
;SignTool=signtool sign /n "MyCertName" /t http://timestamp.digicert.com $f
;SignedUninstaller=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
; The critical fix: "\*" plus recursesubdirs pulls in EVERYTHING inside
; the dist\main folder - main.exe, the _internal folder, and every DLL,
; .pyd, and data file PyInstaller put there - preserving the same folder
; structure inside the install directory. Nothing has to be listed by
; name, so nothing can be forgotten as the build changes over time.
;
; This same wildcard is also why NO separate [Files] entry is needed for
; Tesseract OCR (see main.spec's tesseract-bundle block, if you've set
; that up) - if main.spec bundled a "tesseract" subfolder into
; dist\main, it's already inside the folder this line pulls in whole,
; so end users get fully working offline OCR - and every language you
; bundled - installed automatically with nothing separate to download
; or install, and nothing extra to add here.
Source: "{#MyDistFolder}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

; --- Locking down help.html, license.html, and the audio-*.wav clips ---
; These three entries point at files ALREADY copied by the wildcard
; above - Inno processes [Files] in order, so by the time these run,
; help.html/license.html/the audio clips already exist at {app}\_internal.
; Re-declaring them here with Permissions: users-readexec doesn't copy
; them again in any meaningful sense - it applies a stricter Windows
; ACL (access control list) to specifically those files, removing
; ordinary Users' write/modify access and leaving only Administrators
; able to change them post-install. Combined with integrity.py's
; runtime hash verification (see that module and generate_integrity_
; manifest.py), this means: a standard user-level process can no
; longer casually overwrite these files at all, and even in the
; administrator-access scenario where an attacker COULD still write to
; them, AuraReader itself will detect the change and refuse to open a
; tampered help.html/license.html or play a tampered audio clip. This
; requires the install itself to run elevated (see DefaultDirName
; above, which already installs per-machine to Program Files, i.e.
; already requires administrator rights to install at all).
;
; IMPORTANT - the "_internal" folder: modern PyInstaller (6.0+)
; bundles onedir builds with everything EXCEPT main.exe itself placed
; inside a "_internal" subfolder, not directly in dist\main - so both
; the SOURCE path here (where THIS compiler reads the file from) and
; the DestDir (where it re-applies permissions, which must match
; wherever the wildcard above already put the real, actually-used copy)
; need that same "_internal" segment - pointing either one at the old,
; flat dist\main\help.html location fails outright (Inno errors with
; "Source file ... does not exist", since PyInstaller no longer puts
; anything but main.exe there), and gui.py/audio_announcer.py would
; never find these files at runtime either, since they look inside
; sys._MEIPASS, which resolves to this same _internal folder when
; installed. If a future PyInstaller version changes this default
; layout again, update BOTH the Source and DestDir paths below to match
; wherever `datas`/`binaries` actually land at that point.
Source: "{#MyDistFolder}\_internal\help.html"; DestDir: "{app}\_internal"; Flags: ignoreversion; Permissions: users-readexec
Source: "{#MyDistFolder}\_internal\license.html"; DestDir: "{app}\_internal"; Flags: ignoreversion; Permissions: users-readexec
Source: "{#MyDistFolder}\_internal\audio-*.wav"; DestDir: "{app}\_internal"; Flags: ignoreversion skipifsourcedoesntexist; Permissions: users-readexec

; --- Resource copy of license.html for the wizard's License Agreement
; page (see [Code] below) ---
; The custom License Agreement page's "License Agreement" hyperlink
; needs to open license.html WHILE the wizard is still running, before
; any actual installation has happened - at that point, nothing has
; been written to {app} yet, so the copy above (installed alongside
; the app, for later use from the Help menu) doesn't exist yet either.
; `Flags: dontcopy` bundles this SAME source file inside the installer
; .exe itself as an on-demand resource WITHOUT installing it anywhere
; - LicenseLinkClick (see [Code]) calls ExtractTemporaryFile to pull
; it out to a temp file only at the moment the user actually clicks
; the link, then opens that temp copy in the default browser.
Source: "{#MyDistFolder}\_internal\license.html"; DestDir: "{tmp}"; Flags: dontcopy

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Registers the exe itself as an available "Open with" application for
; any file type, and specifically flags .pdf as one it supports.
Root: HKCU; Subkey: "Software\Classes\Applications\{#MyAppExeName}"; \
    ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#MyAppName}"; \
    Flags: uninsdeletekey

Root: HKCU; Subkey: "Software\Classes\Applications\{#MyAppExeName}\shell\open\command"; \
    ValueType: string; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; \
    Flags: uninsdeletekey

Root: HKCU; Subkey: "Software\Classes\Applications\{#MyAppExeName}\SupportedTypes"; \
    ValueType: string; ValueName: ".pdf"; ValueData: ""

; Registers a ProgID for .pdf specifically, and adds it to the .pdf
; extension's own "Open with" candidate list.
Root: HKCU; Subkey: "Software\Classes\{#MyAppName}.pdf"; \
    ValueType: string; ValueData: "{#MyAppName} PDF Document"; \
    Flags: uninsdeletekey

Root: HKCU; Subkey: "Software\Classes\{#MyAppName}.pdf\shell\open\command"; \
    ValueType: string; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; \
    Flags: uninsdeletekey

Root: HKCU; Subkey: "Software\Classes\.pdf\OpenWithProgids"; \
    ValueType: string; ValueName: "{#MyAppName}.pdf"; ValueData: ""

; Registers AuraReader in Windows' "RegisteredApplications" list, which
; is what makes it appear in Settings > Apps > Default apps > "Choose
; default apps by file type", not just the right-click "Open with" menu.
Root: HKCU; Subkey: "Software\RegisteredApplications"; \
    ValueType: string; ValueName: "{#MyAppName}"; \
    ValueData: "Software\{#MyAppName}\Capabilities"

Root: HKCU; Subkey: "Software\{#MyAppName}\Capabilities"; \
    ValueType: string; ValueName: "ApplicationName"; ValueData: "{#MyAppName}"; \
    Flags: uninsdeletekey

Root: HKCU; Subkey: "Software\{#MyAppName}\Capabilities"; \
    ValueType: string; ValueName: "ApplicationDescription"; \
    ValueData: "Accessible OCR-based PDF reader for NVDA"

Root: HKCU; Subkey: "Software\{#MyAppName}\Capabilities\FileAssociations"; \
    ValueType: string; ValueName: ".pdf"; ValueData: "{#MyAppName}.pdf"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent unchecked
; Used by the in-app updater: it runs this installer silently with /RELAUNCH=1,
; and this entry then starts the freshly installed AuraReader again, as the
; normal (non-administrator) user.
Filename: "{app}\{#MyAppExeName}"; Flags: nowait runasoriginaluser; Check: ShouldRelaunch

; --- After installing ---
; AuraReader will immediately appear in a PDF's right-click "Open with"
; menu. To make it the ACTUAL default PDF reader, the user needs to do
; ONE of these (Windows requires this be a deliberate user choice - no
; installer can do it automatically):
;   1. Settings > Apps > Default apps > search "AuraReader" > set it for
;      the .pdf file type, or
;   2. Right-click any .pdf file > "Open with" > "Choose another app" >
;      select AuraReader > check "Always use this app to open .pdf
;      files" > OK.

[Code]
var
  LicensePage: TWizardPage;
  LicenseLinkLabel: TNewButton;
  AcceptRadio, DeclineRadio: TNewRadioButton;

// Fired when the user clicks the "License Agreement" hyperlink on the
// custom page below. Extracts the bundled license.html resource (see
// its `Flags: dontcopy` entry in [Files] above) to a temp file - only
// at this moment, not up front, so nothing is written to disk unless
// the user actually asks to read it - then opens that temp copy in
// the user's default browser, exactly like AuraReader's own Help menu
// "License Agreement" item does once installed.
procedure LicenseLinkClick(Sender: TObject);
var
  ErrorCode: Integer;
begin
  ExtractTemporaryFile('license.html');
  ShellExec('open', ExpandConstant('{tmp}\license.html'), '', '', SW_SHOW, ewNoWait, ErrorCode);
end;

// Builds the custom License Agreement page - a short prompt, the
// "License Agreement" hyperlink (opens license.html - see
// LicenseLinkClick above), and the same "I accept" / "I do not
// accept" choice Inno's native LicenseFile page used to provide
// (see NextButtonClick below for where that's actually enforced).
// This REPLACES the old LicenseFile= directive - the full terms are
// no longer pasted directly into the wizard, only linked to, closer
// to how many other installers present them.
procedure InitializeWizard;
var
  IntroLabel: TNewStaticText;
begin
  LicensePage := CreateCustomPage(
    wpWelcome,
    'License Agreement',
    'Please review the License Agreement before continuing.'
  );

  IntroLabel := TNewStaticText.Create(LicensePage);
  IntroLabel.Parent := LicensePage.Surface;
  IntroLabel.Left := 0;
  IntroLabel.Top := 0;
  IntroLabel.Width := LicensePage.SurfaceWidth;
  IntroLabel.AutoSize := False;
  IntroLabel.WordWrap := True;
  IntroLabel.Caption :=
    'Before installing AuraReader, please read the License Agreement. ' +
    'It covers what this software does, an important note about what ' +
    'NOT to process in Online Mode, and the usual no-warranty terms.';

  // A real button, not a styled TNewStaticText - this is what makes the
  // license link something a keyboard/screen-reader user (NVDA) can
  // actually reach and activate: TNewStaticText is never part of the
  // wizard's Tab order and is never announced as clickable, no matter
  // how it's colored/underlined, so it would only ever work for a
  // sighted mouse user. TNewButton is a genuine Windows button control -
  // Tab reaches it, NVDA announces it as "License Agreement, button",
  // and Enter/Space activates it, same as clicking it with a mouse
  // (still calls LicenseLinkClick, unchanged from before).
  LicenseLinkLabel := TNewButton.Create(LicensePage);
  LicenseLinkLabel.Parent := LicensePage.Surface;
  LicenseLinkLabel.Left := 0;
  LicenseLinkLabel.Top := IntroLabel.Top + IntroLabel.Height + 16;
  LicenseLinkLabel.Width := ScaleX(160);
  LicenseLinkLabel.Height := ScaleY(23);
  LicenseLinkLabel.Caption := 'License Agreement';
  LicenseLinkLabel.OnClick := @LicenseLinkClick;

  AcceptRadio := TNewRadioButton.Create(LicensePage);
  AcceptRadio.Parent := LicensePage.Surface;
  AcceptRadio.Left := 0;
  AcceptRadio.Top := LicenseLinkLabel.Top + LicenseLinkLabel.Height + 24;
  AcceptRadio.Width := LicensePage.SurfaceWidth;
  AcceptRadio.Caption := 'I accept the agreement';

  DeclineRadio := TNewRadioButton.Create(LicensePage);
  DeclineRadio.Parent := LicensePage.Surface;
  DeclineRadio.Left := 0;
  DeclineRadio.Top := AcceptRadio.Top + AcceptRadio.Height + 8;
  DeclineRadio.Width := LicensePage.SurfaceWidth;
  DeclineRadio.Caption := 'I do not accept the agreement';
  DeclineRadio.Checked := True;
end;

// Blocks leaving the License Agreement page unless "I accept the
// agreement" is selected - the same enforcement Inno's native
// LicenseFile page used to provide automatically, now done by hand
// since this is a custom page instead.
function NextButtonClick(CurPageID: Integer): Boolean;
begin
  // A silent install (the in-app updater runs one) shows no pages, so nobody
  // can tick the box - and whoever is updating accepted the agreement when
  // they first installed. Without this, silent updates stopped at the
  // "You must accept the agreement" message.
  if WizardSilent then
    Result := True
  else if CurPageID = LicensePage.ID then
  begin
    Result := AcceptRadio.Checked;
    if not Result then
      MsgBox(
        'You must accept the agreement before continuing to install AuraReader.',
        mbInformation,
        MB_OK
      );
  end
  else
    Result := True;
end;

{ True when the installer was started by AuraReader's own updater (it passes
  /RELAUNCH=1), so the new version is started again automatically. }
function ShouldRelaunch: Boolean;
begin
  Result := ExpandConstant('{param:RELAUNCH|0}') = '1';
end;

{ ---- Update from inside the app: stop the running AuraReader ourselves ----
  The updater starts this installer with /RELAUNCH=1 and has already told the person
  that AuraReader will close. Setup's own "Closing applications..." step can hang or
  fail when the old copy is still alive, so end every process that runs from the
  install folder (AuraReader and its Tesseract helper) before files are replaced.
  A normal, manual install is NOT touched: it keeps Setup's usual "close it" prompt. }
procedure StopRunningAuraReader;
var
  AppDir, Script, Params, PowerShellExe: String;
  ResultCode: Integer;
begin
  AppDir := ExpandConstant('{app}');
  if not DirExists(AppDir) then
    Exit;
  StringChangeEx(AppDir, #39, #39 + #39, True);
  Log('AuraReader updater: stopping any copy running from ' + AppDir);
  // Get-CimInstance reports the program's path even for 64-bit programs when this
  // (32-bit) installer asks through a 32-bit PowerShell.
  Script := '$d=' + #39 + AppDir + '\' + #39 + '; Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($d, [StringComparison]::OrdinalIgnoreCase) } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }';
  Params := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "' + Script + '"';
  if IsWin64 then
    PowerShellExe := ExpandConstant('{sysnative}\WindowsPowerShell\v1.0\powershell.exe')
  else
    PowerShellExe := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  if (not Exec(PowerShellExe, Params, '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
  begin
    Log('PowerShell could not stop AuraReader, using taskkill instead');
    Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
  Sleep(1500);   // let Windows release the files
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if ShouldRelaunch then
    StopRunningAuraReader;
  Result := '';
end;
