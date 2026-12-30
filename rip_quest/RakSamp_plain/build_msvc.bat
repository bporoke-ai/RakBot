@echo off
REM RakSAMP (plain SA-MP client) MSVC 32-bit build. Native toolchain for RakSAMP (avoids mingw porting bugs).
REM Auto-locates VS Build Tools via vswhere, sets x86 env, compiles the client source set, links.
setlocal EnableDelayedExpansion
cd /d "%~dp0"
if not defined RAKSAMP_OUT set "RAKSAMP_OUT=raksamp_plain.exe"

REM --- locate Visual Studio (Build Tools or full) ---
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if not exist "%VSWHERE%" (echo [ERR] vswhere not found - is VS Build Tools installed? & exit /b 1)
for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSPATH=%%i"
if "%VSPATH%"=="" (echo [ERR] VC++ tools not found & exit /b 1)
echo [*] VS: %VSPATH%
call "%VSPATH%\VC\Auxiliary\Build\vcvarsall.bat" x86
if errorlevel 1 (echo [ERR] vcvarsall failed & exit /b 1)

set "INC=/Iraknet /Iraknet\SAMP /Icommon /Iclient\src /Itinyxml /Iserver\src"
set "DEF=/DWIN32 /D_WIN32_WINNT=0x0601 /DRAKSAMP_CLIENT /D_CRT_SECURE_NO_WARNINGS /D_WINSOCK_DEPRECATED_NO_WARNINGS"
set "CFLAGS=/nologo /O2 /MT /EHsc /w %DEF% %INC%"

if not exist obj mkdir obj

set RAKNET=AsynchronousFileIO BitStream BitStream_NoTemplate CheckSum DS_ByteQueue DS_HuffmanEncodingTree DS_Table DataBlockEncryptor DataCompressor EncodeClassName GetTime InternalPacketPool LinuxStrings NetworkIDGenerator NetworkTypes PluginInterface RPCMap RakClient RakNetStatistics RakNetworkFactory RakPeer RakSleep Rand ReliabilityLayer SHA1 SimpleMutex SocketLayer StringCompressor StringTable SystemAddressList TableSerializer _findfirst rakserver rijndael
set SAMP=SAMPRPC samp_auth samp_netencr
set CLIENT=cmds console localplayer main math_stuff misc_funcs netgame netrpc rcon window xmlsets
set TINY=tinystr tinyxml tinyxmlerror tinyxmlparser

set OBJS=
echo [*] compiling raknet...
for %%f in (%RAKNET%) do (cl %CFLAGS% /c raknet\%%f.cpp /Foobj\%%f.obj >nul || (echo [ERR] raknet\%%f.cpp & exit /b 1)) & set "OBJS=!OBJS! obj\%%f.obj"
echo [*] compiling SAMP...
for %%f in (%SAMP%) do (cl %CFLAGS% /c raknet\SAMP\%%f.cpp /Foobj\%%f.obj >nul || (echo [ERR] %%f & exit /b 1)) & set "OBJS=!OBJS! obj\%%f.obj"
echo [*] compiling tinyxml...
for %%f in (%TINY%) do (cl %CFLAGS% /c tinyxml\%%f.cpp /Foobj\%%f.obj >nul || (echo [ERR] %%f & exit /b 1)) & set "OBJS=!OBJS! obj\%%f.obj"
echo [*] compiling common...
cl %CFLAGS% /c common\common.cpp /Foobj\common.obj >nul || (echo [ERR] common & exit /b 1)
set "OBJS=!OBJS! obj\common.obj"
echo [*] compiling client...
for %%f in (%CLIENT%) do (cl %CFLAGS% /c client\src\%%f.cpp /Foobj\%%f.obj >nul || (echo [ERR] client\%%f.cpp & exit /b 1)) & set "OBJS=!OBJS! obj\%%f.obj"

echo [*] compiling resource...
rc /nologo /fo obj\res.res client\src\RakSAMPClient.rc

echo [*] linking...
link /nologo /SUBSYSTEM:WINDOWS /MAP:raksamp_plain.map /OUT:!RAKSAMP_OUT! !OBJS! obj\res.res ws2_32.lib comctl32.lib gdi32.lib user32.lib winmm.lib ole32.lib oleaut32.lib wininet.lib shell32.lib advapi32.lib || (echo [ERR] link failed & exit /b 1)
echo [OK] built !RAKSAMP_OUT!
endlocal

