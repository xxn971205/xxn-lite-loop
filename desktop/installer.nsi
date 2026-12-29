Unicode True
RequestExecutionLevel user
Name "Lite Loop"
Icon "assets\icon.ico"
UninstallIcon "assets\icon.ico"
OutFile "build\Lite-Loop-x64.exe"
InstallDir "$LOCALAPPDATA\Programs\Lite Loop"
SetCompressor /SOLID lzma
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles
Section
  SetOutPath "$INSTDIR"
  File /r "build\win32-x64\*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateShortcut "$SMPROGRAMS\Lite Loop.lnk" "$INSTDIR\Lite Loop.exe" "" "$INSTDIR\icon.ico" 0
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LiteLoop" "DisplayName" "Lite Loop"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LiteLoop" "DisplayIcon" "$INSTDIR\icon.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LiteLoop" "UninstallString" '"$INSTDIR\Uninstall.exe"'
SectionEnd
Section "Uninstall"
  Delete "$SMPROGRAMS\Lite Loop.lnk"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LiteLoop"
  !include "build\remove.nsh"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
