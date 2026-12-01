//! Lado que RECEBE o cursor: posicao virtual, trava de entrada e saida por
//! aresta. Porta de `alvo.py`.
//!
//! Nao injeta nada e nao fala com a rede: so' guarda onde o cursor virtual esta'
//! e responde "saiu por tal aresta" ou "esta' neste ponto".

use std::time::{Duration, Instant};

use crate::geometria::{self as geo, Monitor};

/// Px dentro da tela onde o cursor aparece ao chegar.
pub const MARGEM: i32 = 4;
/// Distancia que libera a aresta de entrada (o normal: quem atravessa continua).
pub const FOLGA_DE_ENTRADA: f64 = 40.0;
/// Tempo que libera a aresta de entrada (quem atravessa e para na hora).
pub const TRAVA_DE_ENTRADA: Duration = Duration::from_millis(600);

pub struct Alvo {
    x0: i32,
    y0: i32,
    largura: i32,
    altura: i32,
    monitores: Vec<Monitor>,
    pub ativo: bool,
    vx: f64,
    vy: f64,
    aresta_de_entrada: String,
    pode_voltar: bool,
    entrou_em: Instant,
}

impl Alvo {
    pub fn new(x0: i32, y0: i32, largura: i32, altura: i32, monitores: Vec<Monitor>) -> Self {
        Alvo {
            x0,
            y0,
            largura,
            altura,
            monitores,
            ativo: false,
            vx: 0.0,
            vy: 0.0,
            aresta_de_entrada: String::new(),
            pode_voltar: true,
            entrou_em: Instant::now(),
        }
    }

    /// O cursor chegou por `de`. Devolve o ponto onde ele deve aparecer.
    pub fn entrar(&mut self, de: &str, rel: f64) -> (f64, f64) {
        let (x, y) = geo::ponto_de_entrada(
            de, rel, self.x0, self.y0, self.largura, self.altura, MARGEM, &self.monitores,
        );
        self.vx = x;
        self.vy = y;
        // A poucos px da borda, qualquer tremida o devolveria: a saida por esta
        // aresta so' abre depois que ele se afastar dela (ou passar o tempo).
        self.aresta_de_entrada = de.to_string();
        self.pode_voltar = false;
        self.entrou_em = Instant::now();
        self.ativo = true;
        (self.vx, self.vy)
    }

    pub fn parar(&mut self) {
        self.ativo = false;
        self.aresta_de_entrada.clear();
        self.pode_voltar = true;
    }

    pub fn mover(&mut self, dx: f64, dy: f64) {
        self.vx += dx;
        self.vy += dy;
    }

    /// `(aresta, posicao relativa)` se o cursor saiu; `None` se continua aqui.
    /// Em qualquer dos casos a posicao virtual fica presa dentro da tela.
    pub fn saida(&mut self) -> Option<(&'static str, f64)> {
        let mut direcao =
            geo::direcao_de_saida(self.vx, self.vy, self.x0, self.y0, self.largura, self.altura);
        if let Some(d) = direcao {
            if !self.pode_sair_por(d) {
                direcao = None; // ainda colado na aresta por onde acabou de entrar
            }
        }
        if let Some(d) = direcao {
            let rel = geo::relativo_na_aresta(
                self.vx, self.vy, d, self.x0, self.y0, self.largura, self.altura,
            );
            self.prender();
            return Some((d, rel));
        }
        self.prender();
        // Buraco entre monitores: o Windows prenderia o cursor na tela mais
        // proxima; puxamos a posicao virtual junto para nao divergirem.
        let (x, y) = geo::ponto_visivel(self.vx, self.vy, &self.monitores);
        self.vx = x;
        self.vy = y;
        self.talvez_liberar();
        None
    }

    pub fn ponto(&self) -> (f64, f64) {
        (self.vx, self.vy)
    }

    fn prender(&mut self) {
        self.vx = self.vx.max(f64::from(self.x0)).min(f64::from(self.x0 + self.largura - 1));
        self.vy = self.vy.max(f64::from(self.y0)).min(f64::from(self.y0 + self.altura - 1));
    }

    fn pode_sair_por(&self, direcao: &str) -> bool {
        if self.pode_voltar || direcao != self.aresta_de_entrada {
            return true;
        }
        self.entrou_em.elapsed() >= TRAVA_DE_ENTRADA
    }

    fn talvez_liberar(&mut self) {
        if self.pode_voltar || self.aresta_de_entrada.is_empty() {
            return;
        }
        let distancia = match self.aresta_de_entrada.as_str() {
            "esquerda" => self.vx - f64::from(self.x0),
            "direita" => f64::from(self.x0 + self.largura - 1) - self.vx,
            "cima" => self.vy - f64::from(self.y0),
            _ => f64::from(self.y0 + self.altura - 1) - self.vy,
        };
        if distancia >= FOLGA_DE_ENTRADA {
            self.pode_voltar = true;
        }
    }
}

#[cfg(test)]
mod testes {
    use super::*;

    fn alvo() -> Alvo {
        Alvo::new(0, 0, 1920, 1080, vec![(0, 0, 1920, 1080)])
    }

    #[test]
    fn entra_pela_esquerda_e_nao_sai_na_hora() {
        let mut a = alvo();
        let (x, _) = a.entrar("esquerda", 0.5);
        assert_eq!(x, 4.0);
        a.mover(-10.0, 0.0); // tremida: ultrapassa a aresta por onde entrou
        assert_eq!(a.saida(), None, "trava de entrada deve segurar");
    }

    #[test]
    fn afastar_libera_a_aresta_e_depois_sai() {
        let mut a = alvo();
        a.entrar("esquerda", 0.5);
        a.mover(60.0, 0.0);
        assert_eq!(a.saida(), None);
        a.mover(-200.0, 0.0);
        let (dir, rel) = a.saida().expect("devia sair pela esquerda");
        assert_eq!(dir, "esquerda");
        assert!((rel - 0.5).abs() < 0.01);
    }

    #[test]
    fn saida_por_outra_aresta_nao_espera_trava() {
        let mut a = alvo();
        a.entrar("esquerda", 0.0);
        a.mover(0.0, -50.0);
        assert_eq!(a.saida().map(|(d, _)| d), Some("cima"));
    }
}
