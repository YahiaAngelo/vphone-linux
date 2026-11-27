//! `cargo run --manifest-path app/make-icon/Cargo.toml -- assets/warwin-icon.svg app/assets/warwin.ico`
//!
//! Renders the SVG at every size Windows Explorer, the taskbar and the title bar ask for and
//! writes them as one .ico with PNG-compressed entries (Windows Vista and later read those).

use std::{env, fs, process::ExitCode};

use resvg::{tiny_skia, usvg};

const SIZES: [u32; 9] = [16, 20, 24, 32, 40, 48, 64, 128, 256];

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let [svg, ico] = args.as_slice() else {
        eprintln!("usage: make-icon IN.svg OUT.ico");
        return ExitCode::from(2);
    };
    match run(svg, ico) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("make-icon: {error}");
            ExitCode::FAILURE
        }
    }
}

fn run(svg: &str, ico: &str) -> Result<(), String> {
    let data = fs::read(svg).map_err(|e| format!("{svg}: {e}"))?;
    let tree = usvg::Tree::from_data(&data, &usvg::Options::default()).map_err(|e| format!("{svg}: {e}"))?;
    let images = SIZES
        .iter()
        .map(|&size| {
            let mut pixmap = tiny_skia::Pixmap::new(size, size).ok_or("pixmap allocation failed")?;
            let scale = size as f32 / tree.size().width().max(tree.size().height());
            resvg::render(&tree, tiny_skia::Transform::from_scale(scale, scale), &mut pixmap.as_mut());
            pixmap.encode_png().map_err(|e| e.to_string())
        })
        .collect::<Result<Vec<_>, String>>()?;
    // ICONDIR, then one ICONDIRENTRY per image, then the PNG payloads.
    let mut out = Vec::new();
    out.extend_from_slice(&[0, 0, 1, 0]);
    out.extend_from_slice(&(SIZES.len() as u16).to_le_bytes());
    let mut offset = 6 + 16 * SIZES.len() as u32;
    for (&size, png) in SIZES.iter().zip(&images) {
        let side = if size >= 256 { 0 } else { size as u8 };
        out.extend_from_slice(&[side, side, 0, 0]);
        out.extend_from_slice(&1u16.to_le_bytes()); // colour planes
        out.extend_from_slice(&32u16.to_le_bytes()); // bits per pixel
        out.extend_from_slice(&(png.len() as u32).to_le_bytes());
        out.extend_from_slice(&offset.to_le_bytes());
        offset += png.len() as u32;
    }
    for png in &images {
        out.extend_from_slice(png);
    }
    fs::write(ico, out).map_err(|e| format!("{ico}: {e}"))
}
