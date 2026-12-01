//! Conversao DIB <-> PNG da imagem da area de transferencia. Porta de
//! `clipboard_win._dib_para_png` / `_png_para_dib` (que usam o Pillow).
//!
//! Imagens viajam como PNG (o DIB cru de um print de tela 4K passa de 30 MB).
//! O DIB que SAI daqui e' byte a byte o que o Pillow produz (BITMAPINFOHEADER de
//! 40 bytes, 24 bits, de baixo para cima, linhas alinhadas em 4 bytes): o teste
//! `teste_agente_rust.py` compara o hash dos dois.
//!
//! Le DIB de 1/4/8 bits (paleta), 16, 24 e 32 bits, BI_RGB ou BI_BITFIELDS, com
//! altura positiva ou negativa. RLE, JPEG e PNG embutidos no DIB nao: viram erro
//! e o chamador registra "nao consegui converter" (o Python faz o mesmo).

use std::io::Cursor;

/// PNG maior que isto e' descartado (igual a `TETO_IMAGEM` do Python).
pub const TETO_IMAGEM: usize = 8 * 1024 * 1024;

fn u16_em(b: &[u8], i: usize) -> Result<u16, String> {
    b.get(i..i + 2).map(|s| u16::from_le_bytes([s[0], s[1]])).ok_or_else(|| "DIB truncado".to_string())
}
fn u32_em(b: &[u8], i: usize) -> Result<u32, String> {
    b.get(i..i + 4).map(|s| u32::from_le_bytes([s[0], s[1], s[2], s[3]])).ok_or_else(|| "DIB truncado".to_string())
}

/// Extrai um canal de 8 bits de `valor` conforme a mascara (esticando para 0..255).
fn canal(valor: u32, mascara: u32) -> u8 {
    if mascara == 0 {
        return 0;
    }
    let desloc = mascara.trailing_zeros();
    let largura = (mascara >> desloc).count_ones();
    let v = (valor & mascara) >> desloc;
    let max = (1u32 << largura) - 1;
    ((v * 255 + max / 2) / max) as u8
}

/// DIB cru (o que o Windows entrega em CF_DIB) -> PNG RGB.
pub fn dib_para_png(dib: &[u8]) -> Result<Vec<u8>, String> {
    let cab = u32_em(dib, 0)? as usize;
    if cab < 40 || cab > dib.len() {
        return Err(format!("cabecalho de DIB de {cab} bytes nao suportado"));
    }
    let largura = u32_em(dib, 4)? as i32;
    let altura_bruta = u32_em(dib, 8)? as i32;
    let bpp = u16_em(dib, 14)? as u32;
    let compressao = u32_em(dib, 16)?;
    let usadas = u32_em(dib, 32)? as usize;
    if largura <= 0 || altura_bruta == 0 {
        return Err(format!("DIB de {largura}x{altura_bruta}"));
    }
    let de_cima_para_baixo = altura_bruta < 0;
    let (w, h) = (largura as usize, altura_bruta.unsigned_abs() as usize);
    if w.checked_mul(h).is_none_or(|n| n > 200_000_000) {
        return Err(format!("DIB de {w}x{h} grande demais"));
    }
    if compressao != 0 && compressao != 3 {
        return Err(format!("DIB com compressao {compressao} nao suportado"));
    }
    if compressao == 3 && bpp != 16 && bpp != 32 {
        return Err("BI_BITFIELDS so' vale em 16 e 32 bits".into());
    }

    // Mascaras (BITFIELDS) ou as padrao de cada profundidade.
    let (mut mr, mut mg, mut mb) = match bpp {
        16 => (0x7C00, 0x03E0, 0x001F),
        _ => (0x00FF_0000, 0x0000_FF00, 0x0000_00FF),
    };
    let mut inicio = cab;
    if compressao == 3 {
        mr = u32_em(dib, 40)?;
        mg = u32_em(dib, 44)?;
        mb = u32_em(dib, 48)?;
        if cab == 40 {
            inicio += 12; // so' no BITMAPINFOHEADER as mascaras vem DEPOIS do cabecalho
        }
    }
    let paleta: Vec<[u8; 3]> = if bpp <= 8 {
        let n = if usadas != 0 { usadas } else { 1usize << bpp };
        let mut p = Vec::with_capacity(n);
        for i in 0..n {
            let e = dib.get(inicio + i * 4..inicio + i * 4 + 4).ok_or("paleta truncada")?;
            p.push([e[2], e[1], e[0]]);
        }
        inicio += n * 4;
        p
    } else {
        Vec::new()
    };
    if !matches!(bpp, 1 | 4 | 8 | 16 | 24 | 32) {
        return Err(format!("DIB de {bpp} bits nao suportado"));
    }

    let linha = (w * bpp as usize).div_ceil(32) * 4;
    let pixels = dib.get(inicio..).ok_or("DIB sem pixels")?;
    if pixels.len() < linha * h {
        return Err("pixels do DIB truncados".into());
    }

    let mut rgb = vec![0u8; w * h * 3];
    for y in 0..h {
        let origem = if de_cima_para_baixo { y } else { h - 1 - y };
        let l = &pixels[origem * linha..origem * linha + linha];
        let saida = &mut rgb[y * w * 3..(y + 1) * w * 3];
        for x in 0..w {
            let px: [u8; 3] = match bpp {
                24 => [l[x * 3 + 2], l[x * 3 + 1], l[x * 3]],
                32 => {
                    let v = u32::from_le_bytes([l[x * 4], l[x * 4 + 1], l[x * 4 + 2], l[x * 4 + 3]]);
                    [canal(v, mr), canal(v, mg), canal(v, mb)]
                }
                16 => {
                    let v = u16::from_le_bytes([l[x * 2], l[x * 2 + 1]]) as u32;
                    [canal(v, mr), canal(v, mg), canal(v, mb)]
                }
                8 => *paleta.get(l[x] as usize).unwrap_or(&[0, 0, 0]),
                4 => {
                    let b = l[x / 2];
                    *paleta.get((if x % 2 == 0 { b >> 4 } else { b & 15 }) as usize).unwrap_or(&[0, 0, 0])
                }
                _ => {
                    let b = l[x / 8];
                    *paleta.get(((b >> (7 - x % 8)) & 1) as usize).unwrap_or(&[0, 0, 0])
                }
            };
            saida[x * 3..x * 3 + 3].copy_from_slice(&px);
        }
    }
    codificar_png(&rgb, w as u32, h as u32)
}

fn codificar_png(rgb: &[u8], w: u32, h: u32) -> Result<Vec<u8>, String> {
    let mut saida = Vec::new();
    {
        let mut e = png::Encoder::new(&mut saida, w, h);
        e.set_color(png::ColorType::Rgb);
        e.set_depth(png::BitDepth::Eight);
        let mut escritor = e.write_header().map_err(|e| e.to_string())?;
        escritor.write_image_data(rgb).map_err(|e| e.to_string())?;
    }
    Ok(saida)
}

/// PNG -> DIB de 24 bits, igual ao `Image.convert("RGB").save(.., "BMP")[14:]` do Pillow.
pub fn png_para_dib(png_bytes: &[u8]) -> Result<Vec<u8>, String> {
    let mut d = png::Decoder::new(Cursor::new(png_bytes));
    d.set_transformations(png::Transformations::EXPAND | png::Transformations::STRIP_16);
    let mut leitor = d.read_info().map_err(|e| e.to_string())?;
    let mut buf = vec![0; leitor.output_buffer_size().ok_or("PNG grande demais")?];
    let info = leitor.next_frame(&mut buf).map_err(|e| e.to_string())?;
    let (w, h) = (info.width as usize, info.height as usize);
    let canais = match info.color_type {
        png::ColorType::Rgb => 3,
        png::ColorType::Rgba => 4,
        png::ColorType::Grayscale => 1,
        png::ColorType::GrayscaleAlpha => 2,
        png::ColorType::Indexed => return Err("PNG indexado nao expandido".into()),
    };
    let linha_png = w * canais;
    let linha = (w * 24).div_ceil(32) * 4;
    let mut dib = Vec::with_capacity(40 + linha * h);
    dib.extend_from_slice(&40u32.to_le_bytes());
    dib.extend_from_slice(&(w as i32).to_le_bytes());
    dib.extend_from_slice(&(h as i32).to_le_bytes());
    dib.extend_from_slice(&1u16.to_le_bytes());
    dib.extend_from_slice(&24u16.to_le_bytes());
    dib.extend_from_slice(&0u32.to_le_bytes()); // BI_RGB
    dib.extend_from_slice(&((linha * h) as u32).to_le_bytes());
    dib.extend_from_slice(&3780i32.to_le_bytes()); // 96 dpi, como o Pillow
    dib.extend_from_slice(&3780i32.to_le_bytes());
    dib.extend_from_slice(&0u32.to_le_bytes());
    dib.extend_from_slice(&0u32.to_le_bytes());
    for y in (0..h).rev() {
        let l = &buf[y * linha_png..(y + 1) * linha_png];
        for x in 0..w {
            let (r, g, b) = match canais {
                1 | 2 => (l[x * canais], l[x * canais], l[x * canais]),
                _ => (l[x * canais], l[x * canais + 1], l[x * canais + 2]),
            };
            dib.extend_from_slice(&[b, g, r]);
        }
        dib.resize(dib.len() + (linha - w * 3), 0);
    }
    Ok(dib)
}

#[cfg(test)]
mod testes {
    use super::*;

    /// DIB de 24 bits, 3x2, igual ao que o Pillow gera para os pixels do teste.
    fn dib_3x2() -> Vec<u8> {
        let mut d = Vec::new();
        for v in [40u32, 3, 2] {
            d.extend_from_slice(&v.to_le_bytes());
        }
        d.extend_from_slice(&1u16.to_le_bytes());
        d.extend_from_slice(&24u16.to_le_bytes());
        for v in [0u32, 24, 3780, 3780, 0, 0] {
            d.extend_from_slice(&v.to_le_bytes());
        }
        // Valores do Python: ver `teste_agente_rust.py` (linhas de baixo para cima)
        d.extend_from_slice(&[0x0c, 0x0b, 0x0a, 0x0f, 0x0e, 0x0d, 0x12, 0x11, 0x10, 0, 0, 0]);
        d.extend_from_slice(&[0x03, 0x02, 0x01, 0x06, 0x05, 0x04, 0x09, 0x08, 0x07, 0, 0, 0]);
        d
    }

    #[test]
    fn dib_vai_e_volta_sem_perder_pixel() {
        let dib = dib_3x2();
        let png = dib_para_png(&dib).unwrap();
        assert_eq!(&png[..4], b"\x89PNG");
        assert_eq!(png_para_dib(&png).unwrap(), dib);
    }

    #[test]
    fn dib_de_cima_para_baixo_e_32_bits() {
        // 2x1, altura negativa, BI_RGB 32 bits: B G R X
        let mut d = Vec::new();
        for v in [40u32, 2, (-1i32) as u32] {
            d.extend_from_slice(&v.to_le_bytes());
        }
        d.extend_from_slice(&1u16.to_le_bytes());
        d.extend_from_slice(&32u16.to_le_bytes());
        for v in [0u32, 8, 0, 0, 0, 0] {
            d.extend_from_slice(&v.to_le_bytes());
        }
        d.extend_from_slice(&[1, 2, 3, 0xff, 4, 5, 6, 0xff]);
        let png = dib_para_png(&d).unwrap();
        let volta = png_para_dib(&png).unwrap();
        // 24 bits, linha de 2 pixels = 6 bytes + 2 de enchimento
        assert_eq!(&volta[40..], &[1, 2, 3, 4, 5, 6, 0, 0]);
    }

    #[test]
    fn lixo_e_erro_nao_panico() {
        assert!(dib_para_png(&[]).is_err());
        assert!(dib_para_png(&[1, 2, 3]).is_err());
        let mut d = dib_3x2();
        d.truncate(45);
        assert!(dib_para_png(&d).is_err());
        assert!(png_para_dib(b"nao e' png").is_err());
    }

    #[test]
    fn mascara_de_canal() {
        assert_eq!(canal(0x7C00, 0x7C00), 255);
        assert_eq!(canal(0, 0x7C00), 0);
        assert_eq!(canal(0x00FF_0000, 0x00FF_0000), 255);
    }
}
