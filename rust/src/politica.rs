//! Regras da travessia de borda (porta da parte de `politica.py` que o cliente
//! usa: `decidir`). As opcoes chegam do servidor no `config` e em `opcoes`.

use serde_json::Value;

/// Ate' onde, ao longo da aresta, conta como canto: 4% do comprimento.
pub const FRACAO_DO_CANTO: f64 = 0.04;

#[derive(Debug, Clone)]
pub struct Politica {
    pub troca_ligada: bool,
    pub bloquear_cantos: bool,
    pub modificador: String,
    pub ignorar_tela_cheia: bool,
    pub liberados: Vec<String>,
    pub bloquear_protetor: bool,
    pub compartilhar_clipboard: bool,
}

impl Default for Politica {
    fn default() -> Self {
        Politica {
            troca_ligada: true,
            bloquear_cantos: false,
            modificador: "nenhum".into(),
            ignorar_tela_cheia: false,
            liberados: Vec::new(),
            bloquear_protetor: false,
            compartilhar_clipboard: true,
        }
    }
}

fn como_bool(v: &Value) -> bool {
    match v {
        Value::Bool(b) => *b,
        Value::Null => false,
        Value::Number(n) => n.as_f64().map_or(false, |f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn como_lista(v: &Value) -> Vec<String> {
    let itens: Vec<String> = match v {
        Value::String(s) => s.replace(';', ",").split(',').map(str::to_string).collect(),
        Value::Array(a) => a
            .iter()
            .map(|i| match i {
                Value::String(s) => s.clone(),
                outro => outro.to_string(),
            })
            .collect(),
        _ => Vec::new(),
    };
    itens
        .into_iter()
        .map(|s| s.trim().to_lowercase())
        .filter(|s| !s.is_empty())
        .collect()
}

impl Politica {
    pub fn de_json(d: Option<&Value>) -> Self {
        let mut p = Politica::default();
        if let Some(d) = d {
            p.atualizar(d);
        }
        p
    }

    /// Aceita so' chaves conhecidas, convertidas para o tipo certo.
    pub fn atualizar(&mut self, d: &Value) {
        let Some(obj) = d.as_object() else { return };
        if let Some(v) = obj.get("troca_ligada") {
            self.troca_ligada = como_bool(v);
        }
        if let Some(v) = obj.get("bloquear_cantos") {
            self.bloquear_cantos = como_bool(v);
        }
        if let Some(v) = obj.get("modificador") {
            self.modificador = v.as_str().unwrap_or("nenhum").to_string();
        }
        if let Some(v) = obj.get("ignorar_tela_cheia") {
            self.ignorar_tela_cheia = como_bool(v);
        }
        if let Some(v) = obj.get("liberados") {
            self.liberados = como_lista(v);
        }
        if let Some(v) = obj.get("bloquear_protetor") {
            self.bloquear_protetor = como_bool(v);
        }
        if let Some(v) = obj.get("compartilhar_clipboard") {
            self.compartilhar_clipboard = como_bool(v);
        }
        if !["nenhum", "shift", "ctrl"].contains(&self.modificador.as_str()) {
            self.modificador = "nenhum".into();
        }
    }

    /// `""` se pode trocar; senao o motivo (curto, para o registro). `mods` e' o
    /// que esta' apertado no teclado de quem comanda.
    pub fn decidir(&self, rel: f64, cheia: bool, exe: &str, mods: &[&str]) -> String {
        if !self.troca_ligada {
            return "troca pela borda desligada".into();
        }
        if self.bloquear_cantos && (rel < FRACAO_DO_CANTO || rel > 1.0 - FRACAO_DO_CANTO) {
            return "canto da tela".into();
        }
        if self.ignorar_tela_cheia && cheia && !self.liberados.contains(&exe.to_lowercase()) {
            let nome = if exe.is_empty() { "desconhecido" } else { exe };
            return format!("aplicativo em tela cheia ({nome})");
        }
        if self.modificador != "nenhum" && !mods.contains(&self.modificador.as_str()) {
            let mut m = self.modificador.clone();
            m[..1].make_ascii_uppercase();
            return format!("falta apertar {m}");
        }
        String::new()
    }
}

#[cfg(test)]
mod testes {
    use super::*;
    use serde_json::json;

    #[test]
    fn padrao_deixa_trocar() {
        assert_eq!(Politica::default().decidir(0.5, false, "", &[]), "");
    }

    #[test]
    fn troca_desligada_e_canto_e_tela_cheia() {
        let p = Politica::de_json(Some(&json!({"troca_ligada": false})));
        assert_eq!(p.decidir(0.5, false, "", &[]), "troca pela borda desligada");

        let p = Politica::de_json(Some(&json!({"bloquear_cantos": true})));
        assert_eq!(p.decidir(0.01, false, "", &[]), "canto da tela");
        assert_eq!(p.decidir(0.99, false, "", &[]), "canto da tela");
        assert_eq!(p.decidir(0.5, false, "", &[]), "");

        let p = Politica::de_json(Some(&json!({"ignorar_tela_cheia": true, "liberados": "Mstsc.exe; jogo.exe"})));
        assert_eq!(p.decidir(0.5, true, "chrome.exe", &[]), "aplicativo em tela cheia (chrome.exe)");
        assert_eq!(p.decidir(0.5, true, "mstsc.exe", &[]), "");
        assert_eq!(p.decidir(0.5, false, "chrome.exe", &[]), "");
    }

    #[test]
    fn modificador_exige_a_tecla() {
        let p = Politica::de_json(Some(&json!({"modificador": "shift"})));
        assert_eq!(p.decidir(0.5, false, "", &[]), "falta apertar Shift");
        assert_eq!(p.decidir(0.5, false, "", &["shift"]), "");
        let p = Politica::de_json(Some(&json!({"modificador": "bobagem"})));
        assert_eq!(p.modificador, "nenhum");
    }
}
