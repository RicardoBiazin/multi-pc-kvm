@echo off
rem ============================================================================
rem  Multi PC - KVM : instala (ou muda) o programa para Arquivos de Programas.
rem
rem  O inicio automatico roda o MultiPC-KVM.exe como SYSTEM. Numa pasta que um
rem  usuario comum altera, qualquer programa dele pode trocar o .exe e virar
rem  SYSTEM. Em Arquivos de Programas so' Administrador altera.
rem
rem  Ponha este .bat ao lado do MultiPC-KVM.exe (2.11.0 ou mais novo), em
rem  qualquer pasta, e de' dois cliques. Ele acha sozinho a instalacao que ja'
rem  existe neste PC e leva a configuracao, a contagem de uso, o agente em Rust,
rem  o Firewall e o inicio automatico. Se nao der certo, volta tudo como estava.
rem ============================================================================

setlocal
cd /d "%~dp0"

openfiles >nul 2>&1
if errorlevel 1 (
    echo Pedindo elevacao...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" >nul 2>&1
    if errorlevel 1 (
        echo.
        echo NAO consegui pedir elevacao. Clique neste arquivo com o botao direito
        echo e escolha "Executar como administrador".
        echo.
        pause
    )
    exit /b
)

echo.
echo === Multi PC - KVM : instalando em Arquivos de Programas ===
echo.

if not exist "MultiPC-KVM.exe" (
    echo Nao achei o MultiPC-KVM.exe nesta pasta:
    echo   %CD%
    echo.
    pause
    exit /b 1
)

echo Leva cerca de um minuto. O teclado e o mouse compartilhados param nesse
echo tempo e voltam sozinhos. No fim aparece uma mensagem com o resultado.
echo.
start "" /wait "MultiPC-KVM.exe" --instalar
if errorlevel 1 (
    echo NAO instalou. O motivo esta' no multipc-kvm-instalacao.log desta pasta.
    echo.
    pause
    exit /b 1
)
echo Pronto.
echo.
exit /b 0
