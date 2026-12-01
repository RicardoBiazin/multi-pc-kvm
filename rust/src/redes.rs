//! Placas de rede desta maquina, via GetAdaptersAddresses. Porta de `redes.py`
//! (so' o que o agente usa: MACs das placas reais para o Wake-on-LAN do servidor).
//!
//! Placas virtuais (VPN, loopback, Hyper-V) e enderecos 169.254.x.x ficam de
//! fora, exceto o switch EXTERNO do Hyper-V quando e' a saida padrao: nele mora
//! o IP do PC (ver `so_as_reais`).

use std::net::Ipv4Addr;

use windows_sys::Win32::Foundation::ERROR_BUFFER_OVERFLOW;
use windows_sys::Win32::NetworkManagement::IpHelper::{
    GAA_FLAG_SKIP_ANYCAST, GAA_FLAG_SKIP_DNS_SERVER, GAA_FLAG_SKIP_MULTICAST, GetAdaptersAddresses, GetBestInterface,
    IP_ADAPTER_ADDRESSES_LH,
};
use windows_sys::Win32::Networking::WinSock::{AF_INET, SOCKADDR_IN};

const IF_ETHERNET: u32 = 6;
const IF_WIFI: u32 = 71;
const IF_LOOPBACK: u32 = 24;
const OPER_UP: i32 = 1;

/// Descricoes que denunciam placa virtual -- nenhuma delas leva ao outro PC.
const VIRTUAIS: [&str; 10] = [
    "loopback",
    "virtual",
    "vpn",
    "tap-windows",
    "wintun",
    "hyper-v",
    "vmware",
    "virtualbox",
    "npcap",
    "pseudo",
];
/// Switches INTERNOS do Hyper-V/WSL: NAT para as VMs, nao levam a outro PC.
const INTERNAS_DO_HYPERV: [&str; 3] = ["default switch", "wsl", "nat"];

#[derive(Debug, Clone, PartialEq)]
pub struct Placa {
    pub ip: Ipv4Addr,
    pub tipo: u32,
    pub virtual_: bool,
    pub indice: u32,
    pub hyperv_externa: bool,
    /// "AA-BB-CC-DD-EE-FF"; vazio se o Windows nao informar.
    pub mac: String,
}

fn hyperv_externo(descricao: &str, nome: &str) -> bool {
    let texto = format!("{descricao} {nome}").to_lowercase();
    texto.contains("hyper-v") && !INTERNAS_DO_HYPERV.iter().any(|i| texto.contains(i))
}

fn virtual_(tipo: u32, descricao: &str, nome: &str) -> bool {
    let texto = format!("{descricao} {nome}").to_lowercase();
    tipo == IF_LOOPBACK || VIRTUAIS.iter().any(|m| texto.contains(m))
}

/// Descarta virtuais, loopback e APIPA -- menos o switch externo do Hyper-V,
/// que entra quando e' a saida padrao do Windows ou quando nao ha' nenhuma
/// outra placa real (ele e' a unica rede do PC).
pub fn so_as_reais(placas: Vec<Placa>, saida: u32) -> Vec<Placa> {
    let apipa = |p: &Placa| p.ip.octets()[..2] == [169, 254];
    let reais: Vec<Placa> = placas.iter().filter(|p| !p.virtual_ && !apipa(p)).cloned().collect();
    let sem_reais = reais.is_empty();
    let externas: Vec<Placa> = placas
        .iter()
        .filter(|p| p.virtual_ && p.hyperv_externa && !apipa(p) && (p.indice == saida || sem_reais))
        .cloned()
        .collect();
    let mut todas = reais;
    for e in externas {
        if !todas.contains(&e) {
            todas.push(e);
        }
    }
    todas
}

/// IfIndex da placa que o Windows usa para sair para a internet (0 = nenhum).
fn indice_da_saida() -> u32 {
    let mut indice = 0u32;
    // 8.8.8.8 em ordem de rede, como o Python (`inet_aton` + "<I").
    let destino = u32::from_le_bytes([8, 8, 8, 8]);
    // SAFETY: `indice` e' um u32 valido para o Windows escrever.
    if unsafe { GetBestInterface(destino, &mut indice) } == 0 { indice } else { 0 }
}

fn mac_de(a: &IP_ADAPTER_ADDRESSES_LH) -> String {
    if a.PhysicalAddressLength != 6 {
        return String::new(); // loopback, tuneis: nao tem MAC de 6 bytes
    }
    a.PhysicalAddress[..6].iter().map(|b| format!("{b:02X}")).collect::<Vec<_>>().join("-")
}

/// Le `PWSTR` terminado em zero (pode ser nulo).
///
/// SAFETY: `p` e' nulo ou aponta para texto UTF-16 terminado em zero, dentro do
/// buffer que o `GetAdaptersAddresses` preencheu e que ainda esta' vivo.
unsafe fn texto(p: *const u16) -> String {
    if p.is_null() {
        return String::new();
    }
    let mut n = 0;
    // SAFETY: ver acima; paramos no terminador.
    unsafe {
        while *p.add(n) != 0 {
            n += 1;
        }
        String::from_utf16_lossy(std::slice::from_raw_parts(p, n))
    }
}

/// Placas IPv4 ativas. Com `so_reais`, descarta virtuais, loopback e APIPA.
pub fn listar(so_reais: bool) -> Vec<Placa> {
    let flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER;
    let mut tamanho = 15000u32;
    // u64 para o buffer ter alinhamento de 8, como a estrutura pede.
    let mut buffer: Vec<u64> = Vec::new();
    let mut ok = false;
    for _ in 0..3 {
        buffer = vec![0u64; (tamanho as usize).div_ceil(8)];
        // SAFETY: o buffer tem `tamanho` bytes e vive ate' o fim da funcao.
        let erro = unsafe {
            GetAdaptersAddresses(
                AF_INET as u32,
                flags,
                std::ptr::null(),
                buffer.as_mut_ptr() as *mut IP_ADAPTER_ADDRESSES_LH,
                &mut tamanho,
            )
        };
        if erro == 0 {
            ok = true;
            break;
        }
        if erro != ERROR_BUFFER_OVERFLOW {
            return Vec::new();
        }
    }
    if !ok {
        return Vec::new();
    }

    let mut placas = Vec::new();
    let mut atual = buffer.as_ptr() as *const IP_ADAPTER_ADDRESSES_LH;
    while !atual.is_null() {
        // SAFETY: a lista encadeada vive dentro de `buffer`.
        let a = unsafe { &*atual };
        // SAFETY: Description/FriendlyName sao nulos ou texto dentro do buffer.
        let (descricao, nome) = unsafe { (texto(a.Description), texto(a.FriendlyName)) };
        let virt = virtual_(a.IfType, &descricao, &nome);
        if a.OperStatus == OPER_UP {
            let mut u = a.FirstUnicastAddress;
            while !u.is_null() {
                // SAFETY: idem.
                let unicast = unsafe { &*u };
                let sa = unicast.Address.lpSockaddr;
                if !sa.is_null() {
                    // SAFETY: `sa` aponta para um sockaddr dentro do buffer.
                    let familia = unsafe { (*sa).sa_family };
                    if familia == AF_INET {
                        // SAFETY: familia AF_INET => e' um sockaddr_in.
                        let octetos = unsafe { (*(sa as *const SOCKADDR_IN)).sin_addr.S_un.S_addr }.to_ne_bytes();
                        let ip = Ipv4Addr::from(octetos);
                        if octetos[0] != 127 {
                            placas.push(Placa {
                                ip,
                                tipo: a.IfType,
                                virtual_: virt,
                                // SAFETY: a uniao e' {u64 | {Length, IfIndex}}; o Windows sempre preenche a segunda.
                                indice: unsafe { a.Anonymous1.Anonymous.IfIndex },
                                hyperv_externa: hyperv_externo(&descricao, &nome),
                                mac: mac_de(a),
                            });
                        }
                    }
                }
                u = unicast.Next;
            }
        }
        atual = a.Next;
    }

    if so_reais {
        placas = so_as_reais(placas, indice_da_saida());
    }
    // Cabo antes de Wi-Fi: numa rede mista o cabo costuma ser o caminho bom.
    let ordem = |t: u32| match t {
        IF_ETHERNET => 0,
        IF_WIFI => 1,
        _ => 9,
    };
    placas.sort_by_key(|p| (ordem(p.tipo), p.ip));
    placas
}

/// MACs das placas reais ativas: o que o servidor guarda para acordar este PC.
/// O servidor aprende o MAC de cada cliente quando ele conecta; com o cliente
/// desligado ou hibernado ja' e' tarde para perguntar.
pub fn macs_das_placas() -> Vec<String> {
    let mut vistos: Vec<String> = Vec::new();
    for p in listar(true) {
        if !p.mac.is_empty() && !vistos.contains(&p.mac) {
            vistos.push(p.mac);
        }
    }
    vistos
}

#[cfg(test)]
mod testes {
    use super::*;

    fn placa(ip: [u8; 4], virt: bool, externa: bool, indice: u32) -> Placa {
        Placa { ip: Ipv4Addr::from(ip), tipo: IF_ETHERNET, virtual_: virt, indice, hyperv_externa: externa, mac: String::new() }
    }

    #[test]
    fn descarta_virtual_e_apipa() {
        let r = so_as_reais(
            vec![placa([192, 168, 0, 5], false, false, 1), placa([10, 0, 0, 1], true, false, 2), placa([169, 254, 1, 1], false, false, 3)],
            0,
        );
        assert_eq!(r.len(), 1);
        assert_eq!(r[0].ip, Ipv4Addr::new(192, 168, 0, 5));
    }

    #[test]
    fn switch_externo_do_hyperv_entra_se_e_a_saida() {
        let v = placa([192, 168, 0, 9], true, true, 7);
        assert_eq!(so_as_reais(vec![v.clone(), placa([10, 1, 1, 1], false, false, 1)], 7).len(), 2);
        assert_eq!(so_as_reais(vec![v.clone(), placa([10, 1, 1, 1], false, false, 1)], 1).len(), 1);
        // sem nenhuma placa real, e' a unica rede do PC
        assert_eq!(so_as_reais(vec![v], 0).len(), 1);
    }

    #[test]
    fn reconhece_hyperv_e_virtuais() {
        assert!(hyperv_externo("Hyper-V Virtual Ethernet Adapter", "vEthernet (Externo)"));
        assert!(!hyperv_externo("Hyper-V Virtual Ethernet Adapter", "vEthernet (Default Switch)"));
        assert!(virtual_(IF_ETHERNET, "VMware Network Adapter", "VMnet1"));
        assert!(!virtual_(IF_ETHERNET, "Realtek PCIe GbE", "Ethernet"));
    }

    #[test]
    fn macs_tem_o_formato_do_python() {
        for m in macs_das_placas() {
            assert_eq!(m.len(), 17, "{m}");
            assert!(m.chars().all(|c| c == '-' || c.is_ascii_hexdigit() && !c.is_ascii_lowercase()), "{m}");
        }
    }
}
