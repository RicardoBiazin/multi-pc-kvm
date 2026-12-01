//! Registro (log) simples: arquivo + stderr, no formato do agente em Python
//! (`2026-12-01 14:03:22 INFO    cliente    mensagem`).

use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::Path;
use std::sync::{Mutex, OnceLock};

use windows_sys::Win32::Foundation::SYSTEMTIME;
use windows_sys::Win32::System::SystemInformation::GetLocalTime;

static ARQUIVO: OnceLock<Mutex<File>> = OnceLock::new();
static VERBOSO: OnceLock<bool> = OnceLock::new();

pub fn iniciar(caminho: Option<&Path>, verboso: bool) {
    let _ = VERBOSO.set(verboso);
    if let Some(c) = caminho {
        match OpenOptions::new().create(true).append(true).open(c) {
            Ok(f) => {
                let _ = ARQUIVO.set(Mutex::new(f));
            }
            Err(e) => eprintln!("nao consegui abrir o log {}: {e}", c.display()),
        }
    }
}

fn agora() -> String {
    let mut t = SYSTEMTIME { wYear: 0, wMonth: 0, wDayOfWeek: 0, wDay: 0, wHour: 0, wMinute: 0, wSecond: 0, wMilliseconds: 0 };
    // SAFETY: `t` e' uma SYSTEMTIME valida e viva durante a chamada.
    unsafe { GetLocalTime(&mut t) };
    format!("{:04}-{:02}-{:02} {:02}:{:02}:{:02}", t.wYear, t.wMonth, t.wDay, t.wHour, t.wMinute, t.wSecond)
}

pub fn escrever(nivel: &str, modulo: &str, texto: &str) {
    if nivel == "DEBUG" && !VERBOSO.get().copied().unwrap_or(false) {
        return;
    }
    let linha = format!("{} {:<7} {:<10} {}\n", agora(), nivel, modulo, texto);
    eprint!("{linha}");
    if let Some(f) = ARQUIVO.get() {
        if let Ok(mut f) = f.lock() {
            let _ = f.write_all(linha.as_bytes());
        }
    }
}

#[macro_export]
macro_rules! info {
    ($m:expr, $($a:tt)*) => { $crate::registro::escrever("INFO", $m, &format!($($a)*)) };
}
#[macro_export]
macro_rules! aviso {
    ($m:expr, $($a:tt)*) => { $crate::registro::escrever("WARNING", $m, &format!($($a)*)) };
}
#[macro_export]
macro_rules! erro {
    ($m:expr, $($a:tt)*) => { $crate::registro::escrever("ERROR", $m, &format!($($a)*)) };
}
#[macro_export]
macro_rules! depurar {
    ($m:expr, $($a:tt)*) => { $crate::registro::escrever("DEBUG", $m, &format!($($a)*)) };
}
