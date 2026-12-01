//! Copiar arquivo num PC e colar no outro, pela area de transferencia. Porta de
//! `arquivos.py`.
//!
//! O Windows nao guarda arquivo no clipboard: guarda uma LISTA DE CAMINHOS
//! (CF_HDROP). Mandar a lista nao serve -- aqueles caminhos nao existem do outro
//! lado. Entao o conteudo vai junto, em blocos de 2 MiB (`arq`: `inicio`, `bloco`,
//! `fim`, `aborta`), e quem recebe grava os arquivos numa pasta propria e poe no
//! clipboard dele o CF_HDROP apontando para *essas* copias.
//!
//! Pasta selecionada e' recusada com aviso (arvore recursiva traz caminho > 260,
//! link simbolico e o risco de mandar uma pasta gigante sem perceber).
//!
//! DIFERENCAS DE PROPOSITO em relacao ao Python, porque o nome e o id chegam pela
//! rede (cifrados e autenticados, mas isso protege de estranho, nao de bug do
//! outro lado): o id da transferencia tambem passa por `nome_seguro` (la' ele
//! vira nome de pasta sem filtro); `:` (fluxo alternativo de dados do NTFS),
//! nomes de dispositivo (`CON`, `NUL`...) e pontos/espacos finais sao
//! neutralizados; nomes repetidos dentro da mesma colagem ganham ` (2)` em vez de
//! um sobrescrever o outro; e a recepcao para se chegar mais byte do que foi anunciado.

use std::fs::File;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, Ordering};

use base64::Engine;
use base64::engine::general_purpose::STANDARD as B64;
use serde_json::{Value, json};

use crate::{aviso, info};

/// Soma dos arquivos de uma colagem.
pub const TETO_TRANSFERENCIA: u64 = 500 * 1024 * 1024;
/// Bytes CRUS por mensagem: o protocolo tem teto de 32 MB por frame e o base64 mais
/// a cifra inflam o payload em uns 35%.
pub const BLOCO: usize = 2 * 1024 * 1024;
/// Pastas de transferencias antigas que ficam no disco. Nao apagamos na hora de
/// colar: o Explorer copia do nosso caminho DEPOIS de o usuario colar.
const RECEBIDOS_A_MANTER: usize = 5;
const MAX_ITENS: usize = 1000;

static PASTA_FORCADA: OnceLock<PathBuf> = OnceLock::new();

/// So' para testes (`--pasta-recebidos`): onde gravar no lugar do `%APPDATA%`.
pub fn forcar_pasta_de_recebidos(p: PathBuf) {
    let _ = PASTA_FORCADA.set(p);
}

/// Onde os arquivos que chegam sao gravados: no `%APPDATA%` de quem vai COLAR
/// (ver `sessao.rs`), que nem sempre e' o de quem roda -- o agente do inicio
/// automatico e' SYSTEM.
pub fn pasta_de_recebidos() -> PathBuf {
    let destino = if let Some(p) = PASTA_FORCADA.get() {
        p.clone()
    } else {
        #[cfg(windows)]
        let do_usuario = crate::sessao::appdata_do_usuario_do_console();
        #[cfg(not(windows))]
        let do_usuario: Option<PathBuf> = None;
        let base = do_usuario
            .or_else(|| std::env::var_os("APPDATA").map(PathBuf::from))
            .unwrap_or_else(|| PathBuf::from("."));
        base.join("MultiPC-KVM").join("recebidos")
    };
    let _ = std::fs::create_dir_all(&destino);
    destino
}

/// Apaga as transferencias mais antigas, deixando as `manter` ultimas.
fn limpar_recebidos(base: &Path, manter: usize) {
    let Ok(rd) = std::fs::read_dir(base) else { return };
    let mut pastas: Vec<(std::time::SystemTime, PathBuf)> = rd
        .filter_map(Result::ok)
        .filter(|e| e.file_type().map(|t| t.is_dir()).unwrap_or(false))
        .filter_map(|e| Some((e.metadata().ok()?.modified().ok()?, e.path())))
        .collect();
    pastas.sort_by(|a, b| b.0.cmp(&a.0));
    for (_, velha) in pastas.into_iter().skip(manter) {
        let _ = std::fs::remove_dir_all(velha);
    }
}

// -- CF_HDROP -----------------------------------------------------------------

const CABECALHO_DROPFILES: usize = 20; // pFiles, pt.x, pt.y, fNC, fWide

/// Caminhos de dentro de um CF_HDROP cru.
pub fn ler_hdrop(bruto: &[u8]) -> Vec<String> {
    if bruto.len() < CABECALHO_DROPFILES {
        return Vec::new();
    }
    let u32_em = |i: usize| u32::from_le_bytes([bruto[i], bruto[i + 1], bruto[i + 2], bruto[i + 3]]);
    let inicio = u32_em(0) as usize;
    let largo = u32_em(16) != 0;
    if inicio == 0 || inicio > bruto.len() {
        return Vec::new();
    }
    let corpo = &bruto[inicio..];
    let texto = if largo {
        let u16s: Vec<u16> = corpo.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
        String::from_utf16_lossy(&u16s)
    } else {
        String::from_utf8_lossy(corpo).into_owned() // ANSI: aproximacao
    };
    texto.split('\0').filter(|c| !c.is_empty()).map(String::from).collect()
}

/// Blob de CF_HDROP para uma lista de caminhos: DROPFILES, caminhos em UTF-16LE
/// cada um terminado em NUL, e um NUL extra fechando a lista (`fWide = 1`).
pub fn montar_hdrop(caminhos: &[String]) -> Vec<u8> {
    let mut b = Vec::new();
    b.extend_from_slice(&(CABECALHO_DROPFILES as u32).to_le_bytes());
    b.extend_from_slice(&[0u8; 12]); // pt.x, pt.y, fNC
    b.extend_from_slice(&1u32.to_le_bytes()); // fWide
    for c in caminhos {
        b.extend(c.encode_utf16().flat_map(u16::to_le_bytes));
        b.extend_from_slice(&[0, 0]);
    }
    b.extend_from_slice(&[0, 0]);
    b
}

// -- nomes --------------------------------------------------------------------

fn nome_de_dispositivo(nome: &str) -> bool {
    let base = nome.split('.').next().unwrap_or("").to_ascii_uppercase();
    matches!(base.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || ((base.starts_with("COM") || base.starts_with("LPT"))
            && base.len() == 4
            && base.as_bytes()[3].is_ascii_digit()
            && base.as_bytes()[3] != b'0')
}

/// So' o nome do arquivo, sem nada que escape da pasta de destino.
pub fn nome_seguro(nome: &str) -> String {
    let ultimo = nome.replace('\\', "/").rsplit('/').next().unwrap_or("").to_string();
    let mut limpo: String = ultimo.chars().map(|c| if c == ':' || c.is_control() || "<>\"|?*".contains(c) { '_' } else { c }).collect();
    limpo = limpo.trim_end_matches(['.', ' ']).to_string();
    if limpo.is_empty() || limpo == "." || limpo == ".." {
        return format!("arquivo-{}", std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0));
    }
    if nome_de_dispositivo(&limpo) {
        limpo.insert(0, '_');
    }
    limpo
}

/// Nomes seguros e distintos: `a.txt`, `a (2).txt`...
fn nomes_unicos(nomes: &[String]) -> Vec<String> {
    let mut usados: Vec<String> = Vec::new();
    for n in nomes {
        let base = nome_seguro(n);
        let mut candidato = base.clone();
        let mut k = 2;
        while usados.iter().any(|u| u.eq_ignore_ascii_case(&candidato)) {
            candidato = match base.rsplit_once('.') {
                Some((a, ext)) if !a.is_empty() => format!("{a} ({k}).{ext}"),
                _ => format!("{base} ({k})"),
            };
            k += 1;
        }
        usados.push(candidato);
    }
    usados
}

// -- lado que envia -----------------------------------------------------------

/// `(arquivos validos, soma dos tamanhos)`, ou o motivo de nao dar para mandar.
/// Recusa em bloco: mandar "parte da selecao" seria pior que nao mandar.
pub fn preparar(caminhos: &[String], recebidos: &Path) -> Result<(Vec<PathBuf>, u64), String> {
    let itens: Vec<PathBuf> = caminhos.iter().map(PathBuf::from).collect();
    if let Some(pasta) = itens.iter().find(|i| i.is_dir()) {
        return Err(format!(
            "'{}' e' uma pasta; use o compartilhamento de rede para pasta inteira",
            pasta.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
        ));
    }
    // Ping-pong: o que acabou de chegar do outro PC fica na nossa pasta de
    // recebidos. Sem esta regra, colar de um lado devolveria tudo para o outro, que
    // devolveria de novo, para sempre.
    if let Ok(recebidos) = recebidos.canonicalize() {
        if itens.iter().any(|i| i.canonicalize().map(|c| c.starts_with(&recebidos)).unwrap_or(false)) {
            return Err("estes arquivos acabaram de chegar do outro PC".into());
        }
    }
    let mut total = 0u64;
    for i in &itens {
        total += std::fs::metadata(i)
            .map_err(|e| format!("nao consegui ler '{}': {e}", i.file_name().unwrap_or_default().to_string_lossy()))?
            .len();
    }
    if itens.is_empty() {
        return Err(String::new());
    }
    if total > TETO_TRANSFERENCIA {
        return Err(format!("{:.0} MB acima do teto de {:.0} MB", total as f64 / 1e6, TETO_TRANSFERENCIA as f64 / 1e6));
    }
    Ok((itens, total))
}

/// Manda a transferencia, bloco a bloco (nunca carrega o arquivo inteiro).
pub fn enviar_arquivos(
    arquivos: &[PathBuf],
    total: u64,
    identificador: &str,
    enviar: &dyn Fn(&Value) -> Result<(), String>,
    parar: &AtomicBool,
) -> Result<(), String> {
    let nome = |p: &Path| p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let itens: Vec<Value> = arquivos
        .iter()
        .map(|a| Ok(json!({"nome": nome(a), "tam": std::fs::metadata(a).map_err(|e| e.to_string())?.len()})))
        .collect::<Result<_, String>>()?;
    enviar(&json!({"t": "arq", "e": "inicio", "id": identificador, "itens": itens, "total": total}))?;
    let (mut enviados, mut marco) = (0u64, 0u64);
    let mut buf = vec![0u8; BLOCO];
    for (indice, caminho) in arquivos.iter().enumerate() {
        let mut f = match File::open(caminho) {
            Ok(f) => f,
            Err(e) => return aborta(enviar, identificador, &format!("falha lendo '{}'", nome(caminho)), &e.to_string()),
        };
        loop {
            if parar.load(Ordering::SeqCst) {
                let _ = enviar(&json!({"t": "arq", "e": "aborta", "id": identificador, "motivo": "o programa esta' encerrando"}));
                return Err("encerrando".into());
            }
            let n = match f.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => n,
                Err(e) => return aborta(enviar, identificador, &format!("falha lendo '{}'", nome(caminho)), &e.to_string()),
            };
            enviados += n as u64;
            enviar(&json!({"t": "arq", "e": "bloco", "id": identificador, "i": indice, "dados": B64.encode(&buf[..n])}))?;
            // Progresso a cada 20%: em rede lenta, uma transferencia grande parecia travamento.
            if total > 0 && enviados * 5 / total > marco {
                marco = enviados * 5 / total;
                info!("arquivos", "enviando arquivos: {}%", (100.0 * enviados as f64 / total as f64).round());
            }
        }
    }
    enviar(&json!({"t": "arq", "e": "fim", "id": identificador}))
}

fn aborta(enviar: &dyn Fn(&Value) -> Result<(), String>, id: &str, motivo: &str, detalhe: &str) -> Result<(), String> {
    aviso!("arquivos", "{motivo}: {detalhe}");
    let _ = enviar(&json!({"t": "arq", "e": "aborta", "id": id, "motivo": motivo}));
    Err(motivo.to_string())
}

// -- lado que recebe ----------------------------------------------------------

/// Junta os blocos de uma transferencia e grava os arquivos no disco. Uma
/// instancia por conexao; uma transferencia por vez (se comecar outra antes de a
/// anterior acabar, a anterior e' descartada).
#[derive(Default)]
pub struct Recepcao {
    /// Pasta de recebidos; `None` = a de verdade (`pasta_de_recebidos`). So' os testes usam outra.
    base: Option<PathBuf>,
    id: Option<String>,
    destino: Option<PathBuf>,
    nomes: Vec<String>,
    tamanhos: Vec<u64>,
    total: u64,
    recebido: u64,
    aberto: Option<File>,
    indice: Option<usize>,
}

impl Recepcao {
    #[cfg(test)]
    pub fn com_base(base: PathBuf) -> Self {
        Recepcao { base: Some(base), ..Default::default() }
    }

    fn base(&self) -> PathBuf {
        self.base.clone().unwrap_or_else(pasta_de_recebidos)
    }

    fn descartar(&mut self, motivo: &str) {
        if let Some(d) = &self.destino {
            let _ = std::fs::remove_dir_all(d);
        }
        if self.id.is_some() {
            info!("arquivos", "transferencia descartada: {motivo}");
        }
        *self = Recepcao { base: self.base.clone(), ..Default::default() };
    }

    /// Consome uma mensagem `arq`. Devolve os caminhos quando a transferencia acaba.
    pub fn aplicar(&mut self, msg: &Value) -> Option<Vec<PathBuf>> {
        let etapa = msg.get("e").and_then(Value::as_str).unwrap_or("");
        let id_bruto = msg.get("id").and_then(Value::as_str).map(str::to_string);

        if etapa == "inicio" {
            if self.id.is_some() {
                self.descartar("comecou outra antes de esta terminar");
            }
            let id = id_bruto?;
            let itens = msg.get("itens").and_then(Value::as_array).cloned().unwrap_or_default();
            let total = msg.get("total").and_then(Value::as_u64).unwrap_or(0);
            if itens.is_empty() || itens.len() > MAX_ITENS || total > TETO_TRANSFERENCIA {
                aviso!("arquivos", "transferencia recusada: {} item(ns), {} bytes", itens.len(), total);
                return None;
            }
            let tamanhos: Vec<u64> = itens.iter().map(|i| i.get("tam").and_then(Value::as_u64).unwrap_or(1)).collect();
            let nomes: Vec<String> = itens.iter().map(|i| i.get("nome").and_then(Value::as_str).unwrap_or("").to_string()).collect();
            // O nome da pasta e' o identificador: duas colagens seguidas nao se
            // misturam e o caminho no clipboard muda a cada uma.
            let base = self.base();
            let _ = std::fs::create_dir_all(&base);
            let destino = base.join(nome_seguro(&id));
            if let Err(e) = std::fs::create_dir_all(&destino) {
                aviso!("arquivos", "nao consegui criar {}: {e}", destino.display());
                return None;
            }
            *self = Recepcao { base: self.base.clone(), id: Some(id), destino: Some(destino), nomes: nomes_unicos(&nomes), tamanhos, total, ..Default::default() };
            return None;
        }

        if id_bruto != self.id {
            return None; // sobra de uma transferencia que ja' foi descartada
        }
        self.id.as_ref()?;

        match etapa {
            "aborta" => {
                let motivo = msg.get("motivo").and_then(Value::as_str).unwrap_or("o outro lado desistiu").to_string();
                self.descartar(&motivo);
            }
            "bloco" => {
                let indice = msg.get("i").and_then(Value::as_u64).unwrap_or(0) as usize;
                if self.indice != Some(indice) {
                    self.aberto = None;
                    let Some(nome) = self.nomes.get(indice).cloned() else {
                        self.descartar("bloco de um arquivo que nao foi anunciado");
                        return None;
                    };
                    match File::create(self.destino.as_ref()?.join(&nome)) {
                        Ok(f) => self.aberto = Some(f),
                        Err(e) => {
                            self.descartar(&format!("nao consegui gravar '{nome}': {e}"));
                            return None;
                        }
                    }
                    self.indice = Some(indice);
                }
                let Ok(pedaco) = B64.decode(msg.get("dados").and_then(Value::as_str).unwrap_or("")) else {
                    self.descartar("bloco ilegivel");
                    return None;
                };
                self.recebido += pedaco.len() as u64;
                if self.recebido > self.total {
                    self.descartar("chegou mais dado do que o anunciado");
                    return None;
                }
                if let Some(Err(e)) = self.aberto.as_mut().map(|f| f.write_all(&pedaco)) {
                    self.descartar(&format!("falha gravando: {e}"));
                }
            }
            "fim" => {
                self.aberto = None;
                let destino = self.destino.clone()?;
                let caminhos: Vec<PathBuf> = self.nomes.iter().map(|n| destino.join(n)).collect();
                // Arquivo VAZIO nao tem bloco nenhum: nunca seria criado (o Python tem esse furo).
                for (c, tam) in caminhos.iter().zip(&self.tamanhos) {
                    if *tam == 0 && !c.exists() {
                        let _ = File::create(c);
                    }
                }
                if let Some(falta) = caminhos.iter().find(|c| !c.is_file()) {
                    let nome = falta.file_name().unwrap_or_default().to_string_lossy().into_owned();
                    self.descartar(&format!("faltou chegar '{nome}'"));
                    return None;
                }
                info!("arquivos", "{} arquivo(s) recebido(s) em {}", caminhos.len(), destino.display());
                let base = self.base();
                *self = Recepcao { base: self.base.clone(), ..Default::default() };
                limpar_recebidos(&base, RECEBIDOS_A_MANTER);
                return Some(caminhos);
            }
            _ => {}
        }
        None
    }
}

#[cfg(test)]
mod testes {
    use super::*;
    use std::sync::Mutex;

    fn pasta(nome: &str) -> PathBuf {
        let p = std::env::temp_dir().join(format!("kvm-arq-{nome}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&p);
        std::fs::create_dir_all(&p).unwrap();
        p
    }

    #[test]
    fn hdrop_vai_e_volta() {
        let c = vec!["C:\\a\\b.txt".to_string(), "D:\\ação — 👍.png".to_string()];
        assert_eq!(ler_hdrop(&montar_hdrop(&c)), c);
        assert!(ler_hdrop(&[1, 2, 3]).is_empty());
        assert!(ler_hdrop(&[0u8; 20]).is_empty());
    }

    #[test]
    fn nomes_nao_escapam_da_pasta() {
        assert_eq!(nome_seguro("..\\..\\algo.exe"), "algo.exe");
        assert_eq!(nome_seguro("../../x/y.txt"), "y.txt");
        assert_eq!(nome_seguro("a.txt:segredo"), "a.txt_segredo");
        assert_eq!(nome_seguro("NUL.txt"), "_NUL.txt");
        assert_eq!(nome_seguro("com3"), "_com3");
        assert_eq!(nome_seguro("COM0"), "COM0");
        assert_eq!(nome_seguro("fim. . "), "fim");
        assert!(nome_seguro("..").starts_with("arquivo-"));
        assert!(nome_seguro("").starts_with("arquivo-"));
        assert_eq!(nome_seguro("C:\\x\\y.txt"), "y.txt");
    }

    #[test]
    fn nomes_repetidos_ganham_sufixo() {
        let n = nomes_unicos(&["a.txt".into(), "A.TXT".into(), "a.txt".into(), "sem".into(), "sem".into()]);
        assert_eq!(n, vec!["a.txt", "A (2).TXT", "a (3).txt", "sem", "sem (2)"]);
    }

    #[test]
    fn envia_e_recebe_igual_com_varios_blocos() {
        let rec = pasta("recebidos-envio");
        let origem = pasta("origem");
        let grande: Vec<u8> = (0..(BLOCO * 2 + 12345)).map(|i| (i % 251) as u8).collect();
        std::fs::write(origem.join("grande.bin"), &grande).unwrap();
        std::fs::write(origem.join("vazio.txt"), b"").unwrap();
        std::fs::write(origem.join("pequeno.txt"), "olá".as_bytes()).unwrap();
        let lista: Vec<String> = ["grande.bin", "vazio.txt", "pequeno.txt"].iter().map(|n| origem.join(n).to_string_lossy().into_owned()).collect();
        let (arqs, total) = preparar(&lista, &rec).unwrap();
        assert_eq!(total, grande.len() as u64 + 4);

        let msgs = Mutex::new(Vec::new());
        enviar_arquivos(&arqs, total, "abc123", &|m| { msgs.lock().unwrap().push(m.clone()); Ok(()) }, &AtomicBool::new(false)).unwrap();
        let msgs = msgs.into_inner().unwrap();
        assert_eq!(msgs.first().unwrap()["e"], "inicio");
        assert_eq!(msgs.last().unwrap()["e"], "fim");
        assert_eq!(msgs.iter().filter(|m| m["e"] == "bloco").count(), 3 + 1, "3 blocos do grande + 1 do pequeno; o vazio nao tem bloco");

        let mut r = Recepcao::com_base(rec.clone());
        let mut pronto = None;
        for m in &msgs {
            pronto = r.aplicar(m).or(pronto);
        }
        let pronto = pronto.expect("transferencia completa");
        assert_eq!(std::fs::read(&pronto[0]).unwrap(), grande);
        assert_eq!(std::fs::read(&pronto[1]).unwrap(), b"");
        assert_eq!(std::fs::read(&pronto[2]).unwrap(), "olá".as_bytes());
        assert!(pronto[0].starts_with(rec.join("abc123")));

        // o que acabou de chegar nao volta (ping-pong)
        let volta: Vec<String> = pronto.iter().map(|p| p.to_string_lossy().into_owned()).collect();
        assert!(preparar(&volta, &rec).unwrap_err().contains("acabaram de chegar"));
    }

    #[test]
    fn recusa_pasta_e_arquivo_inexistente() {
        let o = pasta("recusa");
        assert!(preparar(&[o.to_string_lossy().into_owned()], &o).unwrap_err().contains("e' uma pasta"));
        assert!(preparar(&[o.join("nao-existe").to_string_lossy().into_owned()], &o).is_err());
    }

    #[test]
    fn recepcao_nao_obedece_a_id_nem_nome_malicioso() {
        let base = pasta("recebidos-malicioso");
        let mut r = Recepcao::com_base(base.clone());
        r.aplicar(&json!({"t":"arq","e":"inicio","id":"..\\..\\fora","total":3,"itens":[{"nome":"..\\..\\ruim.txt","tam":3}]}));
        r.aplicar(&json!({"t":"arq","e":"bloco","id":"..\\..\\fora","i":0,"dados":B64.encode(b"abc")}));
        let pronto = r.aplicar(&json!({"t":"arq","e":"fim","id":"..\\..\\fora"})).unwrap();
        assert_eq!(pronto[0], base.join("fora").join("ruim.txt"));
        assert_eq!(std::fs::read(&pronto[0]).unwrap(), b"abc");
        assert!(!base.parent().unwrap().join("ruim.txt").exists());
    }

    #[test]
    fn recepcao_para_quando_chega_mais_do_que_o_anunciado_e_descarta_o_incompleto() {
        let base = pasta("recebidos-excesso");
        let mut r = Recepcao::com_base(base.clone());
        r.aplicar(&json!({"t":"arq","e":"inicio","id":"t1","total":2,"itens":[{"nome":"a","tam":2}]}));
        assert!(r.aplicar(&json!({"t":"arq","e":"bloco","id":"t1","i":0,"dados":B64.encode(b"abcd")})).is_none());
        assert!(r.aplicar(&json!({"t":"arq","e":"fim","id":"t1"})).is_none(), "descartada: nao ha' o que entregar");
        assert!(!base.join("t1").exists(), "a pasta do descarte some");
        // acima do teto: nem comeca
        r.aplicar(&json!({"t":"arq","e":"inicio","id":"t2","total":TETO_TRANSFERENCIA + 1,"itens":[{"nome":"a","tam":1}]}));
        assert!(!base.join("t2").exists());
        // fim sem bloco: faltou chegar
        r.aplicar(&json!({"t":"arq","e":"inicio","id":"t3","total":1,"itens":[{"nome":"a","tam":1}]}));
        assert!(r.aplicar(&json!({"t":"arq","e":"fim","id":"t3"})).is_none());
    }

    #[test]
    fn mantem_so_as_ultimas_pastas() {
        let base = pasta("recebidos-limpeza");
        for i in 0..8 {
            std::fs::create_dir_all(base.join(format!("p{i}"))).unwrap();
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        limpar_recebidos(&base, 5);
        let n = std::fs::read_dir(&base).unwrap().count();
        assert_eq!(n, 5);
        assert!(base.join("p7").exists() && !base.join("p0").exists());
    }
}
