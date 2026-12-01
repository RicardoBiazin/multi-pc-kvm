//! Reproduz eventos recebidos da rede como se fossem input local. Porta de
//! `entrada_win.Injetor`, com as mesmas decisoes (todas medidas, ver os
//! comentarios do original): Shift direito sem prefixo estendido, numpad por
//! virtual-key, marca no `dwExtraInfo`, recusa diagnosticada sem encher o log.

use windows_sys::Win32::Foundation::GetLastError;
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT, MOUSEINPUT,
};

use crate::geometria::Monitor;
use crate::tela;

/// `dwExtraInfo` dos nossos eventos, para nao recapturar. Mesmo valor do Python.
const MARCA: usize = 0x3232_314B;

const MOUSEEVENTF_MOVE: u32 = 0x0001;
const MOUSEEVENTF_ABSOLUTE: u32 = 0x8000;
const MOUSEEVENTF_VIRTUALDESK: u32 = 0x4000;
const MOUSEEVENTF_WHEEL: u32 = 0x0800;
const MOUSEEVENTF_HWHEEL: u32 = 0x1000;
const KEYEVENTF_EXTENDEDKEY: u32 = 0x0001;
const KEYEVENTF_KEYUP: u32 = 0x0002;
const KEYEVENTF_SCANCODE: u32 = 0x0008;

/// O Shift DIREITO e' a excecao a regra "repasse o flag de estendida": o hook
/// entrega `E0 36`, que nao e' tecla nenhuma (e' o "fake shift" do numpad), e o
/// Windows descarta o evento em silencio. O Shift direito de verdade e' 0x36
/// SEM prefixo.
const SCAN_SHIFT_DIREITO: u32 = 0x36;

/// Algarismos e virgula do numpad vao por VIRTUAL-KEY: o scancode deles e' o
/// mesmo das setas/Home/End, e quem decide qual sai e' o Num Lock do PC que
/// RECEBE (quase sempre desligado). Por VK, sai o algarismo.
fn vk_do_numpad(vk: u32) -> bool {
    (0x60..0x6A).contains(&vk) || vk == 0x6E
}

/// Modificadores a soltar ao trocar de maquina: (vk, scancode, estendida). VKs
/// laterais porque VK_SHIFT generico nao distingue esquerda de direita.
const MODIFICADORES: [(u32, u32, bool); 8] = [
    (0xA0, 0x2A, false),
    (0xA1, 0x36, false),
    (0xA2, 0x1D, false),
    (0xA3, 0x1D, true),
    (0xA4, 0x38, false),
    (0xA5, 0x38, true),
    (0x5B, 0x5B, true),
    (0x5C, 0x5C, true),
];

/// Botao -> (flag de pressionar, flag de soltar, mouseData)
fn botao_do_mouse(nome: &str) -> Option<(u32, u32, u32)> {
    Some(match nome {
        "esq" => (0x0002, 0x0004, 0),
        "dir" => (0x0008, 0x0010, 0),
        "meio" => (0x0020, 0x0040, 0),
        "x1" => (0x0080, 0x0100, 1),
        "x2" => (0x0080, 0x0100, 2),
        _ => return None,
    })
}

/// Round-half-even, como o `round` do Python.
fn arredondar(v: f64) -> i32 {
    v.round_ties_even() as i32
}

pub trait Injetor: Send {
    /// Move para coordenada absoluta do desktop virtual.
    fn mover_para(&mut self, x: f64, y: f64);
    fn botao(&mut self, nome: &str, pressionar: bool);
    fn roda(&mut self, delta: i32, horizontal: bool);
    fn tecla(&mut self, vk: u32, scan: u32, estendida: bool, pressionar: bool);
    /// Evita Ctrl/Alt/Shift/Win presos depois de uma troca de maquina.
    fn soltar_modificadores(&mut self);
}

// -- SendInput de verdade ---------------------------------------------------

pub struct InjetorWin32 {
    x0: i32,
    y0: i32,
    largura: i32,
    altura: i32,
    recusas: u64,
}

impl InjetorWin32 {
    pub fn new() -> Self {
        let (x0, y0, largura, altura) = tela::geometria_virtual();
        InjetorWin32 { x0, y0, largura, altura, recusas: 0 }
    }

    fn mouse(flags: u32, dx: i32, dy: i32, dados: u32) -> INPUT {
        INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT { dx, dy, mouseData: dados, dwFlags: flags, time: 0, dwExtraInfo: MARCA },
            },
        }
    }

    fn enviar(&mut self, entradas: &[INPUT]) {
        // SAFETY: `entradas` e' um slice valido de INPUT e o tamanho e' o da struct.
        let enviados = unsafe {
            SendInput(entradas.len() as u32, entradas.as_ptr(), std::mem::size_of::<INPUT>() as i32)
        };
        if enviados as usize != entradas.len() {
            let erro = unsafe { GetLastError() };
            self.recusar(erro);
        }
    }

    /// Diz POR QUE o SendInput foi recusado, sem encher o log: uma travessia
    /// recusada vira dezenas de eventos.
    fn recusar(&mut self, erro: u32) {
        self.recusas += 1;
        if self.recusas != 1 && self.recusas % 200 != 0 {
            return;
        }
        if erro == 5 {
            crate::aviso!(
                "entrada",
                "o teclado e o mouse nao passam (acesso negado): provavelmente a tela em foco e' o \
                 desktop seguro do Windows (caixa de senha da tela de bloqueio ou prompt de UAC). \
                 So' o inicio automatico, como SYSTEM, alcanca ali. ({}a recusa)",
                self.recusas
            );
        } else {
            crate::aviso!("entrada", "SendInput recusou o evento (erro {erro}; {}a recusa)", self.recusas);
        }
    }
}

impl Injetor for InjetorWin32 {
    fn mover_para(&mut self, x: f64, y: f64) {
        let nx = arredondar((x - f64::from(self.x0)) * 65535.0 / f64::from((self.largura - 1).max(1)));
        let ny = arredondar((y - f64::from(self.y0)) * 65535.0 / f64::from((self.altura - 1).max(1)));
        let flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK;
        self.enviar(&[Self::mouse(flags, nx, ny, 0)]);
    }

    fn botao(&mut self, nome: &str, pressionar: bool) {
        let Some((baixo, alto, dados)) = botao_do_mouse(nome) else { return };
        self.enviar(&[Self::mouse(if pressionar { baixo } else { alto }, 0, 0, dados)]);
    }

    fn roda(&mut self, delta: i32, horizontal: bool) {
        let flags = if horizontal { MOUSEEVENTF_HWHEEL } else { MOUSEEVENTF_WHEEL };
        self.enviar(&[Self::mouse(flags, 0, 0, delta as u32)]);
    }

    fn tecla(&mut self, vk: u32, scan: u32, estendida: bool, pressionar: bool) {
        let (flags_base, usa_vk) = flags_da_tecla(vk, scan, estendida);
        let flags = if pressionar { flags_base } else { flags_base | KEYEVENTF_KEYUP };
        let entrada = INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: if usa_vk { vk as u16 } else { 0 },
                    wScan: scan as u16,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: MARCA,
                },
            },
        };
        self.enviar(&[entrada]);
    }

    fn soltar_modificadores(&mut self) {
        for (vk, scan, estendida) in MODIFICADORES {
            if tela::modificador_pressionado(vk as i32) {
                self.tecla(vk, scan, estendida, false);
            }
        }
    }
}

/// `(flags sem o KEYUP, usa_vk)` da tecla: separado do `SendInput` para ser
/// testavel sem mexer no teclado de verdade.
fn flags_da_tecla(vk: u32, scan: u32, estendida: bool) -> (u32, bool) {
    let por_vk = vk_do_numpad(vk);
    let mut flags = 0;
    if scan != 0 && !por_vk {
        flags = KEYEVENTF_SCANCODE;
        if estendida && scan != SCAN_SHIFT_DIREITO {
            flags |= KEYEVENTF_EXTENDEDKEY;
        }
    }
    (flags, por_vk || scan == 0)
}

// -- injetor de mentira (testes e --simular) --------------------------------

/// Nao toca o Windows: so' registra o que injetaria. E' como a bateria de testes
/// confere o agente sem mover o mouse do usuario.
pub struct InjetorSimulado {
    x0: i32,
    y0: i32,
    largura: i32,
    altura: i32,
}

impl InjetorSimulado {
    pub fn new(geometria: (i32, i32, i32, i32), _monitores: &[Monitor]) -> Self {
        InjetorSimulado { x0: geometria.0, y0: geometria.1, largura: geometria.2, altura: geometria.3 }
    }
}

impl Injetor for InjetorSimulado {
    fn mover_para(&mut self, x: f64, y: f64) {
        let nx = arredondar((x - f64::from(self.x0)) * 65535.0 / f64::from((self.largura - 1).max(1)));
        let ny = arredondar((y - f64::from(self.y0)) * 65535.0 / f64::from((self.altura - 1).max(1)));
        crate::info!("simulado", "mover {} {} abs {nx} {ny}", x.round_ties_even(), y.round_ties_even());
    }
    fn botao(&mut self, nome: &str, pressionar: bool) {
        if botao_do_mouse(nome).is_some() {
            crate::info!("simulado", "botao {nome} {}", if pressionar { "baixo" } else { "alto" });
        }
    }
    fn roda(&mut self, delta: i32, horizontal: bool) {
        crate::info!("simulado", "roda {delta} {}", if horizontal { "h" } else { "v" });
    }
    fn tecla(&mut self, vk: u32, scan: u32, estendida: bool, pressionar: bool) {
        let (flags, usa_vk) = flags_da_tecla(vk, scan, estendida);
        crate::info!(
            "simulado",
            "tecla vk={vk} sc={scan} flags={flags:#x} usa_vk={} {}",
            usa_vk,
            if pressionar { "baixo" } else { "alto" }
        );
    }
    fn soltar_modificadores(&mut self) {
        crate::info!("simulado", "soltar_modificadores");
    }
}

#[cfg(test)]
mod testes {
    use super::*;

    #[test]
    fn shift_direito_perde_o_prefixo_estendido() {
        // scancode 0x36 chega "estendido" do hook: o flag nao pode ir.
        let (flags, _) = flags_da_tecla(0xA1, 0x36, true);
        assert_eq!(flags, KEYEVENTF_SCANCODE);
        // Ctrl direito (E0 1D) mantem o prefixo.
        let (flags, _) = flags_da_tecla(0xA3, 0x1D, true);
        assert_eq!(flags, KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY);
    }

    #[test]
    fn numpad_vai_por_virtual_key() {
        let (flags, usa_vk) = flags_da_tecla(0x61, 0x4F, false);
        assert_eq!((flags, usa_vk), (0, true));
        let (flags, usa_vk) = flags_da_tecla(0x6E, 0x53, false);
        assert_eq!((flags, usa_vk), (0, true));
    }

    #[test]
    fn sem_scancode_cai_para_virtual_key() {
        let (flags, usa_vk) = flags_da_tecla(0x41, 0, false);
        assert_eq!((flags, usa_vk), (0, true));
        let (flags, usa_vk) = flags_da_tecla(0x41, 0x1E, false);
        assert_eq!((flags, usa_vk), (KEYEVENTF_SCANCODE, false));
    }

    #[test]
    fn arredonda_como_o_python() {
        assert_eq!(arredondar(0.5), 0);
        assert_eq!(arredondar(1.5), 2);
        assert_eq!(arredondar(2.5), 2);
        assert_eq!(arredondar(-0.5), 0);
    }

    #[test]
    fn botoes_conhecidos() {
        assert_eq!(botao_do_mouse("esq"), Some((0x0002, 0x0004, 0)));
        assert_eq!(botao_do_mouse("x2"), Some((0x0080, 0x0100, 2)));
        assert_eq!(botao_do_mouse("nada"), None);
    }
}

#[cfg(test)]
mod testes_reais {
    use super::*;
    use windows_sys::Win32::Foundation::POINT;
    use windows_sys::Win32::UI::WindowsAndMessaging::GetCursorPos;

    fn cursor() -> (i32, i32) {
        let mut p = POINT { x: 0, y: 0 };
        // SAFETY: `p` e' um POINT valido.
        unsafe { GetCursorPos(&mut p) };
        (p.x, p.y)
    }

    /// Mexe no cursor de VERDADE (e o devolve ao lugar): por isso `ignore`.
    /// Rode com `cargo test -- --ignored` numa sessao interativa. Se alguem
    /// estiver mexendo no mouse na hora a leitura sai deslocada: tenta ate' 5 vezes.
    #[test]
    #[ignore = "move o cursor real por alguns ms"]
    fn injecao_real_leva_o_cursor_ao_ponto_pedido() {
        tela::ativar_dpi();
        let original = cursor();
        let (x0, y0, l, a) = tela::geometria_virtual();
        let mut inj = InjetorWin32::new();
        let alvo = (x0 + l / 3, y0 + a / 3);
        let mut obtido = (0, 0);
        for _ in 0..5 {
            inj.mover_para(f64::from(alvo.0), f64::from(alvo.1));
            std::thread::sleep(std::time::Duration::from_millis(100));
            obtido = cursor();
            if (obtido.0 - alvo.0).abs() <= 1 && (obtido.1 - alvo.1).abs() <= 1 {
                break;
            }
        }
        inj.mover_para(f64::from(original.0), f64::from(original.1));
        assert_eq!(inj.recusas, 0, "o Windows recusou a injecao");
        assert!(
            (obtido.0 - alvo.0).abs() <= 1 && (obtido.1 - alvo.1).abs() <= 1,
            "pedi {alvo:?}, o cursor ficou em {obtido:?}"
        );
    }
}
