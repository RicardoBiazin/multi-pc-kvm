@echo off
rem ============================================================================
rem  Multi PC - KVM : DESLIGA o agente em Rust na tela de bloqueio.
rem
rem  Poe  "agente_rust": false  no config.json ao lado deste .bat: a tela de
rem  bloqueio volta ao agente de sempre (Python) na proxima troca de desktop.
rem
rem  Para ligar de novo:  ativar-agente-rust.bat
rem  Pede Administrador sozinho: o config.json tem permissao restrita.
rem ============================================================================

setlocal
cd /d "%~dp0"

rem -- KVM_SEM_ELEVACAO=1 so' para testar este .bat sem a janela do UAC.
if not "%KVM_SEM_ELEVACAO%"=="1" (
    openfiles >nul 2>&1
    if errorlevel 1 (
        echo Pedindo elevacao...
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" >nul 2>&1
        if errorlevel 1 (
            echo.
            echo NAO consegui pedir elevacao. Abra o Prompt de Comando como Administrador
            echo e rode este arquivo de novo.
            echo.
            pause
        )
        exit /b
    )
)

echo.
echo === Multi PC - KVM : desligando o agente em Rust ===
echo.

if not exist "config.json" (
    echo Nao achei o config.json nesta pasta. O inicio automatico le' o config
    echo daqui; abra o MultiPC-KVM.exe e marque "Iniciar com o Windows".
    echo.
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='Stop';" ^
  "$p = Join-Path (Get-Location) 'config.json';" ^
  "$c = [IO.File]::ReadAllText($p);" ^
  "$null = ($c.TrimStart([char]0xFEFF) | ConvertFrom-Json);" ^
  "if ($c -match '\"agente_rust\"\s*:') { $n = $c -replace '\"agente_rust\"\s*:\s*(true|false)', '\"agente_rust\": false' } else { $n = $c -replace '^(\s*)\{', '$1{\"agente_rust\": false,' };" ^
  "$null = ($n.TrimStart([char]0xFEFF) | ConvertFrom-Json);" ^
  "[IO.File]::WriteAllText($p, $n, (New-Object Text.UTF8Encoding($false)));" ^
  "Write-Host 'config.json: agente_rust = false'"
if errorlevel 1 (
    echo.
    echo NAO consegui alterar o config.json. Nada foi mudado.
    echo.
    pause
    exit /b 1
)

echo.
echo Pronto. Na proxima vez que a tela bloquear, volta o agente de sempre (Python).
echo.
if not "%KVM_SEM_ELEVACAO%"=="1" pause
exit /b 0
