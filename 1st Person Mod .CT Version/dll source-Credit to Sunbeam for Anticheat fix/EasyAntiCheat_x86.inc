
include \masm32\include\windows.inc
include \masm32\include\kernel32.inc
includelib \masm32\lib\kernel32.lib
;include \masm32\include\user32.inc
;includelib \masm32\lib\user32.lib
include \masm32\include\shlwapi.inc
includelib \masm32\lib\shlwapi.lib
include \masm32\macros\macros.asm
include \masm32\macros\macros.inc
;includelib \pellesc\lib\crt.lib ;Pelle's CRT static library

;wcsstr PROTO C :DWORD,:DWORD

.data

lpProcessInformation PROCESS_INFORMATION <>
lpStartupInfo STARTUPINFO <>

szDllLoaded         db "EasyAntiCheat_x86 loaded.",0
szDllUnloaded       db "EasyAntiCheat_x86 unloaded.",0

A2WDAT "steam", wszSteam
dw 0
A2WDAT "uplay", wszUPlay
dw 0
A2WDAT " -uplay_steam_mode", szCmdLineSteam
dw 0
A2WDAT " -uplay", szCmdLineUPlay
dw 0
A2WDAT " -eacc -eac-nop-loaded", szCmdExtra
dw 0
szDblQuote dw """",0
szlpCommandLine dw """",0
