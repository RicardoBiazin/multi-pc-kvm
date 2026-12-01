//! Descoberta do servidor na rede local: so' a parte de OUVIR o farol UDP.
//! Porta de `descoberta.py` (`Farol._ouvir` + `ip_do_servidor`).
//!
//! O servidor em Python anuncia, de 2 em 2 s e por broadcast na porta 24811,
//! um JSON `{"app": "2pc_1Kit", "id", "nome", "papel", "chave", ...}`. O pacote
//! NAO leva a chave, so' os 8 primeiros digitos do SHA-256 dela. Este agente
//! so' escuta: quando o IP do servidor do layout nao responde (DHCP, roteador
//! novo) ele tenta o IP de quem se anuncia como servidor com a mesma chave. O
//! pacote UDP nao e' autenticado: o pior que um anuncio falso consegue e' uma
//! tentativa de conexao que o handshake HMAC recusa.

use std::collections::HashMap;
use std::net::{SocketAddr, UdpSocket};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::Value;
use sha2::{Digest, Sha256};
use socket2::{Domain, Protocol, Socket, Type};

use crate::{aviso, depurar, info};

pub const PORTA: u16 = 24811;
/// Sem noticias ha' mais que isto = sumiu.
const VALIDADE: Duration = Duration::from_secs(8);
/// Marca do PROTOCOLO no anuncio (nao e' nome de exibicao; ver `descoberta.py`).
const MARCA: &str = "2pc_1Kit";

/// Identifica a chave sem revelar nada util sobre ela: 8 primeiros hex do SHA-256.
pub fn impressao_da_chave(chave: &str) -> String {
    if chave.is_empty() {
        return String::new();
    }
    let h = Sha256::digest(chave.as_bytes());
    h.iter().take(4).map(|b| format!("{b:02x}")).collect()
}

#[derive(Debug, Clone)]
struct Achado {
    nome: String,
    ip: String,
    papel: String,
    chave: String,
    visto_em: Instant,
}

#[derive(Default)]
struct Lista {
    achados: HashMap<String, Achado>,
}

impl Lista {
    /// Interpreta um datagrama. `origem` e' o IP de quem mandou: vale mais que o anunciado.
    fn processar(&mut self, dados: &[u8], origem: &str, agora: Instant) {
        let Ok(msg) = serde_json::from_slice::<Value>(dados) else { return };
        if msg.get("app").and_then(Value::as_str) != Some(MARCA) {
            return;
        }
        let Some(id) = msg.get("id").and_then(Value::as_str) else { return };
        let nome = msg.get("nome").and_then(Value::as_str).unwrap_or("").trim();
        if nome.is_empty() {
            return;
        }
        let texto = |c: &str| msg.get(c).and_then(Value::as_str).unwrap_or("").to_string();
        self.achados.insert(
            id.to_string(),
            Achado { nome: nome.to_string(), ip: origem.to_string(), papel: texto("papel"), chave: texto("chave"), visto_em: agora },
        );
    }

    /// IP pelo qual o servidor `nome` esta' se anunciando agora, ou `None`.
    ///
    /// So' vale anuncio de SERVIDOR com a mesma impressao da chave (e o mesmo
    /// nome, ou o unico servidor da rede).
    fn ip_do_servidor(&self, nome: &str, impressao: &str, agora: Instant) -> Option<String> {
        let mut servidores: Vec<&Achado> = self
            .achados
            .values()
            .filter(|d| d.papel == "servidor" && d.chave == impressao && agora.duration_since(d.visto_em) < VALIDADE)
            .collect();
        servidores.sort_by(|a, b| a.nome.to_lowercase().cmp(&b.nome.to_lowercase()));
        if let Some(d) = servidores.iter().find(|d| d.nome == nome) {
            return Some(d.ip.clone());
        }
        // Outro nome: o PC do servidor foi renomeado ou trocado (22/11/2026). Com
        // a chave igual e UM unico servidor na rede, so' pode ser ele.
        if servidores.len() == 1 {
            return Some(servidores[0].ip.clone());
        }
        None
    }
}

pub struct Descoberta {
    lista: Arc<Mutex<Lista>>,
    parar: Arc<AtomicBool>,
    fio: Option<JoinHandle<()>>,
}

impl Descoberta {
    /// Abre a escuta em `porta`. `None` (so' com aviso) se nao der: o agente
    /// funciona sem, so' nao acha o servidor que mudou de IP.
    pub fn iniciar(porta: u16) -> Option<Descoberta> {
        let sock = match abrir(porta) {
            Ok(s) => s,
            Err(e) => {
                aviso!("descoberta", "nao consegui escutar o farol na porta {porta}: {e}");
                return None;
            }
        };
        info!("descoberta", "escutando o farol na porta UDP {porta}");
        let lista = Arc::new(Mutex::new(Lista::default()));
        let parar = Arc::new(AtomicBool::new(false));
        let fio = {
            let (lista, parar) = (lista.clone(), parar.clone());
            thread::Builder::new().name("descoberta".into()).spawn(move || ouvir(&sock, &lista, &parar)).ok()?
        };
        Some(Descoberta { lista, parar, fio: Some(fio) })
    }

    pub fn ip_do_servidor(&self, nome: &str, chave: &str) -> Option<String> {
        let l = self.lista.lock().unwrap_or_else(|e| e.into_inner());
        l.ip_do_servidor(nome, &impressao_da_chave(chave), Instant::now())
    }
}

impl Drop for Descoberta {
    fn drop(&mut self) {
        self.parar.store(true, Ordering::SeqCst);
        if let Some(f) = self.fio.take() {
            let _ = f.join();
        }
    }
}

/// UDP com SO_REUSEADDR: a janela e o agente em Python tambem escutam esta
/// porta, e todos precisam receber o broadcast.
fn abrir(porta: u16) -> std::io::Result<UdpSocket> {
    let s = Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP))?;
    s.set_reuse_address(true)?;
    s.bind(&SocketAddr::from(([0, 0, 0, 0], porta)).into())?;
    s.set_read_timeout(Some(Duration::from_millis(500)))?;
    Ok(s.into())
}

fn ouvir(sock: &UdpSocket, lista: &Mutex<Lista>, parar: &AtomicBool) {
    let mut buf = [0u8; 2048];
    while !parar.load(Ordering::SeqCst) {
        match sock.recv_from(&mut buf) {
            Ok((n, origem)) => {
                lista.lock().unwrap_or_else(|e| e.into_inner()).processar(&buf[..n], &origem.ip().to_string(), Instant::now());
            }
            // Timeout (WouldBlock/TimedOut): so' da' a volta e confere `parar`.
            // O Windows tambem devolve WSAECONNRESET (10054) em UDP quando um
            // envio nosso bateu numa porta fechada; nao enviamos, mas e' inofensivo.
            Err(e) => depurar!("descoberta", "recv: {e}"),
        }
    }
}

#[cfg(test)]
mod testes {
    use super::*;

    fn anuncio(id: &str, nome: &str, papel: &str, chave: &str) -> Vec<u8> {
        serde_json::to_vec(&serde_json::json!({
            "app": MARCA, "id": id, "nome": nome, "papel": papel, "chave": chave, "porta": 24810, "ip": "1.2.3.4"
        }))
        .unwrap()
    }

    #[test]
    fn impressao_igual_a_do_python() {
        // descoberta.impressao_da_chave("chave-de-teste") no Python
        assert_eq!(impressao_da_chave("abc"), "ba7816bf");
        assert_eq!(impressao_da_chave(""), "");
    }

    #[test]
    fn acha_o_servidor_pelo_nome_e_usa_a_origem_do_pacote() {
        let t = Instant::now();
        let mut l = Lista::default();
        l.processar(&anuncio("a", "dir", "servidor", "k1"), "10.0.0.7", t);
        l.processar(&anuncio("b", "outro", "servidor", "k1"), "10.0.0.8", t);
        assert_eq!(l.ip_do_servidor("dir", "k1", t).as_deref(), Some("10.0.0.7"));
    }

    #[test]
    fn um_unico_servidor_vale_mesmo_com_nome_diferente_mas_dois_nao() {
        let t = Instant::now();
        let mut l = Lista::default();
        l.processar(&anuncio("a", "novo-nome", "servidor", "k1"), "10.0.0.7", t);
        assert_eq!(l.ip_do_servidor("dir", "k1", t).as_deref(), Some("10.0.0.7"));
        l.processar(&anuncio("b", "outro", "servidor", "k1"), "10.0.0.8", t);
        assert_eq!(l.ip_do_servidor("dir", "k1", t), None);
    }

    #[test]
    fn ignora_cliente_chave_diferente_marca_errada_e_lixo() {
        let t = Instant::now();
        let mut l = Lista::default();
        l.processar(&anuncio("a", "dir", "cliente", "k1"), "10.0.0.7", t);
        l.processar(&anuncio("b", "dir", "servidor", "k2"), "10.0.0.8", t);
        l.processar(b"nao e' json", "10.0.0.9", t);
        l.processar(br#"{"app":"outra","id":"c","nome":"dir","papel":"servidor","chave":"k1"}"#, "10.0.0.10", t);
        assert_eq!(l.ip_do_servidor("dir", "k1", t), None);
    }

    #[test]
    fn anuncio_velho_some() {
        let t = Instant::now();
        let mut l = Lista::default();
        l.processar(&anuncio("a", "dir", "servidor", "k1"), "10.0.0.7", t);
        assert!(l.ip_do_servidor("dir", "k1", t + Duration::from_secs(7)).is_some());
        assert!(l.ip_do_servidor("dir", "k1", t + Duration::from_secs(9)).is_none());
    }

    #[test]
    fn escuta_de_verdade_numa_porta_livre() {
        // porta efemera: nunca a 24811 de quem estiver usando o KVM nesta maquina
        let probe = UdpSocket::bind("127.0.0.1:0").unwrap();
        let porta = probe.local_addr().unwrap().port();
        drop(probe);
        let d = Descoberta::iniciar(porta).expect("abrir");
        let envio = UdpSocket::bind("127.0.0.1:0").unwrap();
        envio.send_to(&anuncio("a", "dir", "servidor", &impressao_da_chave("seg")), ("127.0.0.1", porta)).unwrap();
        let fim = Instant::now() + Duration::from_secs(3);
        let mut ip = None;
        while ip.is_none() && Instant::now() < fim {
            ip = d.ip_do_servidor("dir", "seg");
            thread::sleep(Duration::from_millis(50));
        }
        assert_eq!(ip.as_deref(), Some("127.0.0.1"));
    }
}
