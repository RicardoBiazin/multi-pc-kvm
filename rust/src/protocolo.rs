//! Transporte do Multi PC - KVM: frames com prefixo de tamanho, handshake e
//! cifra. Fala EXATAMENTE o protocolo de `protocolo.py`, byte a byte -- o agente
//! em Rust conversa com servidor e clientes em Python sem que eles percebam.
//!
//! Cada frame e' `u32` big-endian (tamanho do payload) + payload. Depois do
//! handshake todo payload e' um token Fernet com JSON UTF-8.
//!
//! Handshake:
//!  1. servidor -> cliente: frame em claro com um nonce de 32 bytes;
//!  2. cliente -> servidor: frame cifrado `{"hmac": <hex>, ...}` (conseguir
//!     decifrar prova a chave; o HMAC sobre o nonce prova que e' fresca);
//!  3. servidor -> cliente: frame cifrado `{"ok": true, ...}`.

use std::fmt;
use std::io::{self, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use fernet::Fernet;
use hmac::{Hmac, KeyInit, Mac};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

pub const PORTA_PADRAO: u16 = 24810;
/// Teto de sanidade por frame.
pub const TAMANHO_MAXIMO: usize = 32 * 1024 * 1024;
/// Teto de ENVIO: um par travado encheria o buffer TCP e o `write` penduraria
/// para sempre. Com o teto, o envio a um par travado falha em vez de travar.
pub const TIMEOUT_ENVIO: Duration = Duration::from_millis(2000);
/// Teto para abrir a conexao TCP. Com o outro PC fora do ar o SYN fica sem resposta:
/// eram 10 s por tentativa, e a espera de 0,5 s entre tentativas nunca valia.
pub const TEMPO_PARA_ABRIR: Duration = Duration::from_secs(2);
/// O teto de envio vale por chamada: em pedacos, estourar quer dizer que NADA passou
/// em 2 s, e nao que um bloco de arquivo demorou num Wi-Fi lento.
const PEDACO_DE_ENVIO: usize = 64 * 1024;
/// Teto do handshake INTEIRO. Quem aceita o TCP e nao fala prendia o agente para
/// sempre: o vigia da conexao so' existe depois do handshake.
pub const PRAZO_DO_HANDSHAKE: Duration = Duration::from_secs(5);
/// Antes de provar a chave, ninguem precisa de um frame maior que isto.
const TETO_NO_HANDSHAKE: usize = 64 * 1024;
/// Cadencia com que um `receber` pendurado olha se a conexao foi fechada.
///
/// MEDIDO (01/12/2026, Windows 11): `shutdown(Both)` de OUTRA thread NAO acorda
/// um `recv` bloqueante -- ele so' volta com WSAETIMEDOUT depois de 120 s. No
/// Python o que acorda e' o `close()`, que aqui nao da' para chamar com outra
/// thread ainda lendo o mesmo socket. Por isso a leitura gira num timeout curto
/// e confere `fechada` a cada volta: o `fechar()` de qualquer thread vale em
/// ate' esta cadencia, e o vigia de "servidor mudo" (10 s) continua valendo.
pub const CADENCIA_DA_LEITURA: Duration = Duration::from_millis(200);

#[cfg_attr(not(test), allow(dead_code))]
const FRASE_CHAVE_DIFERENTE: &str =
    "a CHAVE deste PC e' diferente da do outro -- compare as duas e use a mesma nos dois";

#[derive(Debug)]
pub enum Erro {
    /// Falha de handshake, de cifra ou frame malformado.
    Protocolo(String),
    /// Falha de rede (socket fechado, timeout...).
    Rede(io::Error),
}

impl fmt::Display for Erro {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Erro::Protocolo(t) => write!(f, "{t}"),
            Erro::Rede(e) => write!(f, "{e}"),
        }
    }
}

impl std::error::Error for Erro {}

impl From<io::Error> for Erro {
    fn from(e: io::Error) -> Self {
        Erro::Rede(e)
    }
}

pub type Resultado<T> = Result<T, Erro>;

/// Deriva a chave Fernet do segredo compartilhado: base64url(sha256(segredo)).
pub fn chave_fernet(segredo: &str) -> Fernet {
    use base64_url::codificar;
    let digest = Sha256::digest(segredo.as_bytes());
    Fernet::new(&codificar(&digest)).expect("chave fernet de 32 bytes e' sempre valida")
}

/// base64 url-safe com preenchimento (`=`), como o `urlsafe_b64encode` do Python.
mod base64_url {
    const TABELA: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

    pub fn codificar(dados: &[u8]) -> String {
        let mut saida = String::with_capacity(dados.len().div_ceil(3) * 4);
        for bloco in dados.chunks(3) {
            let b = [bloco[0], *bloco.get(1).unwrap_or(&0), *bloco.get(2).unwrap_or(&0)];
            let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
            saida.push(TABELA[(n >> 18) as usize & 63] as char);
            saida.push(TABELA[(n >> 12) as usize & 63] as char);
            saida.push(if bloco.len() > 1 { TABELA[(n >> 6) as usize & 63] as char } else { '=' });
            saida.push(if bloco.len() > 2 { TABELA[n as usize & 63] as char } else { '=' });
        }
        saida
    }
}

/// Socket TCP com frames JSON cifrados. Um leitor e N escritores.
pub struct Conexao {
    sock: TcpStream,
    fernet: Fernet,
    lock_envio: Mutex<()>,
    fechada: AtomicBool,
    motivo_do_fecho: Mutex<String>,
    /// So' durante o handshake: ate' quando esperar.
    limite: Mutex<Option<Instant>>,
}

impl Conexao {
    fn nova(sock: TcpStream, fernet: Fernet) -> io::Result<Self> {
        sock.set_nodelay(true)?;
        // So' o ENVIO ganha teto; o recv e' bloqueante de proposito.
        sock.set_write_timeout(Some(TIMEOUT_ENVIO))?;
        sock.set_read_timeout(Some(CADENCIA_DA_LEITURA))?;
        Ok(Conexao {
            sock,
            fernet,
            lock_envio: Mutex::new(()),
            fechada: AtomicBool::new(false),
            motivo_do_fecho: Mutex::new(String::new()),
            limite: Mutex::new(Some(Instant::now() + PRAZO_DO_HANDSHAKE)),
        })
    }

    fn limite(&self) -> Option<Instant> {
        *self.limite.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Daqui em diante o `receber` volta a esperar o quanto for preciso.
    fn terminar_handshake(&self) {
        *self.limite.lock().unwrap_or_else(|e| e.into_inner()) = None;
    }

    fn enviar_bruto(&self, payload: &[u8]) -> io::Result<()> {
        let _trava = self.lock_envio.lock().unwrap_or_else(|e| e.into_inner());
        let mut quadro = Vec::with_capacity(4 + payload.len());
        quadro.extend_from_slice(&(payload.len() as u32).to_be_bytes());
        quadro.extend_from_slice(payload);
        for pedaco in quadro.chunks(PEDACO_DE_ENVIO) {
            if let Err(e) = (&self.sock).write_all(pedaco) {
                // O frame pode ter ido pela METADE: a conexao nao serve mais.
                self.fechar(&format!("o envio falhou ({e})"));
                return Err(e);
            }
        }
        Ok(())
    }

    fn receber_exato(&self, n: usize) -> io::Result<Vec<u8>> {
        let mut buf = vec![0u8; n];
        let mut lido = 0;
        while lido < n {
            if self.limite().is_some_and(|l| Instant::now() >= l) {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    format!("o outro PC aceitou a conexao mas nao respondeu em {} s", PRAZO_DO_HANDSHAKE.as_secs()),
                ));
            }
            match (&self.sock).read(&mut buf[lido..]) {
                Ok(0) => {
                    return Err(io::Error::new(
                        io::ErrorKind::ConnectionAborted,
                        "conexao encerrada pelo outro lado",
                    ))
                }
                Ok(k) => lido += k,
                Err(e) if matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut) => {
                    // So' a cadencia vencendo: o pedaco ja' lido fica em `buf`.
                    if self.fechada.load(Ordering::SeqCst) {
                        return Err(io::Error::new(
                            io::ErrorKind::ConnectionAborted,
                            "conexao fechada por este PC",
                        ));
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                Err(e) => return Err(e),
            }
        }
        Ok(buf)
    }

    fn receber_bruto(&self) -> Resultado<Vec<u8>> {
        let cab = self.receber_exato(4)?;
        let tamanho = u32::from_be_bytes([cab[0], cab[1], cab[2], cab[3]]) as usize;
        let teto = if self.limite().is_some() { TETO_NO_HANDSHAKE } else { TAMANHO_MAXIMO };
        if tamanho > teto {
            return Err(Erro::Protocolo(format!("frame de {tamanho} bytes excede o teto")));
        }
        Ok(self.receber_exato(tamanho)?)
    }

    pub fn enviar(&self, msg: &Value) -> Resultado<()> {
        let dados = serde_json::to_vec(msg).map_err(|e| Erro::Protocolo(e.to_string()))?;
        let token = self.fernet.encrypt(&dados);
        Ok(self.enviar_bruto(token.as_bytes())?)
    }

    pub fn receber(&self) -> Resultado<Value> {
        let bruto = self.receber_bruto()?;
        let token = std::str::from_utf8(&bruto)
            .map_err(|_| Erro::Protocolo("frame com chave invalida ou corrompido".into()))?;
        let dados = self
            .fernet
            .decrypt(token)
            .map_err(|_| Erro::Protocolo("frame com chave invalida ou corrompido".into()))?;
        serde_json::from_slice(&dados).map_err(|e| Erro::Protocolo(format!("JSON invalido: {e}")))
    }

    /// Fecha a conexao. `motivo` fica registrado para quem for relatar: fechar
    /// o socket e' tambem como se ACORDA um `receber` pendurado, e sem saber
    /// que o fecho foi nosso quem relata trata isso como falha de rede.
    pub fn fechar(&self, motivo: &str) {
        if self.fechada.swap(true, Ordering::SeqCst) {
            return;
        }
        *self.motivo_do_fecho.lock().unwrap_or_else(|e| e.into_inner()) = motivo.to_string();
        let _ = self.sock.shutdown(Shutdown::Both);
    }

    pub fn motivo_do_fecho(&self) -> String {
        self.motivo_do_fecho.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }
}

fn assinar(segredo: &str, nonce: &[u8]) -> String {
    let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(segredo.as_bytes())
        .expect("HMAC aceita chave de qualquer tamanho");
    mac.update(nonce);
    hex::encode(mac.finalize().into_bytes())
}

#[cfg_attr(not(test), allow(dead_code))]
fn comparar_em_tempo_constante(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn mesclar(mut base: Map<String, Value>, extra: &Value) -> Value {
    if let Some(o) = extra.as_object() {
        for (k, v) in o {
            base.insert(k.clone(), v.clone());
        }
    }
    Value::Object(base)
}

/// Lado servidor do handshake. Devolve (conexao, hello do cliente). So' os testes o
/// usam por enquanto: o papel servidor ainda e' do programa em Python.
#[cfg_attr(not(test), allow(dead_code))]
pub fn aceitar(sock: TcpStream, segredo: &str, info: &Value) -> Resultado<(Conexao, Value)> {
    let conn = Conexao::nova(sock, chave_fernet(segredo))?;
    let mut nonce = [0u8; 32];
    getrandom::fill(&mut nonce).map_err(|e| Erro::Protocolo(format!("sem fonte de aleatorio: {e}")))?;
    conn.enviar_bruto(&nonce)?;

    let resposta = match conn.receber() {
        Ok(r) => r,
        Err(Erro::Protocolo(_)) => {
            conn.fechar("");
            return Err(Erro::Protocolo(FRASE_CHAVE_DIFERENTE.into()));
        }
        Err(Erro::Rede(e)) => {
            conn.fechar("");
            return Err(Erro::Protocolo(format!(
                "o outro PC fechou a conexao durante o handshake ({e}). Pode ser chave \
                 diferente do lado de la', ou versao diferente do programa"
            )));
        }
    };
    let enviado = resposta.get("hmac").and_then(Value::as_str).unwrap_or("");
    if !comparar_em_tempo_constante(enviado, &assinar(segredo, &nonce)) {
        conn.fechar("");
        return Err(Erro::Protocolo(FRASE_CHAVE_DIFERENTE.into()));
    }
    let mut ok = Map::new();
    ok.insert("ok".into(), json!(true));
    conn.enviar(&mesclar(ok, info))?;
    conn.terminar_handshake();
    Ok((conn, resposta))
}

fn abrir_tcp(ip: &str, porta: u16) -> io::Result<TcpStream> {
    let enderecos: Vec<SocketAddr> = match format!("{ip}:{porta}").parse::<SocketAddr>() {
        Ok(a) => vec![a],
        Err(_) => (ip, porta).to_socket_addrs()?.collect(),
    };
    let mut ultimo = io::Error::new(io::ErrorKind::NotFound, format!("sem endereco para {ip}"));
    for a in enderecos {
        match TcpStream::connect_timeout(&a, TEMPO_PARA_ABRIR) {
            Ok(s) => return Ok(s),
            Err(e) => ultimo = e,
        }
    }
    Err(ultimo)
}

/// Lado cliente do handshake. Devolve (conexao, hello do servidor).
pub fn conectar(ip: &str, porta: u16, segredo: &str, info: &Value) -> Resultado<(Conexao, Value)> {
    let sock = abrir_tcp(ip, porta)?;
    let conn = Conexao::nova(sock, chave_fernet(segredo))?;

    let nonce = conn.receber_bruto()?;
    if nonce.len() != 32 {
        conn.fechar("");
        return Err(Erro::Protocolo("nonce do servidor com tamanho inesperado".into()));
    }
    let mut oi = Map::new();
    oi.insert("hmac".into(), json!(assinar(segredo, &nonce)));
    conn.enviar(&mesclar(oi, info))?;

    let ola = match conn.receber() {
        Ok(o) => o,
        // Silencio nao e' recusa: a chave nao tem culpa.
        Err(Erro::Rede(e)) if e.kind() == io::ErrorKind::TimedOut => {
            conn.fechar("");
            return Err(Erro::Rede(e));
        }
        Err(_) => {
            conn.fechar("");
            // O servidor fecha sem responder justamente quando a chave nao confere.
            return Err(Erro::Protocolo(
                "o servidor recusou a conexao: a CHAVE deste PC provavelmente e' diferente \
                 da dele -- compare as duas e use a mesma nos dois"
                    .into(),
            ));
        }
    };
    if ola.get("ok").map_or(true, |v| v == &json!(false) || v.is_null()) {
        conn.fechar("");
        return Err(Erro::Protocolo("servidor recusou o handshake".into()));
    }
    conn.terminar_handshake();
    Ok((conn, ola))
}

#[cfg(test)]
mod testes {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    #[test]
    fn base64_url_igual_ao_do_python() {
        // python: base64.urlsafe_b64encode(hashlib.sha256(b"segredo").digest())
        let d = Sha256::digest(b"segredo");
        assert_eq!(base64_url::codificar(&d), "o2yscdGkShWToi2YQDRVvS1vc35GXEzz_OrSk4GggzU=");
    }

    #[test]
    fn hmac_igual_ao_do_python() {
        // python: hmac.new(b"segredo", b"\x00"*32, sha256).hexdigest()
        assert_eq!(
            assinar("segredo", &[0u8; 32]),
            "374def3257ae999714654413a6e041014275d05fcb2630db5569c61e793e2fd4"
        );
    }

    fn par(segredo_s: &str, segredo_c: &str) -> (Resultado<(Conexao, Value)>, Resultado<(Conexao, Value)>) {
        let ouvinte = TcpListener::bind("127.0.0.1:0").unwrap();
        let porta = ouvinte.local_addr().unwrap().port();
        let s = segredo_s.to_string();
        let servidor = thread::spawn(move || {
            let (sock, _) = ouvinte.accept().unwrap();
            aceitar(sock, &s, &json!({"papel": "servidor", "nome": "dir"}))
        });
        let cliente = conectar("127.0.0.1", porta, segredo_c, &json!({"papel": "cliente", "nome": "esq"}));
        (servidor.join().unwrap(), cliente)
    }

    #[test]
    fn handshake_e_troca_de_mensagens() {
        let (s, c) = par("mesma-chave", "mesma-chave");
        let (conn_s, ola_c) = s.unwrap();
        let (conn_c, ola_s) = c.unwrap();
        assert_eq!(ola_c["nome"], "esq");
        assert_eq!(ola_s["nome"], "dir");
        assert_eq!(ola_s["ok"], true);
        conn_s.enviar(&json!({"t": "mv", "dx": 3, "dy": -4})).unwrap();
        assert_eq!(conn_c.receber().unwrap()["dx"], 3);
        conn_c.enviar(&json!({"t": "pong", "ts": 1.5})).unwrap();
        assert_eq!(conn_s.receber().unwrap()["ts"], 1.5);
    }

    #[test]
    fn chave_diferente_e_recusada_dos_dois_lados() {
        let (s, c) = par("uma", "outra");
        assert!(matches!(s, Err(Erro::Protocolo(_))));
        assert!(matches!(c, Err(Erro::Protocolo(_))));
    }

    #[test]
    fn servidor_que_aceita_e_nao_fala_nao_prende_o_cliente() {
        let ouvinte = TcpListener::bind("127.0.0.1:0").unwrap();
        let porta = ouvinte.local_addr().unwrap().port();
        let inicio = Instant::now();
        let r = conectar("127.0.0.1", porta, "k", &json!({}));
        assert!(matches!(r, Err(Erro::Rede(e)) if e.kind() == io::ErrorKind::TimedOut));
        assert!(inicio.elapsed() < PRAZO_DO_HANDSHAKE + Duration::from_secs(1));
    }

    #[test]
    fn depois_do_handshake_o_silencio_longo_nao_derruba() {
        let (s, c) = par("k", "k");
        let (conn_s, conn_c) = (s.unwrap().0, c.unwrap().0);
        assert!(conn_c.limite().is_none() && conn_s.limite().is_none());
        let t = thread::spawn(move || conn_c.receber().map(|m| m["ok"].clone()));
        thread::sleep(PRAZO_DO_HANDSHAKE + Duration::from_millis(500));
        conn_s.enviar(&json!({"ok": 7})).unwrap();
        assert_eq!(t.join().unwrap().unwrap(), 7);
    }

    #[test]
    fn envio_que_falha_fecha_a_conexao() {
        let (s, c) = par("k", "k");
        let (_conn_s, conn_c) = (s.unwrap().0, c.unwrap().0); // o outro lado nunca le
        let grande = json!({"d": "x".repeat(8 * 1024 * 1024)});
        let falhou = (0..4).any(|_| conn_c.enviar(&grande).is_err());
        assert!(falhou);
        assert!(conn_c.motivo_do_fecho().contains("o envio falhou"));
        assert!(conn_c.receber().is_err());
    }

    #[test]
    fn fechar_acorda_o_receber_e_guarda_o_motivo() {
        let (s, c) = par("k", "k");
        let conn_c = std::sync::Arc::new(c.unwrap().0);
        let _conn_s = s.unwrap().0;
        let outra = conn_c.clone();
        let t = thread::spawn(move || outra.receber());
        thread::sleep(Duration::from_millis(100));
        conn_c.fechar("vigia");
        assert!(t.join().unwrap().is_err());
        assert_eq!(conn_c.motivo_do_fecho(), "vigia");
    }
}
