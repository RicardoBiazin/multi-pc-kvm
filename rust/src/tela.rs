//! O que o agente precisa saber (e pedir) do Windows fora da injecao de input:
//! geometria dos monitores, DPI, janela em tela cheia, bloqueio da sessao e o
//! "manter acordado". Porta de partes de `entrada_win.py`.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::Duration;

use windows_sys::Win32::Foundation::{CloseHandle, LPARAM, RECT};
use windows_sys::Win32::Graphics::Gdi::{
    EnumDisplayMonitors, GetMonitorInfoW, MonitorFromWindow, HDC, HMONITOR, MONITORINFO,
    MONITOR_DEFAULTTONEAREST,
};
use windows_sys::Win32::System::Power::{
    SetThreadExecutionState, ES_CONTINUOUS, ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED,
};
use windows_sys::Win32::System::Shutdown::LockWorkStation;
use windows_sys::Win32::System::Threading::{
    OpenProcess, QueryFullProcessImageNameW, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows_sys::Win32::UI::HiDpi::{
    SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    GetClassNameW, GetForegroundWindow, GetSystemMetrics, GetWindowRect, GetWindowThreadProcessId,
    SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
};

use crate::geometria::Monitor;

const MONITORINFOF_PRIMARY: u32 = 1;
const CLASSES_DA_SHELL: [&str; 4] = ["Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"];

/// PER_MONITOR_AWARE_V2. Sem isto as coordenadas vem escaladas e a borda nunca
/// casa entre monitores com escalas diferentes. Chamar antes de ler coordenada.
pub fn ativar_dpi() {
    // SAFETY: chamada simples, sem ponteiros do chamador.
    unsafe {
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}

/// `(x, y, largura, altura)` do desktop virtual, somando todos os monitores.
pub fn geometria_virtual() -> (i32, i32, i32, i32) {
    // SAFETY: GetSystemMetrics nao toca memoria do chamador.
    unsafe {
        (
            GetSystemMetrics(SM_XVIRTUALSCREEN),
            GetSystemMetrics(SM_YVIRTUALSCREEN),
            GetSystemMetrics(SM_CXVIRTUALSCREEN),
            GetSystemMetrics(SM_CYVIRTUALSCREEN),
        )
    }
}

unsafe extern "system" fn visitar(monitor: HMONITOR, _hdc: HDC, _r: *mut RECT, dados: LPARAM) -> i32 {
    // SAFETY: `dados` e' o `*mut Vec` que `monitores()` passou e que vive
    // durante toda a enumeracao.
    let achados = unsafe { &mut *(dados as *mut Vec<(i32, i32, i32, i32, bool)>) };
    let mut info: MONITORINFO = unsafe { std::mem::zeroed() };
    info.cbSize = std::mem::size_of::<MONITORINFO>() as u32;
    if unsafe { GetMonitorInfoW(monitor, &mut info) } != 0 {
        let r = info.rcMonitor;
        achados.push((r.left, r.top, r.right - r.left, r.bottom - r.top, info.dwFlags & MONITORINFOF_PRIMARY != 0));
    }
    1
}

/// `[(x, y, largura, altura, e_o_principal)]`, principal primeiro e depois da
/// esquerda para a direita. O retangulo do desktop virtual nao basta com mais
/// de um monitor: partes dele nao existem em tela nenhuma.
pub fn monitores() -> Vec<(i32, i32, i32, i32, bool)> {
    let mut achados: Vec<(i32, i32, i32, i32, bool)> = Vec::new();
    // SAFETY: o ponteiro para `achados` so' e' usado dentro da chamada.
    let ok = unsafe {
        EnumDisplayMonitors(std::ptr::null_mut(), std::ptr::null(), Some(visitar), &mut achados as *mut _ as LPARAM)
    };
    if ok == 0 {
        crate::aviso!("tela", "EnumDisplayMonitors falhou; usando o desktop virtual inteiro");
    }
    if achados.is_empty() {
        let (x0, y0, l, a) = geometria_virtual();
        achados.push((x0, y0, l, a, true));
    }
    achados.sort_by_key(|m| (!m.4, m.0, m.1));
    achados
}

pub fn so_retangulos(m: &[(i32, i32, i32, i32, bool)]) -> Vec<Monitor> {
    m.iter().map(|&(x, y, w, h, _)| (x, y, w, h)).collect()
}

pub fn modificador_pressionado(vk: i32) -> bool {
    // SAFETY: sem ponteiros.
    unsafe { GetAsyncKeyState(vk) as u16 & 0x8000 != 0 }
}

fn exe_do_processo(pid: u32) -> String {
    // SAFETY: handle fechado antes de sair; buffer com o tamanho informado.
    unsafe {
        let h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if h.is_null() {
            return String::new();
        }
        let mut buf = [0u16; 1024];
        let mut tam = buf.len() as u32;
        let ok = QueryFullProcessImageNameW(h, 0, buf.as_mut_ptr(), &mut tam);
        CloseHandle(h);
        if ok == 0 {
            return String::new();
        }
        let caminho = String::from_utf16_lossy(&buf[..tam as usize]).replace('\\', "/");
        caminho.rsplit('/').next().unwrap_or("").to_lowercase()
    }
}

/// `(esta' em tela cheia, nome do .exe em minusculas)` da janela em foco. "Tela
/// cheia" e' cobrir o monitor INTEIRO, barra de tarefas incluida.
pub fn app_em_tela_cheia() -> (bool, String) {
    // SAFETY: todas as estruturas sao locais e inicializadas; handles sao do Windows.
    unsafe {
        let hwnd = GetForegroundWindow();
        if hwnd.is_null() {
            return (false, String::new());
        }
        let mut classe = [0u16; 256];
        let n = GetClassNameW(hwnd, classe.as_mut_ptr(), 256);
        let classe = String::from_utf16_lossy(&classe[..n.max(0) as usize]);
        if CLASSES_DA_SHELL.contains(&classe.as_str()) {
            return (false, String::new());
        }
        let mut rect: RECT = std::mem::zeroed();
        if GetWindowRect(hwnd, &mut rect) == 0 {
            return (false, String::new());
        }
        let mut info: MONITORINFO = std::mem::zeroed();
        info.cbSize = std::mem::size_of::<MONITORINFO>() as u32;
        let monitor = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST);
        if monitor.is_null() || GetMonitorInfoW(monitor, &mut info) == 0 {
            return (false, String::new());
        }
        let m = info.rcMonitor;
        let cheia = rect.left <= m.left && rect.top <= m.top && rect.right >= m.right && rect.bottom >= m.bottom;
        if !cheia {
            return (false, String::new());
        }
        let mut pid = 0u32;
        GetWindowThreadProcessId(hwnd, &mut pid);
        (true, exe_do_processo(pid))
    }
}

/// Bloqueia a sessao (como Win+L). `true` se o Windows aceitou o pedido.
pub fn bloquear_estacao() -> bool {
    // SAFETY: sem ponteiros.
    unsafe { LockWorkStation() != 0 }
}

/// Impede o protetor de tela e o desligamento do monitor enquanto estiver no ar.
///
/// O estado de energia pedido por `SetThreadExecutionState` vale para a THREAD
/// que o pediu e some quando ela termina; por isso existe uma thread propria.
#[derive(Default)]
pub struct ManterAcordado {
    parar: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl ManterAcordado {
    pub fn ligado(&self) -> bool {
        self.thread.as_ref().is_some_and(|t| !t.is_finished())
    }

    pub fn ligar(&mut self) {
        if self.ligado() {
            return;
        }
        let parar = Arc::new(AtomicBool::new(false));
        self.parar = parar.clone();
        self.thread = Some(thread::spawn(move || {
            let pedido = ES_CONTINUOUS | ES_DISPLAY_REQUIRED | ES_SYSTEM_REQUIRED;
            // SAFETY: sem ponteiros.
            unsafe { SetThreadExecutionState(pedido) };
            let mut esperado = 0u32;
            while !parar.load(Ordering::SeqCst) {
                thread::sleep(Duration::from_millis(250));
                esperado += 250;
                if esperado >= 30_000 {
                    // Renovado de tempos em tempos: cobre algo ter zerado o estado.
                    unsafe { SetThreadExecutionState(pedido) };
                    esperado = 0;
                }
            }
            unsafe { SetThreadExecutionState(ES_CONTINUOUS) };
        }));
    }

    pub fn desligar(&mut self) {
        self.parar.store(true, Ordering::SeqCst);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}
