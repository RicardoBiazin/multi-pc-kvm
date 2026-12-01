//! O desktop que recebe o teclado e o mouse (Default, Winlogon, Screen-saver) e a
//! trava de instancia unica. Porta de `sessao_win.desktop_de_entrada` /
//! `meu_desktop` e de `servico.rodar_agente` / `motor._tomar_a_trava`.
//!
//! Hook e SendInput valem para UM desktop so': quando a tela bloqueia (ou
//! desbloqueia), quem atende o desktop novo tem de ser um processo novo. O agente
//! percebe a troca, anota o nome do desktop novo no "bilhete" e sai com
//! [`SAIDA_TROCOU_DESKTOP`]; o supervisor (Python) o relanca la'.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::Duration;

use windows_sys::Win32::Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE};
use windows_sys::Win32::System::StationsAndDesktops::{
    CloseDesktop, GetThreadDesktop, GetUserObjectInformationW, OpenInputDesktop, UOI_NAME,
};
use windows_sys::Win32::System::Threading::{CreateMutexW, GetCurrentThreadId, ReleaseMutex};

use crate::{aviso, info};

/// O mesmo codigo de `sessao_win.SAIDA_TROCOU_DESKTOP`.
pub const SAIDA_TROCOU_DESKTOP: i32 = 20;
/// O mesmo codigo que o agente Python devolve quando outro motor tem a trava.
pub const SAIDA_JA_RODANDO: i32 = 3;
/// O mesmo intervalo de `servico.INTERVALO_DE_VIGIA`.
const INTERVALO_DE_VIGIA: Duration = Duration::from_millis(300);
/// Global e nao Local: o agente roda na sessao 0 como SYSTEM e a janela na sessao
/// do usuario -- num nome local eles nao se veriam.
const TRAVA: &str = "Global\\MultiPCKVM-motor";

fn nome_do(h: HANDLE) -> Option<String> {
    let mut buf = [0u16; 256];
    let mut usado = 0u32;
    // SAFETY: `buf` tem 256 u16 = 512 bytes, o tamanho informado.
    let ok = unsafe { GetUserObjectInformationW(h, UOI_NAME, buf.as_mut_ptr() as *mut _, 512, &mut usado) };
    if ok == 0 {
        return None;
    }
    let n = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    Some(String::from_utf16_lossy(&buf[..n]))
}

/// Nome do desktop que esta' recebendo teclado e mouse AGORA. `None` quando nem da'
/// para abrir -- acontece por um instante no meio da troca, e a resposta certa ali
/// e' esperar, nao relancar.
pub fn desktop_de_entrada() -> Option<String> {
    // SAFETY: sem ponteiros; o handle e' fechado abaixo.
    let h = unsafe { OpenInputDesktop(0, 0, 0x2000_0000) }; // MAXIMUM_ALLOWED
    if h.is_null() {
        return None;
    }
    let nome = nome_do(h);
    // SAFETY: `h` veio do OpenInputDesktop acima.
    unsafe { CloseDesktop(h) };
    nome
}

pub fn meu_desktop() -> Option<String> {
    // SAFETY: GetThreadDesktop devolve um handle que NAO se fecha.
    let h = unsafe { GetThreadDesktop(GetCurrentThreadId()) };
    if h.is_null() { None } else { nome_do(h) }
}

/// Onde o agente le' "qual e' o desktop de entrada". Trait para o teste poder
/// mexer nele sem bloquear a tela de quem esta' na maquina.
pub trait FonteDeDesktop: Send + Sync {
    fn entrada(&self) -> Option<String>;
}

pub struct FonteReal;

impl FonteDeDesktop for FonteReal {
    fn entrada(&self) -> Option<String> {
        desktop_de_entrada()
    }
}

/// So' em `--simular`: o "desktop de entrada" e' o conteudo de um arquivo.
pub struct FonteEmArquivo(pub PathBuf);

impl FonteDeDesktop for FonteEmArquivo {
    fn entrada(&self) -> Option<String> {
        std::fs::read_to_string(&self.0).ok().map(|t| t.trim().to_string()).filter(|t| !t.is_empty())
    }
}

/// Decide se o desktop de entrada deixou de ser o nosso: `Some(novo)` se sim. Em
/// qualquer duvida (um dos dois desconhecido, o instante da troca) nao conclui nada.
pub fn trocou(meu: Option<&str>, entrada: Option<&str>) -> Option<String> {
    match (meu, entrada) {
        (Some(m), Some(e)) if !e.eq_ignore_ascii_case(m) => Some(e.to_string()),
        _ => None,
    }
}

/// Anota o desktop novo para o supervisor (ele nao consegue le'-lo sozinho: da'
/// sessao 0 nao abre o desktop de entrada).
pub fn gravar_bilhete(bilhete: &Path, nome: &str) -> std::io::Result<()> {
    std::fs::write(bilhete, nome)
}

/// Vigia o desktop de entrada. Ao ver a troca: grava o bilhete, registra o codigo de
/// saida em `saida` e levanta `parar` -- o laco do cliente acorda e o `main` sai com
/// o codigo. Devolve a thread.
pub fn vigiar(
    meu: Option<String>,
    fonte: Arc<dyn FonteDeDesktop>,
    bilhete: Option<PathBuf>,
    parar: Arc<AtomicBool>,
    saida: Arc<AtomicI32>,
) -> JoinHandle<()> {
    thread::Builder::new()
        .name("vigia-desktop".into())
        .spawn(move || {
            while !parar.load(Ordering::SeqCst) {
                thread::sleep(INTERVALO_DE_VIGIA);
                if let Some(novo) = trocou(meu.as_deref(), fonte.entrada().as_deref()) {
                    info!("desktop", "o desktop de entrada virou {novo}; saindo para nascer la'");
                    match &bilhete {
                        Some(b) => {
                            if let Err(e) = gravar_bilhete(b, &novo) {
                                aviso!("desktop", "nao consegui gravar o desktop alvo em {}: {e}", b.display());
                            }
                        }
                        None => aviso!("desktop", "sem --bilhete: o supervisor nao saberia para onde ir"),
                    }
                    saida.store(SAIDA_TROCOU_DESKTOP, Ordering::SeqCst);
                    parar.store(true, Ordering::SeqCst);
                    return;
                }
            }
        })
        .expect("thread do vigia de desktop")
}

/// Mutex de instancia unica, o MESMO do motor em Python: dois motores nesta maquina
/// instalam dois jogos de hooks e disputam a porta.
pub struct Trava(HANDLE);

// SAFETY: um HANDLE de mutex pode ser usado de qualquer thread; so' e' liberado no Drop.
unsafe impl Send for Trava {}

impl Trava {
    /// `Err(())` se outro processo ja' a tem. Se nem der para criar o mutex (sem
    /// permissao no namespace Global) seguimos: e' uma trava, nao um requisito.
    #[allow(clippy::result_unit_err)]
    pub fn tomar() -> Result<Option<Trava>, ()> {
        Trava::tomar_nome(TRAVA)
    }

    #[allow(clippy::result_unit_err)]
    fn tomar_nome(nome: &str) -> Result<Option<Trava>, ()> {
        let nome: Vec<u16> = nome.encode_utf16().chain(Some(0)).collect();
        // SAFETY: `nome` termina em zero e vive durante a chamada.
        let h = unsafe { CreateMutexW(std::ptr::null(), 1, nome.as_ptr()) };
        if h.is_null() {
            aviso!("desktop", "nao consegui criar a trava de instancia unica");
            return Ok(None);
        }
        // SAFETY: logo apos a chamada, na mesma thread.
        if unsafe { GetLastError() } == ERROR_ALREADY_EXISTS {
            // SAFETY: `h` e' nosso.
            unsafe { CloseHandle(h) };
            return Err(());
        }
        Ok(Some(Trava(h)))
    }
}

impl Drop for Trava {
    fn drop(&mut self) {
        // SAFETY: o handle e' nosso; so' ReleaseMutex se esta thread for a dona.
        unsafe {
            ReleaseMutex(self.0);
            CloseHandle(self.0);
        }
    }
}

#[cfg(test)]
mod testes {
    use super::*;

    #[test]
    fn trocou_so_quando_ambos_conhecidos_e_diferentes() {
        assert_eq!(trocou(Some("Default"), Some("Winlogon")), Some("Winlogon".into()));
        assert_eq!(trocou(Some("Default"), Some("default")), None);
        assert_eq!(trocou(None, Some("Winlogon")), None);
        assert_eq!(trocou(Some("Default"), None), None);
    }

    #[test]
    fn desktop_real_da_sessao_interativa_e_conhecido() {
        // Numa sessao interativa a entrada e' "Default" e o nosso desktop tambem.
        // (Fora de uma, os dois podem ser None: nao e' falha.)
        if let (Some(m), Some(e)) = (meu_desktop(), desktop_de_entrada()) {
            assert!(!m.is_empty() && !e.is_empty());
        }
    }

    #[test]
    fn vigia_grava_o_bilhete_e_pede_a_saida_20() {
        let dir = std::env::temp_dir().join(format!("kvm-desk-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let entrada = dir.join("entrada.txt");
        std::fs::write(&entrada, "Default").unwrap();
        let (parar, saida) = (Arc::new(AtomicBool::new(false)), Arc::new(AtomicI32::new(0)));
        let f = vigiar(Some("Default".into()), Arc::new(FonteEmArquivo(entrada.clone())), Some(dir.join("b.txt")), parar.clone(), saida.clone());
        thread::sleep(Duration::from_millis(700));
        assert!(!parar.load(Ordering::SeqCst), "mesmo desktop: nada acontece");
        std::fs::write(&entrada, "Winlogon").unwrap();
        f.join().unwrap();
        assert_eq!(saida.load(Ordering::SeqCst), SAIDA_TROCOU_DESKTOP);
        assert_eq!(std::fs::read_to_string(dir.join("b.txt")).unwrap(), "Winlogon");
    }

    #[test]
    fn a_trava_exclui_o_segundo_e_libera_ao_soltar() {
        // Nome PROPRIO do teste: nunca a trava de producao, que o KVM em uso nesta
        // maquina poderia estar tentando tomar.
        let nome = format!("Local\\kvm-teste-trava-{}", std::process::id());
        let t = Trava::tomar_nome(&nome).unwrap().expect("criou");
        assert!(Trava::tomar_nome(&nome).is_err(), "o segundo nao consegue");
        drop(t);
        assert!(Trava::tomar_nome(&nome).is_ok(), "solta ao dropar");
    }
}
