@echo off
rem ============================================================================
rem  Multi PC - KVM : liga o agente em Rust na TELA DE BLOQUEIO (opt-in).
rem
rem  Poe  "agente_rust": true  no config.json ao lado deste .bat. O supervisor
rem  le' o config a cada vez que lanca o agente: vale na proxima troca de desktop
rem  (bloquear a tela), sem reiniciar nada.
rem
rem  Precisa do MultiPC-KVM.exe 2.9.0 ou mais novo e do kvm-agente.exe nesta
rem  mesma pasta. So' vale na tela de bloqueio e num PC que NAO e' o servidor;
rem  em qualquer duvida o agente de sempre (Python) continua valendo.
rem
rem  Para desligar:  desativar-agente-rust.bat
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
echo === Multi PC - KVM : agente em Rust na tela de bloqueio ===
echo.

if not exist "kvm-agente.exe" (
    echo Nao achei o kvm-agente.exe nesta pasta:
    echo   %CD%
    echo Baixe-o do Release do Multi PC - KVM e ponha ao lado do MultiPC-KVM.exe.
    echo.
    pause
    exit /b 1
)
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
  "if ($c -match '\"agente_rust\"\s*:') { $n = $c -replace '\"agente_rust\"\s*:\s*(true|false)', '\"agente_rust\": true' } else { $n = $c -replace '^(\s*)\{', '$1{\"agente_rust\": true,' };" ^
  "$null = ($n.TrimStart([char]0xFEFF) | ConvertFrom-Json);" ^
  "[IO.File]::WriteAllText($p, $n, (New-Object Text.UTF8Encoding($false)));" ^
  "Write-Host 'config.json: agente_rust = true'"
if errorlevel 1 (
    echo.
    echo NAO consegui alterar o config.json. Nada foi mudado.
    echo.
    pause
    exit /b 1
)

echo.
echo Pronto. Agora BLOQUEIE a tela (Win+L) e desbloqueie.
echo O agente em Rust deixa o log ao lado do MultiPC-KVM.exe:
echo   multipc-kvm-NOME-DESTE-PC-agente-rust.log
echo.
if not "%KVM_SEM_ELEVACAO%"=="1" pause
exit /b 0
