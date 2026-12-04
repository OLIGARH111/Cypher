; Cypher backend patch wrapper (reconstructed from Cypher_1.1.2_x64-update.exe).
; Build from the repository root:
;   python src/patch_tools/build_payload.py --base <prev release rev> --from 1.1.2 --to 1.1.3 --out dist/payload.zip
;   makensis -DVERSION=1.1.3 -DFROM=1.1.2 src/patch_tools/update.nsi
Unicode true
!ifndef VERSION
  !define VERSION "1.1.3"
!endif
!ifndef FROM
  !define FROM "1.1.2"
!endif
!define ROOT "..\.."

Name "Cypher ${VERSION}"
OutFile "${ROOT}\dist\Cypher_${VERSION}_x64-update.exe"
RequestExecutionLevel user
SilentInstall silent
SetCompressor /SOLID lzma

VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "Cypher"
VIAddVersionKey "FileDescription" "Cypher ${VERSION} backend update"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"

Var App

Function IsCypher ; $R0 = directory -> $R1 = 1 if it holds Cypher.exe
  StrCpy $R1 0
  StrCmp $R0 "" done
  IfFileExists "$R0\Cypher.exe" 0 done
  StrCpy $R1 1
  done:
FunctionEnd

Function FindInUninstall ; $R2 = 0 for HKCU, 1 for HKLM -> $App
  StrCpy $R3 0
  loop:
    StrCmp $R2 0 0 +3
      EnumRegKey $R4 HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall" $R3
      Goto +2
      EnumRegKey $R4 HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall" $R3
    StrCmp $R4 "" done
    IntOp $R3 $R3 + 1
    StrCmp $R2 0 0 +4
      ReadRegStr $R5 HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\$R4" "DisplayName"
      ReadRegStr $R0 HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\$R4" "InstallLocation"
      Goto +3
      ReadRegStr $R5 HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\$R4" "DisplayName"
      ReadRegStr $R0 HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\$R4" "InstallLocation"
    StrCmp $R5 "Cypher" 0 loop
    Call IsCypher
    StrCmp $R1 1 0 loop
    StrCpy $App $R0
  done:
FunctionEnd

!macro TryDir DIR
  StrCmp $App "" 0 +5
  StrCpy $R0 "${DIR}"
  Call IsCypher
  StrCmp $R1 1 0 +2
  StrCpy $App $R0
!macroend

Section
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "${ROOT}\dist\payload.zip"
  File "${ROOT}\src\patch_tools\apply_patch.py"

  StrCpy $App ""
  StrCpy $R2 0
  Call FindInUninstall
  StrCmp $App "" 0 +3
  StrCpy $R2 1
  Call FindInUninstall
  !insertmacro TryDir "$LOCALAPPDATA\Cypher"
  !insertmacro TryDir "$LOCALAPPDATA\com.cypher.desktop"
  !insertmacro TryDir "$LOCALAPPDATA\Programs\Cypher"
  !insertmacro TryDir "$PROGRAMFILES64\Cypher"
  !insertmacro TryDir "$PROGRAMFILES\Cypher"
  StrCmp $App "" 0 found
    MessageBox MB_ICONSTOP "Cypher не найден. Сначала установите Cypher ${FROM}." /SD IDOK
    SetErrorLevel 2
    Quit
  found:
  IfFileExists "$App\python\python.exe" +4
    MessageBox MB_ICONSTOP "В установке Cypher нет python\python.exe. Обновление отменено." /SD IDOK
    SetErrorLevel 2
    Quit

  nsExec::ExecToLog '"$App\python\python.exe" "$PLUGINSDIR\apply_patch.py" --app "$App" --payload "$PLUGINSDIR\payload.zip" --result "$PLUGINSDIR\result.txt"'
  Pop $0
  StrCpy $1 ""
  ClearErrors
  FileOpen $2 "$PLUGINSDIR\result.txt" r
  IfErrors +3
    FileRead $2 $1 1023
    FileClose $2
  StrCpy $3 $1 16
  StrCmp $3 "Update installed" ok
    StrCmp $1 "" 0 +2
      StrCpy $1 "Update failed: no result (code $0)"
    MessageBox MB_ICONSTOP "$1" /SD IDOK
    SetErrorLevel 1
    Quit
  ok:
  Exec '"$App\Cypher.exe"'
SectionEnd
