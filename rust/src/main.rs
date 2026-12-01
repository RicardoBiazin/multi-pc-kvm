//! Agente do Multi PC - KVM em Rust (papel CLIENTE, v0.1).
//!
//!     kvm-agente.exe                      le o config.json do programa em Python e conecta
//!     kvm-agente.exe --config C:\x.json   outro config
//!     kvm-agente.exe --simular            nao injeta nada: so' registra no log
//!     kvm-agente.exe --simular --telas "0,0,1920,1080;1920,0,1280,720"
//!                                         monitores de mentira (so' com --simular; testes)
//!     kvm-agente.exe --sem-descoberta     nao escuta o farol UDP (nao acha servidor que mudou de IP)
//!     kvm-agente.exe --prancheta-simulada P  (com --simular) area de transferencia de mentira em P
//!     kvm-agente.exe --log C:\x.log       onde escrever o log
//!     kvm-agente.exe -v                   log detalhado
//!
//! Conversa com o servidor em Python pelo MESMO protocolo (ver `protocolo.rs`).

mod alvo;
mod arquivos;
mod cliente;
mod config;
mod descoberta;
mod desktop;
mod energia;
mod geometria;
mod imagem;
mod injetor;
mod politica;
mod prancheta;
mod protocolo;
mod redes;
mod sessao;
mod registro;
mod tela;

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use windows_sys::Win32::System::Console::SetConsoleCtrlHandler;

const VERSAO: &str = env!("CARGO_PKG_VERSION");

static PARAR: AtomicBool = AtomicBool::new(false);

unsafe extern "system" fn ao_pedir_para_parar(_tipo: u32) -> i32 {
    PARAR.store(true, Ordering::SeqCst);
    1
}

struct Argumentos {
    config: Option<PathBuf>,
    log: Option<PathBuf>,
    simular: bool,
    /// Porta do farol (so' testes: a real e' a 24811, usada pelo KVM em producao).
    porta_farol: u16,
    sem_descoberta: bool,
    /// Pasta que comanda a area de transferencia de mentira (so' com --simular; testes).
    prancheta_simulada: Option<PathBuf>,
    /// Onde gravar os arquivos recebidos (so' testes; o normal e' o %APPDATA% de quem cola).
    pasta_recebidos: Option<PathBuf>,
    /// O desktop em que o supervisor lancou este agente (Default, Winlogon...).
    desktop: Option<String>,
    /// Onde anotar o desktop novo quando a tela troca (o supervisor le' de la').
    bilhete: Option<PathBuf>,
    /// So' testes (com --simular): arquivo cujo conteudo e' o "desktop de entrada".
    desktop_de_entrada_em: Option<PathBuf>,
    telas: Option<Vec<(i32, i32, i32, i32)>>,
    verboso: bool,
    versao: bool,
}

/// `"x,y,l,a;x,y,l,a"` -> retangulos.
fn ler_telas(texto: &str) -> Result<Vec<(i32, i32, i32, i32)>, String> {
    texto
        .split(';')
        .map(|t| {
            let n: Result<Vec<i32>, _> = t.split(',').map(|v| v.trim().parse::<i32>()).collect();
            match n.map_err(|e| format!("--telas: {e}"))?.as_slice() {
                [x, y, l, a] if *l > 0 && *a > 0 => Ok((*x, *y, *l, *a)),
                _ => Err(format!("--telas: '{t}' nao e' x,y,largura,altura")),
            }
        })
        .collect()
}

fn ler_argumentos() -> Result<Argumentos, String> {
    let mut a = Argumentos { config: None, log: None, simular: false, porta_farol: descoberta::PORTA, sem_descoberta: false, prancheta_simulada: None, pasta_recebidos: None, desktop: None, bilhete: None, desktop_de_entrada_em: None, telas: None, verboso: false, versao: false };
    let mut it = std::env::args().skip(1);
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--config" => a.config = Some(it.next().ok_or("--config pede um caminho")?.into()),
            "--log" => a.log = Some(it.next().ok_or("--log pede um caminho")?.into()),
            "--simular" => a.simular = true,
            "--porta-farol" => {
                a.porta_farol = it.next().and_then(|p| p.parse().ok()).ok_or("--porta-farol pede um numero de porta")?
            }
            "--sem-descoberta" => a.sem_descoberta = true,
            "--desktop" => a.desktop = Some(it.next().ok_or("--desktop pede um nome")?),
            "--bilhete" => a.bilhete = Some(it.next().ok_or("--bilhete pede um caminho")?.into()),
            "--desktop-de-entrada-em" => {
                a.desktop_de_entrada_em = Some(it.next().ok_or("--desktop-de-entrada-em pede um caminho")?.into())
            }
            "--pasta-recebidos" => a.pasta_recebidos = Some(it.next().ok_or("--pasta-recebidos pede uma pasta")?.into()),
            "--prancheta-simulada" => {
                a.prancheta_simulada = Some(it.next().ok_or("--prancheta-simulada pede uma pasta")?.into())
            }
            "--telas" => a.telas = Some(ler_telas(&it.next().ok_or("--telas pede a lista")?)?),
            "-v" | "--verboso" => a.verboso = true,
            "--versao" => a.versao = true,
            outro => return Err(format!("argumento desconhecido: {outro}")),
        }
    }
    Ok(a)
}

fn main() -> ExitCode {
    let args = match ler_argumentos() {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            return ExitCode::from(2);
        }
    };
    if args.versao {
        println!("kvm-agente {VERSAO}");
        return ExitCode::SUCCESS;
    }

    let caminho = args.config.clone().unwrap_or_else(config::caminho_padrao);
    registro::iniciar(args.log.as_deref(), args.verboso);
    let cfg = match config::Config::carregar(&caminho) {
        Ok(c) => c,
        Err(e) => {
            error_exit(&e);
            return ExitCode::from(2);
        }
    };

    tela::ativar_dpi(); // antes de qualquer leitura de coordenada
    let (geometria, telas) = match (&args.telas, args.simular) {
        (Some(falsas), true) => {
            let x0 = falsas.iter().map(|t| t.0).min().unwrap_or(0);
            let y0 = falsas.iter().map(|t| t.1).min().unwrap_or(0);
            let x1 = falsas.iter().map(|t| t.0 + t.2).max().unwrap_or(0);
            let y1 = falsas.iter().map(|t| t.1 + t.3).max().unwrap_or(0);
            let telas = falsas.iter().enumerate().map(|(i, &(x, y, w, h))| (x, y, w, h, i == 0)).collect();
            ((x0, y0, x1 - x0, y1 - y0), telas)
        }
        (Some(_), false) => {
            eprintln!("--telas so' vale com --simular");
            return ExitCode::from(2);
        }
        _ => (tela::geometria_virtual(), tela::monitores()),
    };
    info!(
        "app",
        "kvm-agente v{VERSAO} | este PC: '{}' | desktop virtual {}x{} em ({},{}) | {} monitor(es): {}",
        cfg.este_pc,
        geometria.2,
        geometria.3,
        geometria.0,
        geometria.1,
        telas.len(),
        telas
            .iter()
            .map(|&(x, y, w, h, p)| format!("{w}x{h} em ({x},{y}){}", if p { "*" } else { "" }))
            .collect::<Vec<_>>()
            .join(", ")
    );
    info!("app", "configuracao: {}", caminho.display());
    if args.simular {
        info!("app", "MODO SIMULADO: nada sera injetado no Windows");
    }

    // SAFETY: o handler so' escreve num atomico.
    unsafe { SetConsoleCtrlHandler(Some(ao_pedir_para_parar), 1) };
    let parar = Arc::new(AtomicBool::new(false));
    {
        // Liga o atomico do console ao `Arc` que o cliente consulta.
        let parar = parar.clone();
        std::thread::spawn(move || loop {
            if PARAR.load(Ordering::SeqCst) {
                parar.store(true, Ordering::SeqCst);
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        });
    }

    let retangulos = tela::so_retangulos(&telas);
    let injetor: Box<dyn injetor::Injetor> = if args.simular {
        Box::new(injetor::InjetorSimulado::new(geometria, &retangulos))
    } else {
        Box::new(injetor::InjetorWin32::new())
    };
    let descoberta = if args.sem_descoberta { None } else { descoberta::Descoberta::iniciar(args.porta_farol) };
    if let Some(p) = &args.pasta_recebidos {
        arquivos::forcar_pasta_de_recebidos(p.clone());
    }
    // Simulado, a area de transferencia tambem e' de mentira: o teste nunca mexe
    // no clipboard de quem estiver usando a maquina.
    let area: Arc<dyn prancheta::Area> = match (&args.prancheta_simulada, args.simular) {
        (Some(pasta), true) => Arc::new(prancheta::AreaSimulada::new(pasta.clone())),
        (Some(_), false) => {
            eprintln!("--prancheta-simulada so' vale com --simular");
            return ExitCode::from(2);
        }
        (None, true) => Arc::new(prancheta::AreaSimulada::new(std::env::temp_dir().join("kvm-agente-prancheta-simulada"))),
        (None, false) => Arc::new(prancheta::AreaWin32),
    };
    // Desligar o PC e' destrutivo: simulado, so' vai para o log.
    let energia: Arc<dyn energia::Executor> =
        if args.simular { Arc::new(energia::ExecutorSimulado) } else { Arc::new(energia::ExecutorReal) };
    // Instancia unica, como o motor em Python (mesmo mutex): dois motores disputam os
    // hooks e a porta. Simulado, nunca: o KVM de verdade desta maquina pode estar no ar.
    let _trava = if args.simular {
        None
    } else {
        match desktop::Trava::tomar() {
            Ok(t) => t,
            Err(()) => {
                erro!("app", "o programa ja' esta' rodando nesta maquina (inicio automatico ou outra janela)");
                return ExitCode::from(desktop::SAIDA_JA_RODANDO as u8);
            }
        }
    };

    // Vigia a troca de desktop (tela de bloqueio) quando o supervisor lancou o agente
    // com --desktop: hook e SendInput valem para um desktop so'.
    let saida = Arc::new(std::sync::atomic::AtomicI32::new(0));
    let parar_tudo = parar.clone();
    let _vigia = args.desktop.as_ref().map(|nome| {
        let meu = if args.simular { Some(nome.clone()) } else { desktop::meu_desktop() };
        info!("app", "agente no desktop {} (entrada: {})", meu.as_deref().unwrap_or("?"), desktop::desktop_de_entrada().as_deref().unwrap_or("?"));
        let fonte: Arc<dyn desktop::FonteDeDesktop> = match (&args.desktop_de_entrada_em, args.simular) {
            (Some(arq), true) => Arc::new(desktop::FonteEmArquivo(arq.clone())),
            _ => Arc::new(desktop::FonteReal),
        };
        // Nasceu no desktop errado (a tela mudou entre o lance e o start): sai ja'.
        if let Some(novo) = desktop::trocou(meu.as_deref(), fonte.entrada().as_deref()) {
            if let Some(b) = &args.bilhete {
                let _ = desktop::gravar_bilhete(b, &novo);
            }
            saida.store(desktop::SAIDA_TROCOU_DESKTOP, std::sync::atomic::Ordering::SeqCst);
            parar.store(true, std::sync::atomic::Ordering::SeqCst);
        }
        desktop::vigiar(meu, fonte, args.bilhete.clone(), parar.clone(), saida.clone())
    });

    let mut c = cliente::Cliente::new(cfg, injetor, geometria, retangulos, parar, args.simular, descoberta, area, energia);
    c.executar();
    parar_tudo.store(true, std::sync::atomic::Ordering::SeqCst); // acorda o vigia
    if let Some(v) = _vigia {
        let _ = v.join();
    }
    info!("app", "encerrado");
    ExitCode::from(saida.load(std::sync::atomic::Ordering::SeqCst) as u8)
}

fn error_exit(texto: &str) {
    erro!("app", "{texto}");
}
