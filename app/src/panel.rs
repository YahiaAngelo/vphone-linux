//! The live panel under a running phone's key list: its name and iOS, frame rate with a
//! sparkline, worst frame gap and GPU time, QEMU's and the PC's CPU and memory, and iOS state.
//!
//! The panel is always `ROWS` lines and leaves the cursor at its top-left corner, so a redraw is
//! `\r` + erase-below + the panel, and a message line can be printed above it the same way.

use std::collections::VecDeque;

use crate::status::Sample;
use crate::ui::{self, ACCENT, BOLD, DIM, GREEN, RESET, TEXT, YELLOW};

pub const ROWS: usize = 5;
/// Seconds of history in the sparklines (one sample a second).
const HISTORY: usize = 20;
const BARS: [char; 8] = ['▁', '▂', '▃', '▄', '▅', '▆', '▇', '█'];
const GB: f64 = (1u64 << 30) as f64;

/// What the panel shows besides the live sample.
pub struct Info<'a> {
    pub name: &'a str,
    pub ios: Option<&'a str>,
    pub display: &'a str,
    pub glass: Option<bool>,
    pub pauses_when_minimized: bool,
}

#[derive(Default)]
pub struct Panel {
    fps: VecDeque<f64>,
    cores: VecDeque<f64>,
}

/// `\r` and erase from the cursor (the panel's top-left corner) to the end of the screen.
pub const ERASE: &str = "\r\x1b[J";

fn push(history: &mut VecDeque<f64>, value: f64) {
    if history.len() == HISTORY {
        history.pop_front();
    }
    history.push_back(value);
}

/// `values` as bars from 0 to `top`, padded on the left to the history's width.
fn sparkline(values: &VecDeque<f64>, top: f64) -> String {
    let pad = HISTORY.saturating_sub(values.len());
    let bars: String = values
        .iter()
        .map(|v| BARS[((v / top).clamp(0.0, 1.0) * (BARS.len() - 1) as f64).round() as usize])
        .collect();
    format!("{}{bars}", " ".repeat(pad))
}

/// One row: colored segments cut to `columns - 1` cells, so no row ever wraps.
fn row(segments: &[(String, &str)], columns: usize) -> String {
    let mut left = columns.saturating_sub(1);
    let mut out = String::new();
    for (text, color) in segments {
        if left == 0 {
            break;
        }
        let text = ui::fit(text, left);
        left -= text.chars().count();
        out += &format!("{color}{text}{RESET}");
    }
    out
}

fn label(text: &str) -> (String, &'static str) {
    (format!("    {text:<9}"), DIM)
}

fn sep() -> (String, &'static str) {
    ("  ·  ".to_string(), DIM)
}

impl Panel {
    /// The panel for `s` (also recorded in the sparklines), cursor back at its top-left corner.
    pub fn draw(&mut self, info: &Info, s: &Sample, columns: usize) -> String {
        push(&mut self.fps, s.frames.map_or(0.0, |f| f.fps));
        if let Some(c) = s.cpu_cores {
            push(&mut self.cores, c);
        }
        let rows = self.rows(info, s, columns);
        format!("{}\x1b[{}A\r", rows.join("\n"), ROWS - 1)
    }

    fn rows(&self, info: &Info, s: &Sample, columns: usize) -> [String; ROWS] {
        let clock = {
            let t = s.uptime.as_secs();
            format!("up {}:{:02}:{:02}", t / 3600, t / 60 % 60, t % 60)
        };
        let mut head = vec![(info.name.to_string(), BOLD)];
        if let Some(ios) = info.ios {
            head.push(("   ".into(), ""));
            head.push((ios.to_string(), TEXT));
        }
        if !info.display.is_empty() {
            head.push(sep());
            head.push((info.display.to_string(), TEXT));
        }
        head.push(sep());
        head.push((clock, DIM));
        // The ● takes 4 cells ahead of the row.
        let head = format!("  {GREEN}●{RESET} {}", row(&head, columns.saturating_sub(4)));

        let frames = match s.frames {
            Some(f) if f.fps >= 0.5 => {
                let color = if f.fps >= 30.0 { GREEN } else if f.fps >= 12.0 { YELLOW } else { TEXT };
                let mut parts = vec![label("Frames"), (format!("{:>3.0} fps  ", f.fps), color), (sparkline(&self.fps, 60.0), ACCENT)];
                if let Some(gap) = f.gap_ms {
                    parts.push(sep());
                    parts.push((format!("worst gap {gap:.0} ms"), if gap > 250.0 { YELLOW } else { TEXT }));
                }
                if let Some(gpu) = f.gpu_ms {
                    parts.push(sep());
                    parts.push((format!("GPU {gpu:.1} ms/frame"), TEXT));
                }
                parts
            }
            Some(_) => vec![label("Frames"), ("idle  ".into(), DIM), (sparkline(&self.fps, 60.0), ACCENT), sep(),
                            ("nothing on screen is changing".into(), DIM)],
            None => vec![label("Frames"), ("waiting for the first frame stats".into(), DIM)],
        };

        let top = self.cores.iter().copied().fold(1.0, f64::max);
        let mut cpu = vec![label("CPU")];
        match (s.cpu_cores, s.cpu_percent) {
            (Some(c), Some(p)) => {
                cpu.push((format!("QEMU {c:.1} cores ({p:.0}%)  "), TEXT));
                cpu.push((sparkline(&self.cores, top), ACCENT));
            }
            _ => cpu.push(("QEMU –".into(), DIM)),
        }
        if let Some(h) = s.host_cpu_percent {
            cpu.push(sep());
            cpu.push((format!("this PC {h:.0}% of {} threads", s.cpus), DIM));
        }

        let mut memory = vec![label("Memory")];
        memory.push((s.memory_bytes.map_or("QEMU –".into(), |m| format!("QEMU {:.1} GB", m as f64 / GB)), TEXT));
        if let Some((used, total)) = s.host_memory {
            memory.push(sep());
            memory.push((format!("this PC {:.1} of {:.1} GB in use", used as f64 / GB, total as f64 / GB), DIM));
        }

        let mut ios = vec![label("iOS")];
        ios.push(match info.glass {
            Some(true) => ("Liquid Glass on".into(), TEXT),
            Some(false) => ("Liquid Glass off".into(), TEXT),
            None => ("Liquid Glass …".into(), DIM),
        });
        if info.pauses_when_minimized {
            ios.push(sep());
            ios.push(("pauses while minimized".into(), DIM));
        }

        [head, row(&frames, columns), row(&cpu, columns), row(&memory, columns), row(&ios, columns)]
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::status::Frames;
    use std::time::Duration;

    /// Visible cells: the text without its `ESC [ ... m` color codes.
    fn cells(text: &str) -> usize {
        let mut n = 0;
        let mut escape = false;
        for c in text.chars() {
            match (escape, c) {
                (false, '\x1b') => escape = true,
                (true, 'm') => escape = false,
                (true, _) => {}
                (false, _) => n += 1,
            }
        }
        n
    }

    fn sample() -> Sample {
        Sample {
            cpu_percent: Some(13.2),
            cpu_cores: Some(2.1),
            memory_bytes: Some(3_600_000_000),
            frames: Some(Frames { fps: 24.0, gap_ms: Some(101.2), gpu_ms: Some(0.55) }),
            host_cpu_percent: Some(34.0),
            host_memory: Some((21 << 30, 32 << 30)),
            cpus: 16,
            uptime: Duration::from_secs(751),
        }
    }

    #[test]
    fn rows_never_wrap_and_the_cursor_returns_to_the_top() {
        let info = Info { name: "final-1", ios: Some("iOS 26.6.2 · iPhone17,3"), display: "1x 448x932", glass: Some(true),
                          pauses_when_minimized: true };
        let mut panel = Panel::default();
        for columns in [20, 60, 100, 200] {
            let drawn = panel.draw(&info, &sample(), columns);
            let (body, tail) = drawn.rsplit_once("\x1b[").unwrap();
            assert_eq!(tail, format!("{}A\r", ROWS - 1));
            let lines: Vec<&str> = body.split('\n').collect();
            assert_eq!(lines.len(), ROWS);
            for line in lines {
                assert!(cells(line) < columns, "{columns}: {line:?} is {} cells", cells(line));
            }
        }
        let wide = panel.rows(&info, &sample(), 200).join("\n");
        for text in ["final-1", "24 fps", "worst gap 101 ms", "GPU 0.6 ms/frame", "QEMU 2.1 cores (13%)",
                     "this PC 34% of 16 threads", "QEMU 3.4 GB", "this PC 21.0 of 32.0 GB in use", "up 0:12:31",
                     "Liquid Glass on", "pauses while minimized"] {
            assert!(wide.contains(text), "missing {text:?} in {wide}");
        }
    }

    #[test]
    fn sparkline_scales_to_its_top() {
        let values: VecDeque<f64> = [0.0, 30.0, 60.0, 90.0].into_iter().collect();
        assert_eq!(sparkline(&values, 60.0).trim_start(), "▁▅██");
        assert_eq!(sparkline(&values, 60.0).chars().count(), HISTORY);
    }
}

