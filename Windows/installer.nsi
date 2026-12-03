Unicode True
!include "LogicLib.nsh"
!include "x64.nsh"
Name "听译字幕"
OutFile "${BUILD}/安装听译字幕.exe"
Icon "${BUILD}/tingyi.ico"
UninstallIcon "${BUILD}/tingyi.ico"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\TingyiStudio"
SetCompressor zlib
AutoCloseWindow true
ShowInstDetails nevershow
ShowUninstDetails nevershow
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles
LoadLanguageFile "${NSISDIR}/Contrib/Language files/SimpChinese.nlf"
Caption "安装听译字幕"
UninstallCaption "卸载听译字幕"
BrandingText "听译字幕 1.6.1"
VIProductVersion "1.6.1.0"
VIAddVersionKey "ProductName" "听译字幕"
VIAddVersionKey "FileDescription" "听译字幕 Windows x64 安装程序"
VIAddVersionKey "FileVersion" "1.6.1"
VIAddVersionKey "LegalCopyright" "听译字幕"
!define UNINSTALL "Software\Microsoft\Windows\CurrentVersion\Uninstall\TingyiStudio"
Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "听译字幕需要 64 位 Windows。"
    Abort
  ${EndIf}
FunctionEnd
Section "听译字幕"
  SetShellVarContext current
  SetOutPath "$INSTDIR"
  ClearErrors
  File /r "${BUILD}/payload/*"
  IfErrors 0 +3
    MessageBox MB_ICONSTOP "安装未完成。请退出正在运行的听译字幕，确认剩余空间，然后重试。" /SD IDOK
    Abort
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateShortCut "$SMPROGRAMS\听译字幕.lnk" "$INSTDIR\TingyiStudio.exe"
  CreateShortCut "$DESKTOP\听译字幕.lnk" "$INSTDIR\TingyiStudio.exe"
  WriteRegStr HKCU "${UNINSTALL}" "DisplayName" "听译字幕"
  WriteRegStr HKCU "${UNINSTALL}" "DisplayVersion" "1.6.1"
  WriteRegStr HKCU "${UNINSTALL}" "DisplayIcon" "$INSTDIR\TingyiStudio.exe"
  WriteRegStr HKCU "${UNINSTALL}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKCU "${UNINSTALL}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL}" "NoRepair" 1
SectionEnd
Function .onInstSuccess
  IfSilent done
  Exec '"$INSTDIR\TingyiStudio.exe"'
  done:
FunctionEnd
Section "Uninstall"
  SetShellVarContext current
  Delete "$SMPROGRAMS\听译字幕.lnk"
  Delete "$DESKTOP\听译字幕.lnk"
  DeleteRegKey HKCU "${UNINSTALL}"
  !include "${BUILD}/remove-files.nsh"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
