//! Geometria de varios monitores e das arestas. Porta fiel de `layout.py`
//! (a parte de geometria): mesmos nomes de aresta, mesmas margens, mesmas contas.
//!
//! `Monitor` e' (x, y, largura, altura). Um PC ocupa uma celula no mapa, mas a
//! tela dele pode ter "buracos" (monitores de alturas diferentes): o Windows nao
//! deixa o cursor entrar neles, e uma posicao virtual calculada ali descolaria
//! do cursor de verdade.

pub type Monitor = (i32, i32, i32, i32);

pub fn dentro_de_algum(x: f64, y: f64, monitores: &[Monitor]) -> bool {
    monitores.iter().any(|&(mx, my, mw, mh)| {
        f64::from(mx) <= x
            && x <= f64::from(mx + mw - 1)
            && f64::from(my) <= y
            && y <= f64::from(my + mh - 1)
    })
}

fn preso_no_monitor(x: f64, y: f64, m: Monitor) -> (f64, f64, f64) {
    let (mx, my, mw, mh) = m;
    let px = x.max(f64::from(mx)).min(f64::from(mx + mw - 1));
    let py = y.max(f64::from(my)).min(f64::from(my + mh - 1));
    (px, py, (px - x).powi(2) + (py - y).powi(2))
}

/// O ponto mais proximo de (x, y) que esta' em algum monitor. Sem mexer se ja'
/// estiver numa tela.
pub fn ponto_visivel(x: f64, y: f64, monitores: &[Monitor]) -> (f64, f64) {
    if monitores.is_empty() || dentro_de_algum(x, y, monitores) {
        return (x, y);
    }
    // `min_by` devolve o PRIMEIRO dos empatados, como o `min` do Python.
    let melhor = monitores
        .iter()
        .map(|&m| preso_no_monitor(x, y, m))
        .min_by(|a, b| a.2.total_cmp(&b.2))
        .expect("monitores nao vazio");
    (melhor.0, melhor.1)
}

/// Centro do monitor principal (o primeiro da lista): onde o cursor aparece
/// num pulo por atalho.
pub fn centro_principal(monitores: &[Monitor], x0: i32, y0: i32, largura: i32, altura: i32) -> (f64, f64) {
    if let Some(&(mx, my, mw, mh)) = monitores.first() {
        return (f64::from(mx) + f64::from(mw) / 2.0, f64::from(my) + f64::from(mh) / 2.0);
    }
    (f64::from(x0) + f64::from(largura) / 2.0, f64::from(y0) + f64::from(altura) / 2.0)
}

/// Por qual aresta o ponto saiu da tela, ou `None` se ainda esta' dentro.
pub fn direcao_de_saida(x: f64, y: f64, x0: i32, y0: i32, largura: i32, altura: i32) -> Option<&'static str> {
    if x < f64::from(x0) {
        Some("esquerda")
    } else if x > f64::from(x0 + largura - 1) {
        Some("direita")
    } else if y < f64::from(y0) {
        Some("cima")
    } else if y > f64::from(y0 + altura - 1) {
        Some("baixo")
    } else {
        None
    }
}

/// Posicao 0..1 ao longo da aresta: preserva a altura do cursor ao reaparecer.
pub fn relativo_na_aresta(x: f64, y: f64, aresta: &str, x0: i32, y0: i32, largura: i32, altura: i32) -> f64 {
    let bruto = if aresta == "esquerda" || aresta == "direita" {
        (y - f64::from(y0)) / f64::from((altura - 1).max(1))
    } else {
        (x - f64::from(x0)) / f64::from((largura - 1).max(1))
    };
    bruto.clamp(0.0, 1.0)
}

/// Onde o cursor reaparece ao chegar por `aresta`, `margem` px para dentro.
/// `aresta` pode ser "centro" (atalho de teclado, sem vir de borda nenhuma).
pub fn ponto_de_entrada(
    aresta: &str,
    rel: f64,
    x0: i32,
    y0: i32,
    largura: i32,
    altura: i32,
    margem: i32,
    monitores: &[Monitor],
) -> (f64, f64) {
    let rel = rel.clamp(0.0, 1.0);
    let (fx0, fy0) = (f64::from(x0), f64::from(y0));
    let (fl, fa) = (f64::from(largura), f64::from(altura));
    let fm = f64::from(margem);
    let ponto = match aresta {
        "centro" => centro_principal(monitores, x0, y0, largura, altura),
        "esquerda" => (fx0 + fm, fy0 + rel * (fa - 1.0)),
        "direita" => (fx0 + fl - 1.0 - fm, fy0 + rel * (fa - 1.0)),
        "cima" => (fx0 + rel * (fl - 1.0), fy0 + fm),
        _ => (fx0 + rel * (fl - 1.0), fy0 + fa - 1.0 - fm),
    };
    if monitores.is_empty() {
        ponto
    } else {
        ponto_visivel(ponto.0, ponto.1, monitores)
    }
}

#[cfg(test)]
mod testes {
    use super::*;

    // Dois monitores de alturas diferentes: o retangulo que os envolve tem um
    // buraco embaixo do menor.
    const MONS: [Monitor; 2] = [(0, 0, 1920, 1080), (1920, 0, 1280, 720)];

    #[test]
    fn ponto_no_buraco_e_puxado_para_a_tela_mais_proxima() {
        assert_eq!(ponto_visivel(2500.0, 900.0, &MONS), (2500.0, 719.0));
        assert_eq!(ponto_visivel(100.0, 100.0, &MONS), (100.0, 100.0));
    }

    #[test]
    fn saida_por_cada_aresta() {
        assert_eq!(direcao_de_saida(-1.0, 5.0, 0, 0, 100, 50), Some("esquerda"));
        assert_eq!(direcao_de_saida(100.0, 5.0, 0, 0, 100, 50), Some("direita"));
        assert_eq!(direcao_de_saida(5.0, -1.0, 0, 0, 100, 50), Some("cima"));
        assert_eq!(direcao_de_saida(5.0, 50.0, 0, 0, 100, 50), Some("baixo"));
        assert_eq!(direcao_de_saida(99.0, 49.0, 0, 0, 100, 50), None);
    }

    #[test]
    fn entrada_respeita_a_margem_e_a_altura_relativa() {
        let (x, y) = ponto_de_entrada("esquerda", 0.5, 0, 0, 101, 101, 4, &[]);
        assert_eq!((x, y), (4.0, 50.0));
        let (x, y) = ponto_de_entrada("direita", 0.0, 0, 0, 101, 101, 4, &[]);
        assert_eq!((x, y), (96.0, 0.0));
    }

    #[test]
    fn relativo_fica_entre_zero_e_um() {
        assert_eq!(relativo_na_aresta(0.0, -50.0, "esquerda", 0, 0, 100, 101), 0.0);
        assert_eq!(relativo_na_aresta(0.0, 500.0, "esquerda", 0, 0, 100, 101), 1.0);
        assert_eq!(relativo_na_aresta(0.0, 50.0, "esquerda", 0, 0, 100, 101), 0.5);
    }
}
