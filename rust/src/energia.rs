//! Desligar, hibernar e cancelar: as acoes de energia que o KVM pede ao Windows.
//! Porta de `energia.py`: sempre pelo `shutdown.exe`, que o Windows entende de
//! qualquer processo (inclusive o agente SYSTEM). Desligar leva um prazo -- o aviso
//! na tela de cada PC --, e da' tempo de cancelar com `shutdown /a`; hibernar e'
//! imediato. Hibernar exige a hibernacao LIGADA (`powercfg /hibernate on`).
//!
//! DESTRUTIVO: o executor e' um trait ([`Executor`]) para os testes NUNCA
//! chamarem o `shutdown.exe` de verdade. O agente em `--simular` usa
//! [`ExecutorSimulado`], que so' escreve no log a linha de comando que rodaria.

use std::os::windows::process::CommandExt;
use std::process::Command;

pub const PRAZO_DE_DESLIGAR: u32 = 20; // s entre o aviso e o desligamento
const SEM_JANELA: u32 = 0x0800_0000; // CREATE_NO_WINDOW

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Acao {
    Desligar,
    Hibernar,
    Cancelar,
}

impl Acao {
    pub fn de_texto(t: &str) -> Option<Acao> {
        match t {
            "desligar" => Some(Acao::Desligar),
            "hibernar" => Some(Acao::Hibernar),
            "cancelar" => Some(Acao::Cancelar),
            _ => None,
        }
    }

    /// "desligando" / "hibernando" / "cancelando o desligamento de", para o log.
    pub fn verbo(self) -> &'static str {
        match self {
            Acao::Desligar => "desligando",
            Acao::Hibernar => "hibernando",
            Acao::Cancelar => "cancelando o desligamento de",
        }
    }

    pub fn nome(self) -> &'static str {
        match self {
            Acao::Desligar => "desligar",
            Acao::Hibernar => "hibernar",
            Acao::Cancelar => "cancelar",
        }
    }

    /// A linha de comando exata (a mesma do Python).
    pub fn comando(self) -> Vec<String> {
        let v = |a: &[&str]| a.iter().map(|s| s.to_string()).collect();
        match self {
            Acao::Desligar => vec![
                "shutdown.exe".into(),
                "/s".into(),
                "/t".into(),
                PRAZO_DE_DESLIGAR.to_string(),
                "/c".into(),
                format!("Multi PC - KVM: desligando todos os PCs em {PRAZO_DE_DESLIGAR} s. Para cancelar: shutdown /a"),
            ],
            Acao::Hibernar => v(&["shutdown.exe", "/h"]),
            Acao::Cancelar => v(&["shutdown.exe", "/a"]),
        }
    }
}

pub trait Executor: Send + Sync {
    /// `(deu certo, saida)`.
    fn rodar(&self, comando: &[String]) -> (bool, String);
}

pub struct ExecutorReal;

impl Executor for ExecutorReal {
    fn rodar(&self, comando: &[String]) -> (bool, String) {
        match Command::new(&comando[0]).args(&comando[1..]).creation_flags(SEM_JANELA).output() {
            Ok(o) => {
                let mut saida = String::from_utf8_lossy(&o.stdout).into_owned();
                saida.push_str(&String::from_utf8_lossy(&o.stderr));
                (o.status.success(), saida.trim().to_string())
            }
            Err(e) => (false, e.to_string()),
        }
    }
}

/// Nao roda nada: so' registra o que rodaria.
pub struct ExecutorSimulado;

impl Executor for ExecutorSimulado {
    fn rodar(&self, comando: &[String]) -> (bool, String) {
        crate::info!("simulado", "energia {}", comando.join(" "));
        (true, String::new())
    }
}

/// `(ok, texto)`; no Hibernar com erro, junta a dica da hibernacao desligada.
pub fn executar(a: Acao, ex: &dyn Executor) -> (bool, String) {
    let (ok, mut saida) = ex.rodar(&a.comando());
    if !ok && a == Acao::Hibernar {
        saida = format!("{saida} | A hibernacao pode estar desligada neste PC: rode 'powercfg /hibernate on' como Administrador.");
        saida = saida.trim_matches([' ', '|']).to_string();
    }
    (ok, saida)
}

#[cfg(test)]
mod testes {
    use super::*;
    use std::sync::Mutex;

    #[derive(Default)]
    struct Grava(Mutex<Vec<Vec<String>>>, bool);

    impl Executor for Grava {
        fn rodar(&self, c: &[String]) -> (bool, String) {
            self.0.lock().unwrap().push(c.to_vec());
            (!self.1, if self.1 { "erro".into() } else { String::new() })
        }
    }

    #[test]
    fn linhas_de_comando_iguais_as_do_python() {
        assert_eq!(Acao::Desligar.comando()[..5], ["shutdown.exe", "/s", "/t", "20", "/c"]);
        assert!(Acao::Desligar.comando()[5].starts_with("Multi PC - KVM: desligando todos os PCs em 20 s."));
        assert_eq!(Acao::Hibernar.comando(), ["shutdown.exe", "/h"]);
        assert_eq!(Acao::Cancelar.comando(), ["shutdown.exe", "/a"]);
    }

    #[test]
    fn so_conhece_as_tres_acoes() {
        assert_eq!(Acao::de_texto("hibernar"), Some(Acao::Hibernar));
        assert_eq!(Acao::de_texto("formatar"), None);
        assert_eq!(Acao::de_texto(""), None);
    }

    #[test]
    fn executar_usa_o_executor_e_poe_a_dica_na_hibernacao() {
        let g = Grava(Mutex::default(), true);
        let (ok, t) = executar(Acao::Hibernar, &g);
        assert!(!ok && t.contains("powercfg /hibernate on"));
        assert_eq!(g.0.lock().unwrap().len(), 1);
        let (ok, t) = executar(Acao::Desligar, &Grava(Mutex::default(), true));
        assert!(!ok && !t.contains("powercfg"));
    }
}
