//! `%APPDATA%` de quem esta' logado no console, visto de um agente SYSTEM.
//! Porta de `sessao_win.appdata_do_usuario_do_console`.
//!
//! O agente do inicio automatico roda como SYSTEM, e o `%APPDATA%` de SYSTEM e'
//! `C:\Windows\system32\config\systemprofile\AppData\Roaming` -- pasta que o
//! usuario logado nao consegue nem ler. Arquivos colados de um PC para o outro
//! chegavam ali, o clipboard recebia esses caminhos, e colar no Explorador dava
//! acesso negado sem uma linha de erro. Devolve `None` quando nao da' para saber
//! (sem sessao no console, ou sem o privilegio SE_TCB que o `WTSQueryUserToken`
//! exige -- o caso normal quando quem roda e' o proprio usuario, que ja' tem o
//! `%APPDATA%` certo).

use std::path::PathBuf;

use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
use windows_sys::Win32::System::Environment::{CreateEnvironmentBlock, DestroyEnvironmentBlock};
use windows_sys::Win32::System::RemoteDesktop::{WTSGetActiveConsoleSessionId, WTSQueryUserToken};
use windows_sys::Win32::UI::Shell::GetUserProfileDirectoryW;

const SEM_SESSAO: u32 = 0xFFFF_FFFF;

fn sessao_do_console() -> Option<u32> {
    // SAFETY: sem argumentos.
    let s = unsafe { WTSGetActiveConsoleSessionId() };
    if s == SEM_SESSAO || s == 0 { None } else { Some(s) }
}

pub fn appdata_do_usuario_do_console() -> Option<PathBuf> {
    let sessao = sessao_do_console()?;
    let mut token: HANDLE = std::ptr::null_mut();
    // SAFETY: `token` e' um HANDLE valido para o Windows escrever.
    if unsafe { WTSQueryUserToken(sessao, &mut token) } == 0 {
        return None;
    }
    let r = appdata_do_token(token);
    // SAFETY: `token` veio do WTSQueryUserToken acima.
    unsafe { CloseHandle(token) };
    r
}

fn appdata_do_token(token: HANDLE) -> Option<PathBuf> {
    // Pelo bloco de ambiente, e nao montando "perfil\AppData\Roaming" na mao: o
    // AppData pode estar redirecionado por politica de dominio.
    let mut bloco: *mut std::ffi::c_void = std::ptr::null_mut();
    // SAFETY: `bloco` e' ponteiro valido para o Windows preencher.
    if unsafe { CreateEnvironmentBlock(&mut bloco, token, 0) } != 0 {
        let mut achado = None;
        // SAFETY: o bloco e' uma lista de "NOME=valor\0" em UTF-16 terminada por "\0\0".
        unsafe {
            let mut p = bloco as *const u16;
            loop {
                let mut n = 0;
                while *p.add(n) != 0 {
                    n += 1;
                }
                if n == 0 {
                    break;
                }
                let entrada = String::from_utf16_lossy(std::slice::from_raw_parts(p, n));
                if let Some(v) = entrada.strip_prefix("APPDATA=") {
                    achado = Some(PathBuf::from(v));
                    break;
                }
                p = p.add(n + 1);
            }
            DestroyEnvironmentBlock(bloco);
        }
        if achado.is_some() {
            return achado;
        }
    }
    let mut buf = vec![0u16; 1024];
    let mut n = buf.len() as u32;
    // SAFETY: `buf` tem `n` unidades.
    if unsafe { GetUserProfileDirectoryW(token, buf.as_mut_ptr(), &mut n) } == 0 {
        return None;
    }
    let perfil = String::from_utf16_lossy(&buf[..(n as usize).saturating_sub(1)]);
    Some(PathBuf::from(perfil).join("AppData").join("Roaming"))
}
