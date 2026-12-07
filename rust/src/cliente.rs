//! Papel cliente: recebe o input do servidor e injeta como se fosse local.
//! Porta de `cliente.py` (so' o caminho de RECEBER, ver "O que ainda nao faz").
//!
//! O cliente mantem a *posicao virtual* do cursor (`alvo::Alvo`). Ela avanca
//! com os deltas que chegam pela rede; quando passa de uma aresta, ele avisa o
//! servidor por qual lado saiu e para de injetar. Quem decide para onde o
//! cursor vai e' o servidor, que tem o layout.
//!
//! O que ainda nao faz (cai em "ignorado" no log, sem derrubar a conexao):
//! audio, comando bidirecional (hooks do
//! teclado e do mouse locais), energia (`energia`: desligar/hibernar sao
//! cursor virtual e gravar o layout recebido em disco (quem escreve o config e' a
//! janela em Python).

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::alvo::Alvo;
use crate::config::{Config, Pc};
use crate::descoberta::Descoberta;
use crate::energia::{self, Acao, Executor};
use crate::geometria::Monitor;
use crate::injetor::Injetor;
use crate::politica::Politica;
use crate::prancheta::{Area, Conteudo, Sincronizador};
use crate::protocolo::{self, Conexao, Erro};
use crate::redes;
use crate::tela;
use crate::{aviso, depurar, erro, info};

/// Era 3 s: o servidor reinicia ao bloquear a tela e cada segundo conta.
const ESPERA_RECONEXAO: Duration = Duration::from_millis(500);
/// O servidor recusou por configuracao: insistir nao adianta.
const ESPERA_APOS_RECUSA: Duration = Duration::from_secs(15);
/// Teto da espera pela resposta do servidor a um `sair`. Generoso de proposito:
/// a conexao e' TCP, entao mensagem nao se perde -- ou chega, ou o socket cai.
/// Existe para o servidor que trava sem fechar o socket, nao para latencia.
const ESPERA_MAXIMA: Duration = Duration::from_secs(5);
/// O servidor manda um ping a cada 2,5 s. Se NADA chega por este tempo a
/// conexao morreu em silencio (quatro pings perdidos).
const SEM_SINAL_DO_SERVIDOR: Duration = Duration::from_secs(10);
/// Quem sabe se Shift/Ctrl estao apertados e' o teclado de quem COMANDA, nao
/// este PC: aqui a regra do modificador e' dada como cumprida e o servidor decide.
const TODOS_OS_MODIFICADORES: [&str; 2] = ["shift", "ctrl"];

enum Fluxo {
    /// O servidor recusou este PC (config errada).
    Recusado(String),
    Rede(Erro),
}

impl From<Erro> for Fluxo {
    fn from(e: Erro) -> Self {
        Fluxo::Rede(e)
    }
}

pub struct Cliente {
    cfg: Config,
    politica: Politica,
    injetor: Box<dyn Injetor>,
    alvo: Alvo,
    geometria: (i32, i32, i32, i32),
    monitores: Vec<Monitor>,
    remoto: bool,
    /// `true` entre mandar `sair` e o servidor responder.
    aguardando: bool,
    esperando_desde: Instant,
    parar: Arc<AtomicBool>,
    acordado: tela::ManterAcordado,
    simular: bool,
    /// Escuta do farol: acha o servidor que mudou de IP. `None` = sem descoberta.
    descoberta: Option<Descoberta>,
    /// A area de transferencia deste PC (Windows ou de mentira, nos testes).
    area: Arc<dyn Area>,
    /// Quem roda o `shutdown.exe` (de mentira em `--simular`).
    energia: Arc<dyn Executor>,
    /// O sincronizador da conexao atual (nasce e morre com ela).
    sinc: Option<Arc<Sincronizador>>,
    avisos: std::collections::HashMap<String, Instant>,
    pub ultimo_erro: String,
}

impl Cliente {
    pub fn new(
        cfg: Config,
        injetor: Box<dyn Injetor>,
        geometria: (i32, i32, i32, i32),
        monitores: Vec<Monitor>,
        parar: Arc<AtomicBool>,
        simular: bool,
        descoberta: Option<Descoberta>,
        area: Arc<dyn Area>,
        energia: Arc<dyn Executor>,
    ) -> Self {
        let politica = Politica::de_json(Some(&cfg.opcoes));
        let (x0, y0, largura, altura) = geometria;
        Cliente {
            alvo: Alvo::new(x0, y0, largura, altura, monitores.clone()),
            cfg,
            politica,
            injetor,
            geometria,
            monitores,
            remoto: false,
            aguardando: false,
            esperando_desde: Instant::now(),
            parar,
            acordado: tela::ManterAcordado::default(),
            simular,
            descoberta,
            area,
            energia,
            sinc: None,
            avisos: Default::default(),
            ultimo_erro: String::new(),
        }
    }

    fn parado(&self) -> bool {
        self.parar.load(Ordering::SeqCst)
    }

    /// Espera `d`, acordando cedo se pediram para parar. `true` = pararam.
    fn esperar(&self, d: Duration) -> bool {
        let fim = Instant::now() + d;
        while Instant::now() < fim {
            if self.parado() {
                return true;
            }
            thread::sleep(Duration::from_millis(50).min(fim.saturating_duration_since(Instant::now())));
        }
        self.parado()
    }

    /// Evita encher o log: tentamos reconectar a cada 0,5 s, sempre com o mesmo erro.
    fn avisar_uma_vez(&mut self, chave: String, texto: String) {
        let agora = Instant::now();
        if let Some(antes) = self.avisos.get(&chave) {
            if agora.duration_since(*antes) < Duration::from_secs(30) {
                return;
            }
        }
        self.avisos.insert(chave, agora);
        aviso!("cliente", "{texto}");
    }

    pub fn executar(&mut self) {
        self.laco();
    }

    fn apresentacao(&self) -> Value {
        let (_, _, largura, altura) = self.geometria;
        let host = std::env::var("COMPUTERNAME").unwrap_or_default();
        let monitores: Vec<Value> = self.monitores.iter().map(|&(x, y, w, h)| json!([x, y, w, h])).collect();
        json!({
            "papel": "cliente",
            "nome": self.cfg.este_pc,
            "host": host,
            "tela": [largura, altura],
            "monitores": monitores,
            // O servidor guarda os MACs para o Wake-on-LAN: com o cliente desligado
            // ja' e' tarde para perguntar.
            "macs": redes::macs_das_placas(),
        })
    }

    fn laco(&mut self) {
        while !self.parado() {
            // Relido a cada volta: o layout pode ter sido trocado pelo servidor.
            let Some(servidor) = self.cfg.servidor().cloned() else {
                erro!("cliente", "nenhum PC marcado como servidor no layout");
                return;
            };
            let mut destino = (servidor.ip.clone(), self.cfg.porta);
            let apresentacao = self.apresentacao();
            let mut conectado = protocolo::conectar(&destino.0, destino.1, &self.cfg.chave, &apresentacao);
            if conectado.is_err() {
                // O IP do layout nao respondeu. Se o servidor esta' se anunciando
                // na rede com OUTRO IP (DHCP, roteador novo), vai nele -- antes,
                // era preciso corrigir o IP a' mao nos dois PCs.
                let novo = self.descoberta.as_ref().and_then(|d| d.ip_do_servidor(&servidor.nome, &self.cfg.chave));
                if let Some(novo) = novo.filter(|n| *n != servidor.ip) {
                    info!(
                        "cliente",
                        "'{}' nao respondeu em {}, mas esta' se anunciando em {novo} -- tentando por la'",
                        servidor.nome,
                        servidor.ip
                    );
                    destino.0 = novo;
                    conectado = protocolo::conectar(&destino.0, destino.1, &self.cfg.chave, &apresentacao);
                }
            }
            let conn = match conectado {
                Ok((conn, _ola)) => Arc::new(conn),
                Err(e) => {
                    self.ultimo_erro = e.to_string();
                    self.avisar_uma_vez(
                        format!("conectar:{e}"),
                        format!(
                            "sem servidor em {}:{} ({e}); tentando a cada {:.1}s",
                            destino.0,
                            destino.1,
                            ESPERA_RECONEXAO.as_secs_f64()
                        ),
                    );
                    if self.esperar(ESPERA_RECONEXAO) {
                        return;
                    }
                    continue;
                }
            };
            info!("cliente", "conectado a '{}' ({}:{})", servidor.nome, destino.0, destino.1);
            self.ultimo_erro.clear();
            let espera = self.atender(conn);
            if self.esperar(espera) {
                return;
            }
        }
    }

    /// Devolve quanto esperar antes de tentar de novo.
    fn atender(&mut self, conn: Arc<Conexao>) -> Duration {
        let fim = Arc::new(AtomicBool::new(false));
        let sinal = Arc::new(Mutex::new(Instant::now()));
        if self.politica.bloquear_protetor {
            self.acordado.ligar();
        }
        let vigia = {
            let (conn, fim, sinal, parar) = (conn.clone(), fim.clone(), sinal.clone(), self.parar.clone());
            thread::Builder::new()
                .name("vigia-servidor".into())
                .spawn(move || vigiar_servidor(&conn, &fim, &sinal, &parar))
                .expect("thread do vigia")
        };

        // Um sincronizador por conexao: cada queda leva o dele junto.
        let sinc = Arc::new(Sincronizador::new(
            self.area.clone(),
            Box::new({
                let conn = conn.clone();
                move |m| conn.enviar(m).map_err(|e| e.to_string())
            }),
        ));
        sinc.compartilhar.store(self.politica.compartilhar_clipboard, Ordering::SeqCst);
        let fio_sinc = sinc.iniciar(fim.clone());
        self.sinc = Some(sinc);

        let mut espera = ESPERA_RECONEXAO;
        while !self.parado() {
            let msg = match conn.receber() {
                Ok(m) => m,
                Err(e) => {
                    self.ultimo_erro = e.to_string();
                    let motivo = conn.motivo_do_fecho();
                    // Quando fomos NOS que fechamos, o erro e' so' o `receber` sendo
                    // acordado: nao e' falha de rede.
                    let texto = if motivo.is_empty() { e.to_string() } else { motivo };
                    self.avisar_uma_vez(format!("queda:{texto}"), format!("conexao encerrada: {texto}"));
                    break;
                }
            };
            *sinal.lock().unwrap_or_else(|e| e.into_inner()) = Instant::now();
            match self.aplicar(&conn, &msg) {
                Ok(()) => {}
                Err(Fluxo::Recusado(motivo)) => {
                    self.ultimo_erro = motivo.clone();
                    erro!("cliente", "O SERVIDOR RECUSOU ESTE PC: {motivo}");
                    espera = ESPERA_APOS_RECUSA;
                    break;
                }
                Err(Fluxo::Rede(e)) => {
                    self.ultimo_erro = e.to_string();
                    self.avisar_uma_vez(format!("queda:{e}"), format!("conexao encerrada: {e}"));
                    break;
                }
            }
            *sinal.lock().unwrap_or_else(|e| e.into_inner()) = Instant::now();
        }

        // Sem a rede, o cursor remoto nao tem mais dono.
        self.acordado.desligar(); // a tela volta a poder apagar
        self.encerrar_remoto();
        fim.store(true, Ordering::SeqCst);
        conn.fechar("");
        let _ = vigia.join();
        let _ = fio_sinc.join();
        self.sinc = None;
        espera
    }

    /// Aceita a lista de PCs que veio do servidor: a fonte unica do layout.
    /// So' em memoria -- gravar o config e' coisa da janela em Python.
    fn adotar_layout(&mut self, msg: &Value) {
        let novos: Vec<Pc> = msg
            .get("layout")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(|d| {
                        Some(Pc {
                            nome: d.get("nome")?.as_str()?.trim().to_string(),
                            ip: d.get("ip").and_then(Value::as_str).unwrap_or("").trim().to_string(),
                            coluna: d.get("coluna").and_then(Value::as_i64).unwrap_or(0),
                            linha: d.get("linha").and_then(Value::as_i64).unwrap_or(0),
                            servidor: d.get("servidor").and_then(Value::as_bool).unwrap_or(false),
                        })
                    })
                    .collect()
            })
            .unwrap_or_default();
        let meu_nome = msg.get("seu_nome").and_then(Value::as_str).unwrap_or("").trim().to_string();
        if novos.is_empty() || meu_nome.is_empty() {
            return;
        }
        if self.cfg.este_pc == meu_nome && self.cfg.pcs == novos {
            return; // nada mudou
        }
        self.cfg.pcs = novos;
        self.cfg.este_pc = meu_nome.clone();
        info!(
            "cliente",
            "layout adotado do servidor '{}': aqui eu sou '{meu_nome}'; PCs: {}",
            msg.get("servidor").and_then(Value::as_str).unwrap_or("?"),
            self.cfg.pcs.iter().map(|p| p.nome.as_str()).collect::<Vec<_>>().join(", ")
        );
    }

    fn aplicar_opcoes(&mut self, d: Option<&Value>, conectado: bool) {
        let Some(d) = d.filter(|d| !d.is_null()) else { return };
        self.politica.atualizar(d);
        if let Some(sinc) = &self.sinc {
            sinc.compartilhar.store(self.politica.compartilhar_clipboard, Ordering::SeqCst);
        }
        if conectado && self.politica.bloquear_protetor {
            self.acordado.ligar();
        } else {
            self.acordado.desligar();
        }
    }

    fn aplicar(&mut self, conn: &Arc<Conexao>, msg: &Value) -> Result<(), Fluxo> {
        let tipo = msg.get("t").and_then(Value::as_str).unwrap_or("");
        match tipo {
            "ping" => {
                conn.enviar(&json!({"t": "pong", "ts": msg.get("ts").cloned().unwrap_or(Value::Null)}))?;
                return Ok(());
            }
            "recusado" => {
                let motivo = msg.get("motivo").and_then(Value::as_str).unwrap_or("sem motivo informado");
                return Err(Fluxo::Recusado(motivo.to_string()));
            }
            "config" => {
                self.adotar_layout(msg);
                self.aplicar_opcoes(msg.get("opcoes"), true);
                return Ok(());
            }
            "opcoes" => {
                self.aplicar_opcoes(msg.get("opcoes"), true);
                return Ok(());
            }
            "bloquear" => {
                // Ctrl+Alt+L duas vezes no servidor: todos os PCs bloqueiam.
                info!("cliente", "o servidor pediu para bloquear este PC");
                if self.simular {
                    info!("simulado", "bloquear_estacao");
                } else if !tela::bloquear_estacao() {
                    aviso!("cliente", "o Windows recusou bloquear este PC");
                }
                return Ok(());
            }
            "reconectar" => {
                conn.fechar("o servidor pediu para reconectar");
                return Ok(());
            }
            "entrar" => {
                self.aguardando = false;
                let de = msg.get("de").and_then(Value::as_str).unwrap_or("centro");
                let rel = msg.get("rel").and_then(Value::as_f64).unwrap_or(0.5);
                let (x, y) = self.alvo.entrar(de, rel);
                self.mover(x, y);
                if !self.remoto {
                    self.remoto = true;
                    info!("cliente", "controle recebido (entrou pela {de}, cursor em {},{})", x as i64, y as i64);
                }
                return Ok(());
            }
            "soltar" => {
                self.encerrar_remoto();
                return Ok(());
            }
            "clip" => {
                match (Conteudo::de_msg(msg), &self.sinc) {
                    (Some(c), Some(sinc)) => sinc.aplicar(&c),
                    // Arquivos chegam como `arq` + um `clip` final: ainda nao feitos.
                    _ => depurar!("cliente", "clip de formato que o agente Rust ainda nao aplica"),
                }
                return Ok(());
            }
            "energia" => {
                self.energia_do_servidor(msg.get("acao").and_then(Value::as_str).unwrap_or(""));
                return Ok(());
            }
            "arq" => {
                if let Some(sinc) = &self.sinc {
                    sinc.aplicar_arquivo(msg);
                }
                return Ok(());
            }
            // Ainda nao feitos neste agente: o Python/servidor segue valendo.
            "audio_envia" | "comando" | "devolver" => {
                depurar!("cliente", "mensagem '{tipo}' ignorada (nao implementada no agente Rust)");
                return Ok(());
            }
            _ => {}
        }

        if !self.remoto {
            return Ok(()); // evento atrasado
        }
        if self.aguardando && !self.desistiu_de_esperar() {
            return Ok(()); // a espera da decisao do servidor sobre o nosso 'sair'
        }

        match tipo {
            "mv" => {
                let dx = msg.get("dx").and_then(Value::as_f64).unwrap_or(0.0);
                let dy = msg.get("dy").and_then(Value::as_f64).unwrap_or(0.0);
                self.alvo.mover(dx, dy);
                if let Some((direcao, rel)) = self.alvo.saida() {
                    let (cheia, exe) = self.tela_cheia();
                    let motivo = self.politica.decidir(rel, cheia, &exe, &TODOS_OS_MODIFICADORES);
                    if !motivo.is_empty() {
                        // A regra da troca ja' diz nao: o cursor fica encostado.
                        let (x, y) = self.alvo.entrar(direcao, rel);
                        self.mover(x, y);
                        return Ok(());
                    }
                    // Quem decide se o cursor vai embora ou fica encostado e' o
                    // servidor, com `entrar` ou `soltar`. Ate' la so' paramos de injetar.
                    self.aguardando = true;
                    self.esperando_desde = Instant::now();
                    let mut sair = json!({"t": "sair", "dir": direcao, "rel": rel});
                    if cheia {
                        sair["cheia"] = json!(true);
                        sair["exe"] = json!(exe);
                    }
                    conn.enviar(&sair)?;
                    info!("cliente", "cursor saiu pela {direcao}; aguardando o servidor");
                    return Ok(());
                }
                let (x, y) = self.alvo.ponto();
                self.mover(x, y);
            }
            "btn" => {
                let b = msg.get("b").and_then(Value::as_str).unwrap_or("");
                let down = msg.get("down").and_then(Value::as_bool).unwrap_or(false);
                self.injetor.botao(b, down);
            }
            "whl" => {
                let d = msg.get("d").and_then(Value::as_i64).unwrap_or(0) as i32;
                let h = msg.get("h").and_then(Value::as_bool).unwrap_or(false);
                self.injetor.roda(d, h);
            }
            "key" => {
                let vk = msg.get("vk").and_then(Value::as_u64).unwrap_or(0) as u32;
                let sc = msg.get("sc").and_then(Value::as_u64).unwrap_or(0) as u32;
                let ext = msg.get("ext").and_then(Value::as_bool).unwrap_or(false);
                let down = msg.get("down").and_then(Value::as_bool).unwrap_or(false);
                self.injetor.tecla(vk, sc, ext, down);
            }
            outro => depurar!("cliente", "mensagem '{outro}' desconhecida"),
        }
        Ok(())
    }

    /// Desligar/hibernar/cancelar, a pedido do servidor. Em outra thread: o
    /// `shutdown.exe` demora, e este laco e' o que le' a conexao.
    fn energia_do_servidor(&self, acao: &str) {
        let Some(a) = Acao::de_texto(acao) else {
            depurar!("cliente", "acao de energia desconhecida: {acao:?}");
            return;
        };
        aviso!("cliente", "o servidor pediu: {} este PC", a.verbo());
        let ex = self.energia.clone();
        let _ = thread::Builder::new().name(format!("energia-{}", a.nome())).spawn(move || {
            let (ok, texto) = energia::executar(a, &*ex);
            if !ok {
                aviso!("cliente", "o Windows recusou ({}): {texto}", a.nome());
            }
        });
    }

    fn mover(&mut self, x: f64, y: f64) {
        self.injetor.mover_para(x, y);
    }

    /// `(cheia, exe)` deste PC: so' consulta o Windows se a regra pede.
    fn tela_cheia(&self) -> (bool, String) {
        if !self.politica.ignorar_tela_cheia || self.simular {
            return (false, String::new());
        }
        tela::app_em_tela_cheia()
    }

    /// Passou de `ESPERA_MAXIMA` sem resposta ao `sair`: volta a injetar. Sem
    /// isto a espera nao tem fim se o servidor travar sem fechar o socket.
    fn desistiu_de_esperar(&mut self) -> bool {
        if self.esperando_desde.elapsed() < ESPERA_MAXIMA {
            return false;
        }
        aviso!(
            "cliente",
            "o servidor nao respondeu ao 'sair' em {:.0}s; voltando a mover o cursor aqui",
            ESPERA_MAXIMA.as_secs_f64()
        );
        self.aguardando = false;
        true
    }

    fn encerrar_remoto(&mut self) {
        self.aguardando = false;
        self.alvo.parar();
        if !self.remoto {
            return;
        }
        self.remoto = false;
        self.injetor.soltar_modificadores();
        info!("cliente", "controle devolvido");
    }
}

/// Fecha a conexao que ficou muda: o laco de recepcao acorda e reconecta.
fn vigiar_servidor(conn: &Conexao, fim: &AtomicBool, sinal: &Mutex<Instant>, parar: &AtomicBool) {
    loop {
        for _ in 0..10 {
            thread::sleep(Duration::from_millis(100));
            if fim.load(Ordering::SeqCst) || parar.load(Ordering::SeqCst) {
                if parar.load(Ordering::SeqCst) {
                    conn.fechar("agente encerrando");
                }
                return;
            }
        }
        let mudo = sinal.lock().unwrap_or_else(|e| e.into_inner()).elapsed();
        if mudo > SEM_SINAL_DO_SERVIDOR {
            aviso!(
                "cliente",
                "o servidor ficou {:.0} s sem dar sinal; fechando a conexao para reconectar",
                mudo.as_secs_f64()
            );
            conn.fechar("servidor sem sinal");
            return;
        }
    }
}
