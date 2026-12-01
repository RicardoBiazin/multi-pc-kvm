//! Area de transferencia: texto (CF_UNICODETEXT) e imagem (CF_DIB). Porta de
//! `clipboard_win.py` -- SEM o plano B por OLE e SEM o truque do usuario logado
//! para LER arquivos quando o agente e' SYSTEM; ver "O que ainda nao faz" no README.
//! Arquivos (CF_HDROP) vao e voltam por `arquivos.rs`.
//!
//! A deteccao de mudanca e' por polling de `GetClipboardSequenceNumber` (0,3 s):
//! mais simples que `AddClipboardFormatListener` (pediria uma janela oculta com
//! laco de mensagens) e suficiente para uso interativo.
//!
//! O trabalho de verdade fica atras do trait [`Area`]: o `Sincronizador` nao sabe
//! se fala com o Windows ([`AreaWin32`]) ou com uma area de mentira
//! ([`AreaSimulada`], para os testes -- que nunca devem mexer no clipboard de quem
//! estiver usando a maquina).

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use base64::Engine;
use base64::engine::general_purpose::STANDARD as B64;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::arquivos::{self, Recepcao};
use crate::imagem;
use crate::{aviso, depurar, info};

const INTERVALO: Duration = Duration::from_millis(300);
/// Publicar no clipboard nao e' atomico para quem observa: da' para pegar o
/// instante em que so' os formatos proprios do programa entraram e o texto ainda
/// nao. Uma olhada so' perderia a copia para sempre (a sequencia seria confirmada).
const TENTATIVAS_DE_LEITURA: u32 = 5;
const ESPERA_ENTRE_LEITURAS: Duration = Duration::from_millis(150);

/// O que atravessa a rede (mensagem `clip`).
#[derive(Debug, Clone, PartialEq)]
pub enum Conteudo {
    Texto(String),
    /// PNG.
    Imagem(Vec<u8>),
    /// Caminhos locais (CF_HDROP). Nao viajam em `clip`: o conteudo vai em `arq`.
    Arquivos(Vec<String>),
}

impl Conteudo {
    pub fn de_msg(m: &Value) -> Option<Conteudo> {
        match m.get("fmt")?.as_str()? {
            "texto" => Some(Conteudo::Texto(m.get("dados")?.as_str()?.to_string())),
            "imagem" => B64.decode(m.get("dados")?.as_str()?).ok().map(Conteudo::Imagem),
            // `arquivos` nao chega em `clip` da rede: so' o `Recepcao` o produz, ao fim de um `arq`.
            _ => None,
        }
    }

    /// A mensagem `clip`; `None` para arquivos (que vao como uma serie de `arq`).
    pub fn para_msg(&self) -> Option<Value> {
        match self {
            Conteudo::Texto(t) => Some(json!({"t": "clip", "fmt": "texto", "dados": t})),
            Conteudo::Imagem(p) => Some(json!({"t": "clip", "fmt": "imagem", "dados": B64.encode(p)})),
            Conteudo::Arquivos(_) => None,
        }
    }

    pub fn rotulo(&self) -> &'static str {
        match self {
            Conteudo::Texto(_) => "texto",
            Conteudo::Imagem(_) => "imagem",
            Conteudo::Arquivos(_) => "arquivos",
        }
    }

    /// Hash do conteudo, para nao devolver ao outro PC o que veio dele.
    pub fn impressao(&self) -> String {
        let mut h = Sha256::new();
        h.update(self.rotulo().as_bytes());
        h.update([0]);
        match self {
            Conteudo::Texto(t) => h.update(t.as_bytes()),
            // Como no Python, o que entra no hash e' o base64 em texto.
            Conteudo::Imagem(p) => h.update(B64.encode(p).as_bytes()),
            // A impressao e' dos CAMINHOS, nao do conteudo: ler MB de arquivo a cada
            // 0,3 s so' para calcular hash seria absurdo.
            Conteudo::Arquivos(c) => h.update(c.join("\0").as_bytes()),
        }
        h.finalize().iter().map(|b| format!("{b:02x}")).collect()
    }
}

/// O clipboard de algum lugar.
pub trait Area: Send + Sync {
    /// Muda a cada alteracao do conteudo (inclusive as nossas).
    fn sequencia(&self) -> u32;
    /// `Ok(None)`: nada que saibamos levar. `Err`: nao deu para ler (tentar de novo).
    fn ler(&self) -> Result<Option<Conteudo>, String>;
    fn escrever(&self, c: &Conteudo) -> Result<(), String>;
}

// -- Windows -----------------------------------------------------------------

#[cfg(windows)]
pub use win::AreaWin32;

#[cfg(windows)]
mod win {
    use std::ffi::c_void;

    use windows_sys::Win32::System::DataExchange::{
        CloseClipboard, EmptyClipboard, GetClipboardData, GetClipboardSequenceNumber, IsClipboardFormatAvailable,
        OpenClipboard, SetClipboardData,
    };
    use windows_sys::Win32::Foundation::GlobalFree;
    use windows_sys::Win32::System::Memory::{GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalSize, GlobalUnlock};

    use super::*;

    const CF_DIB: u32 = 8;
    const CF_UNICODETEXT: u32 = 13;
    const CF_HDROP: u32 = 15;

    /// O clipboard aberto pertence ao *processo*, nao a' thread: duas threads
    /// abrindo ao mesmo tempo levam erro 1418. Um lock no processo inteiro resolve.
    static TRAVA: Mutex<()> = Mutex::new(());

    /// Abre o clipboard (outro app pode ter o lock) e fecha ao sair do escopo.
    struct Aberto<'a>(#[allow(dead_code)] std::sync::MutexGuard<'a, ()>);

    impl Aberto<'_> {
        fn abrir() -> Result<Aberto<'static>, String> {
            let trava = TRAVA.lock().unwrap_or_else(|e| e.into_inner());
            for _ in 0..10 {
                // SAFETY: sem janela dona (NULL) e' o que o Python faz.
                if unsafe { OpenClipboard(std::ptr::null_mut()) } != 0 {
                    return Ok(Aberto(trava));
                }
                thread::sleep(Duration::from_millis(50));
            }
            Err("nao foi possivel abrir a area de transferencia".into())
        }
    }

    impl Drop for Aberto<'_> {
        fn drop(&mut self) {
            // SAFETY: so' existe `Aberto` com o clipboard aberto por esta thread.
            unsafe { CloseClipboard() };
        }
    }

    pub struct AreaWin32;

    /// Copia os bytes de um HGLOBAL do clipboard (que continua sendo do Windows).
    ///
    /// SAFETY: o clipboard tem de estar aberto por esta thread e `h` vir de `GetClipboardData`.
    unsafe fn bytes_de(h: *mut c_void) -> Option<Vec<u8>> {
        // SAFETY: ver acima; o bloco so' e' lido entre Lock e Unlock.
        unsafe {
            let p = GlobalLock(h) as *const u8;
            if p.is_null() {
                return None;
            }
            let v = std::slice::from_raw_parts(p, GlobalSize(h)).to_vec();
            GlobalUnlock(h);
            Some(v)
        }
    }

    /// Plano B da leitura: pega o conteudo pelo IDataObject do OLE.
    ///
    /// Programa que publica com `OleSetClipboard` (o Explorer, ao copiar arquivo)
    /// pode deixar no clipboard CRU apenas o marcador "DataObject": as formas de
    /// verdade sao renderizadas sob demanda e nao aparecem para
    /// `EnumClipboardFormats` nem `IsClipboardFormatAvailable`. Devolve `None` em
    /// qualquer tropeco -- e' um plano B, nao pode virar mais uma fonte de falha.
    pub(super) fn ler_por_ole() -> Option<Conteudo> {
        use windows::Win32::System::Com::{DVASPECT_CONTENT, FORMATETC, IDataObject, TYMED_HGLOBAL};
        use windows::Win32::System::Com::DATADIR_GET;
        use windows::Win32::System::Ole::{OleGetClipboard, OleInitialize, ReleaseStgMedium};

        // SAFETY: chamadas COM numa thread propria; todo ponteiro vem do proprio COM.
        unsafe {
            // Barato e idempotente na mesma thread (S_FALSE se ja' iniciado).
            let _ = OleInitialize(None);
            let objeto: IDataObject = match OleGetClipboard() {
                Ok(o) => o,
                Err(e) => {
                    info!("prancheta", "o OLE nao entregou o IDataObject: {e}");
                    return None;
                }
            };
            let mut disponiveis: Vec<u16> = Vec::new();
            let enumerador = match objeto.EnumFormatEtc(DATADIR_GET.0 as u32) {
                Ok(e) => e,
                Err(e) => {
                    info!("prancheta", "nao consegui enumerar o IDataObject: {e}");
                    return None;
                }
            };
            loop {
                let mut f = [FORMATETC::default()];
                if enumerador.Next(&mut f, None) != windows::Win32::Foundation::S_OK {
                    break;
                }
                disponiveis.push(f[0].cfFormat);
            }
            let tem = |c: u32| disponiveis.contains(&(c as u16));
            if !(tem(CF_HDROP) || tem(CF_UNICODETEXT) || tem(CF_DIB)) {
                info!("prancheta", "o IDataObject respondeu, mas nao oferece nada que eu saiba levar");
                return None;
            }
            let pegar = |codigo: u32| -> Option<Vec<u8>> {
                let fmt = FORMATETC {
                    cfFormat: codigo as u16,
                    ptd: std::ptr::null_mut(),
                    dwAspect: DVASPECT_CONTENT.0,
                    lindex: -1,
                    tymed: TYMED_HGLOBAL.0 as u32,
                };
                let mut meio = match objeto.GetData(&fmt) {
                    Ok(m) => m,
                    Err(e) => {
                        info!("prancheta", "o IDataObject oferecia o formato {codigo} mas nao entregou: {e}");
                        return None;
                    }
                };
                let h = meio.u.hGlobal.0 as *mut c_void;
                let bytes = bytes_de(h);
                ReleaseStgMedium(&mut meio);
                bytes
            };
            // Mesma ordem do clipboard cru: arquivo antes de texto.
            if tem(CF_HDROP) {
                if let Some(b) = pegar(CF_HDROP) {
                    let caminhos = arquivos::ler_hdrop(&b);
                    if !caminhos.is_empty() {
                        info!("prancheta", "li {} arquivo(s) pela via OLE", caminhos.len());
                        return Some(Conteudo::Arquivos(caminhos));
                    }
                }
            }
            if tem(CF_UNICODETEXT) {
                if let Some(b) = pegar(CF_UNICODETEXT) {
                    let u16s: Vec<u16> = b.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
                    let fim = u16s.iter().position(|&c| c == 0).unwrap_or(u16s.len());
                    let texto = String::from_utf16_lossy(&u16s[..fim]);
                    if !texto.is_empty() {
                        info!("prancheta", "li texto pela via OLE");
                        return Some(Conteudo::Texto(texto));
                    }
                }
            }
            if tem(CF_DIB) {
                if let Some(dib) = pegar(CF_DIB) {
                    info!("prancheta", "li imagem pela via OLE");
                    return imagem_de_dib(&dib);
                }
            }
            None
        }
    }

    /// DIB cru -> imagem, ou `None` se nao der para levar (grande demais, ilegivel).
    fn imagem_de_dib(dib: &[u8]) -> Option<Conteudo> {
        match imagem::dib_para_png(dib) {
            Ok(png) if png.len() > imagem::TETO_IMAGEM => {
                info!("prancheta", "imagem de {:.1} MB ignorada (teto de 8 MB)", png.len() as f64 / 1e6);
                None
            }
            Ok(png) => Some(Conteudo::Imagem(png)),
            Err(e) => {
                aviso!("prancheta", "imagem no formato DIB nao pudemos converter: {e}");
                None
            }
        }
    }

    fn ler_uma_vez() -> Result<Option<Conteudo>, String> {
        let dib = {
            let _aberto = Aberto::abrir()?;
            // SAFETY: clipboard aberto por `_aberto`.
            unsafe {
                // CF_HDROP vem antes do texto: copiar arquivo no Explorer costuma
                // deixar tambem o caminho como texto, e mandar o caminho no lugar do
                // arquivo seria inutil do outro lado.
                if IsClipboardFormatAvailable(CF_HDROP) != 0 {
                    let h = GetClipboardData(CF_HDROP);
                    if !h.is_null() {
                        let caminhos = bytes_de(h).map(|b| arquivos::ler_hdrop(&b)).unwrap_or_default();
                        if !caminhos.is_empty() {
                            return Ok(Some(Conteudo::Arquivos(caminhos)));
                        }
                    }
                }
                if IsClipboardFormatAvailable(CF_UNICODETEXT) != 0 {
                    let h = GetClipboardData(CF_UNICODETEXT);
                    if !h.is_null() {
                        if let Some(b) = bytes_de(h) {
                            let u16s: Vec<u16> = b.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
                            let fim = u16s.iter().position(|&c| c == 0).unwrap_or(u16s.len());
                            let texto = String::from_utf16_lossy(&u16s[..fim]);
                            if !texto.is_empty() {
                                return Ok(Some(Conteudo::Texto(texto)));
                            }
                        }
                    }
                }
                if IsClipboardFormatAvailable(CF_DIB) != 0 {
                    let h = GetClipboardData(CF_DIB);
                    if h.is_null() { None } else { bytes_de(h) }
                } else {
                    None
                }
            }
        };
        // Nada que conheca no clipboard cru: ainda pode haver conteudo publicado
        // por OLE. Fora do clipboard aberto, porque o OLE abre o clipboard ele mesmo.
        // Converter fora do clipboard aberto tambem: imagem grande demora.
        match dib {
            None => Ok(ler_por_ole()),
            Some(dib) => Ok(imagem_de_dib(&dib)),
        }
    }

    /// Entrega `dados` ao clipboard ja' aberto e esvaziado. O Windows passa a ser
    /// dono do bloco se der certo; se nao der, liberamos.
    ///
    /// SAFETY: clipboard aberto por esta thread.
    unsafe fn publicar(formato: u32, dados: &[u8]) -> Result<(), String> {
        // SAFETY: bloco recem alocado, escrito dentro do tamanho pedido.
        unsafe {
            let h = GlobalAlloc(GMEM_MOVEABLE, dados.len());
            if h.is_null() {
                return Err("sem memoria para o clipboard".into());
            }
            let p = GlobalLock(h) as *mut u8;
            if p.is_null() {
                GlobalFree(h);
                return Err("GlobalLock falhou".into());
            }
            std::ptr::copy_nonoverlapping(dados.as_ptr(), p, dados.len());
            GlobalUnlock(h);
            if SetClipboardData(formato, h).is_null() {
                GlobalFree(h);
                return Err(format!("SetClipboardData falhou (erro {})", std::io::Error::last_os_error()));
            }
            Ok(())
        }
    }

    impl Area for AreaWin32 {
        fn sequencia(&self) -> u32 {
            // SAFETY: sem argumentos.
            unsafe { GetClipboardSequenceNumber() }
        }

        fn ler(&self) -> Result<Option<Conteudo>, String> {
            // Outro processo pode fechar o clipboard no meio da nossa leitura
            // (erro 1418): transitorio e normal, basta repetir.
            let mut ultimo = String::new();
            for n in 0..3 {
                match ler_uma_vez() {
                    Ok(c) => return Ok(c),
                    Err(e) => {
                        ultimo = e;
                        if n < 2 {
                            thread::sleep(Duration::from_millis(50));
                        }
                    }
                }
            }
            Err(ultimo)
        }

        fn escrever(&self, c: &Conteudo) -> Result<(), String> {
            let (formato, dados) = match c {
                Conteudo::Texto(t) => {
                    let mut b: Vec<u8> = t.encode_utf16().flat_map(u16::to_le_bytes).collect();
                    b.extend_from_slice(&[0, 0]);
                    (CF_UNICODETEXT, b)
                }
                Conteudo::Imagem(png) => (CF_DIB, imagem::png_para_dib(png)?),
                Conteudo::Arquivos(c) => (CF_HDROP, arquivos::montar_hdrop(c)),
            };
            let mut ultimo = String::new();
            for n in 0..3 {
                let r = (|| {
                    let _aberto = Aberto::abrir()?;
                    // SAFETY: clipboard aberto por `_aberto`.
                    unsafe {
                        if EmptyClipboard() == 0 {
                            return Err("EmptyClipboard falhou".to_string());
                        }
                        publicar(formato, &dados)
                    }
                })();
                match r {
                    Ok(()) => return Ok(()),
                    Err(e) => {
                        ultimo = e;
                        if n < 2 {
                            thread::sleep(Duration::from_millis(50));
                        }
                    }
                }
            }
            Err(ultimo)
        }
    }
}

// -- area de mentira (testes) -------------------------------------------------

/// Area em memoria, comandada por arquivos numa pasta -- para o teste de ponta a
/// ponta mexer na "copia local" sem tocar no clipboard do Windows:
///
/// * `copiar.json`: `{"fmt":"texto","dados":"..."}` ou `{"fmt":"imagem","arquivo":"x.dib"}`.
///   Cada vez que o ARQUIVO muda (nova gravacao), conta como uma copia local.
/// * Toda escrita que vem da rede e' registrada em `escritas.log`, uma linha por
///   escrita: `texto <bytes> <sha256>` ou `dib <bytes> <sha256>` (o hash e' do DIB
///   que iria para o Windows).
pub struct AreaSimulada {
    pasta: PathBuf,
    estado: Mutex<EstadoSimulado>,
}

#[derive(Default)]
struct EstadoSimulado {
    sequencia: u32,
    visto: Option<(std::time::SystemTime, u64)>,
    conteudo: Option<Conteudo>,
}

impl AreaSimulada {
    pub fn new(pasta: PathBuf) -> Self {
        AreaSimulada { pasta, estado: Mutex::new(EstadoSimulado::default()) }
    }

    fn acompanhar_arquivo(&self, e: &mut EstadoSimulado) {
        let caminho = self.pasta.join("copiar.json");
        let Ok(meta) = std::fs::metadata(&caminho) else { return };
        let marca = (meta.modified().unwrap_or(std::time::UNIX_EPOCH), meta.len());
        if e.visto == Some(marca) {
            return;
        }
        let Ok(texto) = std::fs::read_to_string(&caminho) else { return };
        let Ok(v) = serde_json::from_str::<Value>(texto.trim_start_matches('\u{feff}')) else { return };
        e.visto = Some(marca);
        e.conteudo = match v.get("fmt").and_then(Value::as_str) {
            Some("texto") => v.get("dados").and_then(Value::as_str).map(|t| Conteudo::Texto(t.into())),
            Some("imagem") => v
                .get("arquivo")
                .and_then(Value::as_str)
                .and_then(|a| std::fs::read(self.pasta.join(a)).ok())
                .and_then(|dib| imagem::dib_para_png(&dib).ok())
                .map(Conteudo::Imagem),
            Some("arquivos") => v.get("caminhos").and_then(Value::as_array).map(|a| {
                Conteudo::Arquivos(a.iter().filter_map(Value::as_str).map(|c| self.pasta.join(c).to_string_lossy().into_owned()).collect())
            }),
            _ => None,
        };
        e.sequencia += 1;
    }
}

impl Area for AreaSimulada {
    fn sequencia(&self) -> u32 {
        let mut e = self.estado.lock().unwrap_or_else(|x| x.into_inner());
        self.acompanhar_arquivo(&mut e);
        e.sequencia
    }

    fn ler(&self) -> Result<Option<Conteudo>, String> {
        Ok(self.estado.lock().unwrap_or_else(|x| x.into_inner()).conteudo.clone())
    }

    fn escrever(&self, c: &Conteudo) -> Result<(), String> {
        let linha = match c {
            Conteudo::Texto(t) => format!("texto {} {}", t.len(), hex(&Sha256::digest(t.as_bytes()))),
            Conteudo::Imagem(png) => {
                let dib = imagem::png_para_dib(png)?;
                format!("dib {} {}", dib.len(), hex(&Sha256::digest(&dib)))
            }
            // um item por arquivo: `nome:tamanho:sha256-do-conteudo`
            Conteudo::Arquivos(caminhos) => {
                let itens: Vec<String> = caminhos
                    .iter()
                    .map(|c| {
                        let b = std::fs::read(c).unwrap_or_default();
                        let nome = std::path::Path::new(c).file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
                        format!("{nome}:{}:{}", b.len(), hex(&Sha256::digest(&b)))
                    })
                    .collect();
                format!("arquivos {} {}", caminhos.len(), itens.join(" "))
            }
        };
        let mut f = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.pasta.join("escritas.log"))
            .map_err(|e| e.to_string())?;
        std::io::Write::write_all(&mut f, format!("{linha}\n").as_bytes()).map_err(|e| e.to_string())?;
        let mut e = self.estado.lock().unwrap_or_else(|x| x.into_inner());
        e.conteudo = Some(c.clone());
        e.sequencia += 1;
        Ok(())
    }
}

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

// -- sincronizador -----------------------------------------------------------

#[derive(Default)]
struct Estado {
    ultima: Option<String>,
    sequencia: u32,
}

type Enviar = Box<dyn Fn(&Value) -> Result<(), String> + Send + Sync>;

/// Observa a area local e publica as mudancas; aplica o que chega da rede.
/// `aplicar` memoriza a impressao do que gravou para o proximo ciclo nao reenviar
/// o mesmo conteudo de volta (eco infinito).
pub struct Sincronizador {
    area: Arc<dyn Area>,
    enviar: Enviar,
    estado: Mutex<Estado>,
    recepcao: Mutex<Recepcao>,
    /// Opcao "compartilhar area de transferencia". Desligada, nada sai deste PC e
    /// nada que chega e' gravado nele -- a thread segue de pe', para religar sem
    /// reconectar.
    pub compartilhar: AtomicBool,
    falhas: Mutex<u32>,
}

impl Sincronizador {
    pub fn new(area: Arc<dyn Area>, enviar: Enviar) -> Self {
        Sincronizador {
            area,
            enviar,
            estado: Mutex::new(Estado::default()),
            recepcao: Mutex::new(Recepcao::default()),
            compartilhar: AtomicBool::new(true),
            falhas: Mutex::new(0),
        }
    }

    fn estado(&self) -> std::sync::MutexGuard<'_, Estado> {
        self.estado.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Chamado pela thread de rede quando chega um `arq`. O clipboard so' e' tocado
    /// na ultima mensagem -- antes disso nao ha' arquivo inteiro para colar.
    pub fn aplicar_arquivo(&self, msg: &Value) {
        if !self.compartilhar.load(Ordering::SeqCst) {
            return;
        }
        let prontos = self.recepcao.lock().unwrap_or_else(|e| e.into_inner()).aplicar(msg);
        if let Some(caminhos) = prontos {
            self.aplicar(&Conteudo::Arquivos(caminhos.iter().map(|p| p.to_string_lossy().into_owned()).collect()));
        }
    }

    /// Chamado pela thread de rede quando chega um `clip`.
    pub fn aplicar(&self, c: &Conteudo) {
        if !self.compartilhar.load(Ordering::SeqCst) {
            return;
        }
        // O lock fica preso durante toda a escrita: se o poller rodasse no meio,
        // veria o conteudo novo e o devolveria ao outro PC (eco).
        let mut e = self.estado();
        e.ultima = Some(c.impressao());
        if let Err(erro) = self.area.escrever(c) {
            aviso!("prancheta", "falha ao gravar na area de transferencia: {erro}");
            return;
        }
        // A nossa propria escrita incrementa a sequencia; absorve-la aqui.
        e.sequencia = self.area.sequencia();
        if let Conteudo::Imagem(_) = c {
            // Reler: o PNG que sai do clipboard pode nao ser byte a byte o que
            // entrou, e a impressao precisa bater no proximo ciclo.
            if let Ok(Some(relido)) = self.area.ler() {
                e.ultima = Some(relido.impressao());
            }
        }
        drop(e);
        info!("prancheta", "area de transferencia recebida ({})", c.rotulo());
    }

    fn ler_com_paciencia(&self, parar: &AtomicBool) -> Result<Option<Conteudo>, String> {
        for n in 0..TENTATIVAS_DE_LEITURA {
            if let Some(c) = self.area.ler()? {
                if n > 0 {
                    depurar!("prancheta", "so' ficou legivel na {}a olhada", n + 1);
                }
                return Ok(Some(c));
            }
            if n < TENTATIVAS_DE_LEITURA - 1 && esperar(parar, ESPERA_ENTRE_LEITURAS) {
                break;
            }
        }
        Ok(None)
    }

    /// Manda a selecao em blocos. Nada e' enviado se `preparar` recusar (isso nao e'
    /// falha: o motivo vai para o log e a impressao fica, para nao insistir).
    fn enviar_arquivos(&self, caminhos: &[String], parar: &AtomicBool) -> Result<(), String> {
        let (lista, total) = match arquivos::preparar(caminhos, &arquivos::pasta_de_recebidos()) {
            Ok(r) => r,
            Err(motivo) => {
                if !motivo.is_empty() {
                    info!("arquivos", "nao vou mandar os arquivos: {motivo}");
                }
                return Ok(());
            }
        };
        // O identificador nomeia a pasta no outro lado; o relogio basta, porque ha'
        // uma transferencia por vez e ela e' curta.
        let ms = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0);
        info!("arquivos", "enviando {} arquivo(s), {:.1} MB", lista.len(), total as f64 / 1e6);
        arquivos::enviar_arquivos(&lista, total, &format!("{ms:x}"), &*self.enviar, parar)
    }

    /// Um ciclo do poller. Separado do laco para os testes poderem dirigi-lo.
    pub fn ciclo(&self, parar: &AtomicBool) -> Result<(), String> {
        let sequencia = self.area.sequencia();
        if !self.compartilhar.load(Ordering::SeqCst) {
            // So' acompanha: o que for copiado agora nao sai, e nao sai tambem
            // quando o compartilhamento voltar.
            self.estado().sequencia = sequencia;
            return Ok(());
        }
        if sequencia == self.estado().sequencia {
            return Ok(());
        }
        // A sequencia so' e' confirmada depois de uma leitura que deu certo --
        // senao uma falha transitoria perderia a mudanca.
        let lido = self.ler_com_paciencia(parar)?;
        let marca = lido.as_ref().map(Conteudo::impressao);
        let anterior;
        {
            let mut e = self.estado();
            e.sequencia = sequencia;
            if lido.is_none() {
                // Copiaram algo que nao sabemos levar. Fica no log: do outro lado
                // a queixa e' "copiei e nao colou".
                info!("prancheta", "copiaram um formato que nao sei mandar; nada foi enviado");
                return Ok(());
            }
            if marca == e.ultima {
                return Ok(());
            }
            anterior = e.ultima.clone();
            e.ultima = marca.clone();
        }
        let c = lido.expect("conferido acima");
        let enviado = match &c {
            Conteudo::Arquivos(caminhos) => self.enviar_arquivos(caminhos, parar),
            outro => (self.enviar)(&outro.para_msg().expect("texto e imagem tem mensagem")),
        };
        match enviado {
            Ok(()) => {
                info!("prancheta", "area de transferencia enviada ({})", c.rotulo());
                Ok(())
            }
            Err(e) => {
                // A impressao VOLTA a ser a de antes. Sem isto, um envio que falha
                // (a conexao caiu no exato momento) deixa gravada a impressao do que
                // nao foi -- e copiar A MESMA COISA de novo, que e' o que a pessoa faz
                // quando percebe que nao colou, bate com ela e e' ignorado.
                let mut est = self.estado();
                if est.ultima == marca {
                    est.ultima = anterior;
                }
                Err(e)
            }
        }
    }

    /// O laco do poller: roda ate' `parar`.
    pub fn laco(self: &Arc<Self>, parar: &AtomicBool) {
        self.estado().sequencia = self.area.sequencia();
        info!("prancheta", "sincronizador da area de transferencia no ar");
        while !esperar(parar, INTERVALO) {
            if let Err(e) = self.ciclo(parar) {
                // Em DEBUG isto seria invisivel, e invisivel e' o pior lugar para esta
                // falha. Ralear o log evita encher o arquivo quando a causa e' permanente.
                let mut f = self.falhas.lock().unwrap_or_else(|x| x.into_inner());
                *f += 1;
                if *f == 1 || *f % 20 == 0 {
                    aviso!("prancheta", "ciclo falhou ({}a vez); a copia nao atravessou: {e}", *f);
                }
            } else {
                *self.falhas.lock().unwrap_or_else(|x| x.into_inner()) = 0;
            }
        }
        info!("prancheta", "sincronizador da area de transferencia encerrado");
    }

    pub fn iniciar(self: &Arc<Self>, parar: Arc<AtomicBool>) -> JoinHandle<()> {
        let eu = self.clone();
        thread::Builder::new().name("prancheta".into()).spawn(move || eu.laco(&parar)).expect("thread da prancheta")
    }
}

/// Espera `d` acordando cedo se pedirem para parar. `true` = pediram.
fn esperar(parar: &AtomicBool, d: Duration) -> bool {
    let fim = Instant::now() + d;
    while Instant::now() < fim {
        if parar.load(Ordering::SeqCst) {
            return true;
        }
        thread::sleep(Duration::from_millis(25).min(fim.saturating_duration_since(Instant::now())));
    }
    parar.load(Ordering::SeqCst)
}

#[cfg(test)]
mod testes {
    use super::*;

    /// Area em memoria para dirigir o sincronizador sem arquivo nenhum.
    #[derive(Default)]
    struct Memoria {
        seq: Mutex<u32>,
        conteudo: Mutex<Option<Conteudo>>,
        escritas: Mutex<Vec<Conteudo>>,
        falhar_leitura: Mutex<u32>,
    }

    impl Memoria {
        fn copiar(&self, c: Conteudo) {
            *self.conteudo.lock().unwrap() = Some(c);
            *self.seq.lock().unwrap() += 1;
        }
    }

    impl Area for Memoria {
        fn sequencia(&self) -> u32 {
            *self.seq.lock().unwrap()
        }
        fn ler(&self) -> Result<Option<Conteudo>, String> {
            let mut f = self.falhar_leitura.lock().unwrap();
            if *f > 0 {
                *f -= 1;
                return Err("ocupado".into());
            }
            Ok(self.conteudo.lock().unwrap().clone())
        }
        fn escrever(&self, c: &Conteudo) -> Result<(), String> {
            self.escritas.lock().unwrap().push(c.clone());
            self.copiar(c.clone());
            Ok(())
        }
    }

    fn montar() -> (Arc<Memoria>, Arc<Sincronizador>, Arc<Mutex<Vec<Value>>>, Arc<AtomicBool>) {
        let area = Arc::new(Memoria::default());
        let enviados = Arc::new(Mutex::new(Vec::new()));
        let e2 = enviados.clone();
        let sinc = Arc::new(Sincronizador::new(
            area.clone(),
            Box::new(move |m| {
                e2.lock().unwrap().push(m.clone());
                Ok(())
            }),
        ));
        sinc.estado().sequencia = area.sequencia();
        (area, sinc, enviados, Arc::new(AtomicBool::new(false)))
    }

    #[test]
    fn copia_local_sai_uma_vez_so() {
        let (area, sinc, enviados, parar) = montar();
        area.copiar(Conteudo::Texto("oi".into()));
        sinc.ciclo(&parar).unwrap();
        sinc.ciclo(&parar).unwrap(); // mesma sequencia: nada
        let e = enviados.lock().unwrap();
        assert_eq!(e.len(), 1);
        assert_eq!(e[0], json!({"t": "clip", "fmt": "texto", "dados": "oi"}));
    }

    #[test]
    fn o_que_chega_da_rede_nao_volta_como_eco() {
        let (_area, sinc, enviados, parar) = montar();
        sinc.aplicar(&Conteudo::Texto("veio de la".into()));
        sinc.ciclo(&parar).unwrap();
        assert!(enviados.lock().unwrap().is_empty());
    }

    #[test]
    fn copiar_a_mesma_coisa_de_novo_depois_de_envio_falho_reenvia() {
        let area = Arc::new(Memoria::default());
        let falhar = Arc::new(AtomicBool::new(true));
        let f2 = falhar.clone();
        let enviados = Arc::new(Mutex::new(0u32));
        let e2 = enviados.clone();
        let sinc = Arc::new(Sincronizador::new(
            area.clone(),
            Box::new(move |_| {
                if f2.load(Ordering::SeqCst) {
                    Err("caiu".into())
                } else {
                    *e2.lock().unwrap() += 1;
                    Ok(())
                }
            }),
        ));
        let parar = AtomicBool::new(false);
        area.copiar(Conteudo::Texto("x".into()));
        assert!(sinc.ciclo(&parar).is_err());
        falhar.store(false, Ordering::SeqCst);
        area.copiar(Conteudo::Texto("x".into())); // a pessoa copia a mesma coisa de novo
        sinc.ciclo(&parar).unwrap();
        assert_eq!(*enviados.lock().unwrap(), 1);
    }

    #[test]
    fn compartilhar_desligado_nem_envia_nem_grava_nem_acumula() {
        let (area, sinc, enviados, parar) = montar();
        sinc.compartilhar.store(false, Ordering::SeqCst);
        area.copiar(Conteudo::Texto("segredo".into()));
        sinc.ciclo(&parar).unwrap();
        sinc.aplicar(&Conteudo::Texto("de fora".into()));
        assert!(area.escritas.lock().unwrap().is_empty());
        sinc.compartilhar.store(true, Ordering::SeqCst);
        sinc.ciclo(&parar).unwrap();
        assert!(enviados.lock().unwrap().is_empty(), "o que foi copiado desligado nao sai ao religar");
    }

    #[test]
    fn leitura_que_falha_nao_perde_a_copia() {
        let (area, sinc, enviados, parar) = montar();
        area.copiar(Conteudo::Texto("a".into()));
        *area.falhar_leitura.lock().unwrap() = 1;
        assert!(sinc.ciclo(&parar).is_err());
        sinc.ciclo(&parar).unwrap();
        assert_eq!(enviados.lock().unwrap().len(), 1);
    }

    #[test]
    fn formato_desconhecido_confirma_a_sequencia_e_nao_envia() {
        let (area, sinc, enviados, parar) = montar();
        *area.seq.lock().unwrap() += 1; // mudou, mas `ler` devolve None
        let t0 = Instant::now();
        sinc.ciclo(&parar).unwrap();
        assert!(t0.elapsed() >= Duration::from_millis(500), "deu varias olhadas antes de desistir");
        sinc.ciclo(&parar).unwrap(); // sequencia ja' confirmada: nao olha de novo
        assert!(enviados.lock().unwrap().is_empty());
    }

    #[test]
    fn mensagem_de_rede_vai_e_volta() {
        let t = Conteudo::Texto("ação 👍".into());
        assert_eq!(Conteudo::de_msg(&t.para_msg().unwrap()), Some(t));
        let i = Conteudo::Imagem(vec![1, 2, 3]);
        assert_eq!(Conteudo::de_msg(&i.para_msg().unwrap()), Some(i));
        assert_eq!(Conteudo::de_msg(&json!({"fmt": "arquivos"})), None);
    }
}

/// Teste que usa o clipboard REAL do Windows. Nao da' para isolar numa estacao de
/// janelas propria (`CreateWindowStationW` devolve "acesso negado" a um usuario
/// comum), entao ele SOBRESCREVE o clipboard de quem estiver na maquina: so' roda
/// com `KVM_TESTE_CLIPBOARD_REAL=1` e `--ignored`, guarda o texto/imagem que
/// estava la' e o devolve no fim (arquivos copiados no Explorer nao voltam).
#[cfg(all(test, windows))]
mod testes_reais {
    use super::*;

    #[test]
    #[ignore = "sobrescreve o clipboard real; precisa de KVM_TESTE_CLIPBOARD_REAL=1"]
    fn clipboard_real_texto_e_imagem() {
        if std::env::var("KVM_TESTE_CLIPBOARD_REAL").as_deref() != Ok("1") {
            panic!("defina KVM_TESTE_CLIPBOARD_REAL=1: este teste sobrescreve o clipboard");
        }
        let a = AreaWin32;
        let original = a.ler().expect("ler o clipboard original");
        let resultado = std::panic::catch_unwind(|| corpo());
        if let Some(o) = original {
            let _ = a.escrever(&o);
        }
        if let Err(e) = resultado {
            std::panic::resume_unwind(e);
        }
    }

    fn corpo() {
        let a = AreaWin32;
        let antes = a.sequencia();
        a.escrever(&Conteudo::Texto("olá, mundo — 👍".into())).expect("escrever texto");
        assert_ne!(a.sequencia(), antes, "a sequencia muda ao gravar");
        assert_eq!(a.ler().unwrap(), Some(Conteudo::Texto("olá, mundo — 👍".into())));

        // imagem: 2x2 vermelho/verde/azul/branco -> PNG -> DIB no clipboard -> PNG de volta
        let rgb = [255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255];
        let png = {
            let mut o = Vec::new();
            let mut e = png::Encoder::new(&mut o, 2, 2);
            e.set_color(png::ColorType::Rgb);
            e.set_depth(png::BitDepth::Eight);
            e.write_header().unwrap().write_image_data(&rgb).unwrap();
            o
        };
        a.escrever(&Conteudo::Imagem(png.clone())).expect("escrever imagem");
        let Some(Conteudo::Imagem(volta)) = a.ler().unwrap() else { panic!("sem imagem") };
        assert_eq!(imagem::png_para_dib(&volta).unwrap(), imagem::png_para_dib(&png).unwrap(), "mesmos pixels");

        // arquivos: CF_HDROP vai e volta
        let lista = vec!["C:\\Windows\\win.ini".to_string(), "C:\\Windows\\ação 👍.txt".to_string()];
        a.escrever(&Conteudo::Arquivos(lista.clone())).expect("escrever arquivos");
        assert_eq!(a.ler().unwrap(), Some(Conteudo::Arquivos(lista)));

        // OLE: o PowerShell publica uma lista de arquivos por OleSetClipboard (como o
        // Explorer); o plano B tem de le-la pelo IDataObject
        let alvo = std::env::temp_dir().join(format!("kvm-ole-{}.txt", std::process::id()));
        std::fs::write(&alvo, b"x").unwrap();
        let st = std::process::Command::new("powershell")
            .args(["-NoProfile", "-Command", &format!("Set-Clipboard -Path '{}'", alvo.display())])
            .status()
            .unwrap();
        assert!(st.success(), "Set-Clipboard");
        std::thread::sleep(Duration::from_millis(300));
        let por_ole = super::win::ler_por_ole();
        let _ = std::fs::remove_file(&alvo);
        match por_ole {
            Some(Conteudo::Arquivos(c)) => assert!(c[0].ends_with(alvo.file_name().unwrap().to_str().unwrap()), "{c:?}"),
            outro => panic!("a via OLE nao leu os arquivos: {outro:?}"),
        }

        // o Sincronizador fecha o circuito: uma copia "local" sai pela rede, o eco nao
        let enviados = Arc::new(Mutex::new(Vec::new()));
        let e2 = enviados.clone();
        let sinc = Arc::new(Sincronizador::new(
            Arc::new(AreaWin32),
            Box::new(move |m| {
                e2.lock().unwrap().push(m.clone());
                Ok(())
            }),
        ));
        let parar = AtomicBool::new(false);
        sinc.estado().sequencia = a.sequencia();
        sinc.aplicar(&Conteudo::Texto("da rede".into()));
        sinc.ciclo(&parar).unwrap();
        assert!(enviados.lock().unwrap().is_empty(), "nao ha eco do que veio da rede");
        a.escrever(&Conteudo::Texto("copiado aqui".into())).unwrap();
        sinc.ciclo(&parar).unwrap();
        assert_eq!(enviados.lock().unwrap().len(), 1);
    }
}
