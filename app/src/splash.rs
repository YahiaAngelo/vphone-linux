//! A short Waves intro in the launch terminal, not a separate window.

use std::{fmt::Write as _, thread, time::{Duration, Instant}};
use windows_sys::Win32::UI::WindowsAndMessaging::{SPI_GETCLIENTAREAANIMATION, SystemParametersInfoW};

use crate::{term::Console, ui};

const DURATION: Duration = Duration::from_millis(880);
const FRAME: Duration = Duration::from_millis(16);
const TOP: usize = 9;
const HEIGHT: usize = 12;
const MAX_WIDTH: usize = 96;
const WAVE: [(f32, char, &str); 5] = [
    (0.5, '~', ui::ACCENT),
    (1.5, '≈', "\x1b[38;2;94;141;224m"),
    (2.5, '∼', "\x1b[38;2;66;109;187m"),
    (4.0, '-', "\x1b[38;2;45;76;138m"),
    (6.0, '.', "\x1b[38;2;31;49;94m"),
];

fn width(console: &Console) -> Option<usize> {
    let (columns, rows) = console.size();
    (columns >= 54 && rows >= TOP + HEIGHT).then(|| (columns - 5).min(MAX_WIDTH))
}

fn draw(out: &mut String, width: usize, time: f32) {
    // Adapted from ascii-splash's MIT-licensed WavePattern.ts. Compute each
    // column's interference once; all rows share that crest.
    let mut crest = [0.0; MAX_WIDTH];
    for (x, y) in crest[..width].iter_mut().enumerate() {
        *y = HEIGHT as f32 / 2.0;
        for layer in [1.0, 2.0] {
            let phase = x as f32 * 0.09 * layer;
            let travel = time * 2.0 * layer;
            *y += ((phase + travel).sin() + 0.5 * (phase * 1.3 + travel * 0.8).sin())
                * (1.8 / layer);
        }
    }
    out.clear();
    let mut current = "";
    for row in 0..HEIGHT {
        let _ = write!(out, "\x1b[{};4H", TOP + row);
        for y in &crest[..width] {
            let distance = (row as f32 - y).abs();
            if let Some((_, glyph, color)) = WAVE.iter().find(|(limit, _, _)| distance < *limit) {
                if *color != current {
                    out.push_str(color);
                    current = color;
                }
                out.push(*glyph);
            } else {
                out.push(' ');
            }
        }
        out.push_str("\x1b[K");
    }
    out.push_str(ui::RESET);
}

pub fn show(console: &Console) {
    let mut motion = 1i32;
    // SAFETY: SPI_GETCLIENTAREAANIMATION writes one Win32 BOOL to the supplied pointer.
    unsafe { SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, (&mut motion as *mut i32).cast(), 0) };
    if motion == 0 || width(console).is_none() {
        return;
    }
    console.write("\x1b[?1049h\x1b[?25l\x1b[H");
    ui::banner(console);
    let start = Instant::now();
    let mut frame = String::with_capacity(8192);
    while let Some(width) = width(console) {
        let now = Instant::now();
        let elapsed = now.duration_since(start);
        if elapsed >= DURATION {
            break;
        }
        draw(&mut frame, width, elapsed.as_secs_f32());
        console.write(&frame);
        thread::sleep((now + FRAME).saturating_duration_since(Instant::now()));
    }
    console.write("\x1b[0m\x1b[?1049l\x1b[?25l");
}
