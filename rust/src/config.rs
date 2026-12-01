//! Le o `config.json` do Multi PC - KVM (o MESMO arquivo do programa em Python,
//! gravado pela janela). O agente em Rust so' le': quem escreve e' a janela.

use std::env;
use std::path::{Path, PathBuf};

use serde_json::Value;

use crate::protocolo::PORTA_PADRAO;

const APP_ARQUIVO: &str = "MultiPC-KVM";

#[derive(Debug, Clone, PartialEq)]
pub struct Pc {
    pub nome: String,
    pub ip: String,
    pub coluna: i64,
    pub linha: i64,
    pub servidor: bool,
}

impl Pc {
    fn de_json(d: &Value) -> Option<Pc> {
        Some(Pc {
            nome: d.get("nome")?.as_str()?.trim().to_string(),
            ip: d.get("ip").and_then(Value::as_str).unwrap_or("").trim().to_string(),
            coluna: d.get("coluna").and_then(Value::as_i64).unwrap_or(0),
            linha: d.get("linha").and_then(Value::as_i64).unwrap_or(0),
            servidor: d.get("servidor").and_then(Value::as_bool).unwrap_or(false),
        })
    }
}

#[derive(Debug, Clone)]
pub struct Config {
    pub este_pc: String,
    pub porta: u16,
    pub chave: String,
    pub pcs: Vec<Pc>,
    pub opcoes: Value,
}

impl Config {
    pub fn de_json(d: &Value) -> Result<Config, String> {
        let chave = d.get("chave").and_then(Value::as_str).unwrap_or("").to_string();
        if chave.is_empty() {
            return Err("config sem 'chave'".into());
        }
        let este_pc = d.get("este_pc").and_then(Value::as_str).unwrap_or("").to_string();
        if este_pc.is_empty() {
            return Err("config sem 'este_pc'".into());
        }
        let porta = d
            .get("porta")
            .and_then(Value::as_u64)
            .and_then(|p| u16::try_from(p).ok())
            .unwrap_or(PORTA_PADRAO);
        let pcs = d
            .get("pcs")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Pc::de_json).collect())
            .unwrap_or_default();
        Ok(Config { este_pc, porta, chave, pcs, opcoes: d.get("opcoes").cloned().unwrap_or(Value::Null) })
    }

    pub fn carregar(caminho: &Path) -> Result<Config, String> {
        let texto = std::fs::read_to_string(caminho)
            .map_err(|e| format!("nao consegui ler {}: {e}", caminho.display()))?;
        // O Python grava UTF-8, as vezes com BOM (PowerShell).
        let texto = texto.trim_start_matches('\u{feff}');
        let json: Value =
            serde_json::from_str(texto).map_err(|e| format!("{} nao e' JSON valido: {e}", caminho.display()))?;
        Config::de_json(&json)
    }

    pub fn servidor(&self) -> Option<&Pc> {
        self.pcs.iter().find(|p| p.servidor)
    }
}

/// Mesma regra de `configuracao.caminho_config`: ao lado do executavel se ja'
/// existir, senao em `%APPDATA%\MultiPC-KVM\config.json`.
pub fn caminho_padrao() -> PathBuf {
    if let Ok(exe) = env::current_exe() {
        if let Some(pasta) = exe.parent() {
            let ao_lado = pasta.join("config.json");
            if ao_lado.exists() {
                return ao_lado;
            }
        }
    }
    let base = env::var_os("APPDATA").map(PathBuf::from).unwrap_or_else(|| PathBuf::from("."));
    base.join(APP_ARQUIVO).join("config.json")
}

#[cfg(test)]
mod testes {
    use super::*;
    use serde_json::json;

    #[test]
    fn le_o_config_do_python() {
        let c = Config::de_json(&json!({
            "este_pc": "esq", "porta": 24810, "chave": "abc",
            "pcs": [
                {"nome": "dir", "ip": "192.168.0.2", "coluna": 2, "linha": 1, "servidor": true},
                {"nome": "esq", "ip": "192.168.0.3", "coluna": 1, "linha": 1}
            ]
        }))
        .unwrap();
        assert_eq!(c.servidor().unwrap().ip, "192.168.0.2");
        assert_eq!(c.pcs.len(), 2);
        assert!(!c.pcs[1].servidor);
    }

    #[test]
    fn sem_chave_ou_nome_e_erro() {
        assert!(Config::de_json(&json!({"este_pc": "x"})).is_err());
        assert!(Config::de_json(&json!({"chave": "x"})).is_err());
    }
}
