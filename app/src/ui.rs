//! Drawing: the banner, `[*]` step lines with a spinner and timer, and arrow-key menus. Every
//! update is one write of a whole line (`\r` + text + erase-to-end), so nothing flickers.

use std::time::{Duration, Instant};

use crate::term::{Console, Key};

pub const RESET: &str = "\x1b[0m";
pub const BOLD: &str = "\x1b[1m";
pub const DIM: &str = "\x1b[38;2;120;130;150m";
pub const TEXT: &str = "\x1b[38;2;220;226;240m";
pub const ACCENT: &str = "\x1b[38;2;127;174;255m";
pub const GREEN: &str = "\x1b[38;2;120;220;150m";
pub const YELLOW: &str = "\x1b[38;2;250;204;90m";
pub const RED: &str = "\x1b[38;2;255;115;115m";

/// figlet's "standard" letters for w, a, r, w, i, n, one column apart.
pub(crate) const LOGO: [&str; 5] = [
    r"                                      _",
    r"__      __   __ _   _ __  __      __ (_)  _ __",
    r"\ \ /\ / /  / _` | | '__| \ \ /\ / / | | | '_ \",
    r" \ V  V /  | (_| | | |     \ V  V /  | | | | | |",
    r"  \_/\_/    \__,_| |_|      \_/\_/   |_| |_| |_|",
];

pub fn banner(console: &Console) {
    // The icon's blues, top to bottom.
    let shades = [(204, 223, 255), (173, 203, 255), (147, 187, 255), (127, 174, 255), (83, 147, 255)];
    let mut text = String::from("\n");
    for (line, (r, g, b)) in LOGO.iter().zip(shades) {
        text += &format!("   \x1b[38;2;{r};{g};{b}m{BOLD}{line}{RESET}\n");
    }
    text += &format!(
        "   {DIM}virtual iPhone for Windows{RESET}   {ACCENT}v{}{RESET}\n\n",
        env!("CARGO_PKG_VERSION")
    );
    console.write(&text);
}

pub fn elapsed(d: Duration) -> String {
    let s = d.as_secs();
    match s {
        0..10 => format!("{:.1} s", d.as_secs_f32()),
        10..60 => format!("{s} s"),
        60..3600 => format!("{} min {:02} s", s / 60, s % 60),
        _ => format!("{} h {:02} min", s / 3600, s / 60 % 60),
    }
}

/// Cuts `text` to `width` characters (every character drawn here is one cell wide).
pub fn fit(text: &str, width: usize) -> String {
    if text.chars().count() <= width {
        text.to_string()
    } else {
        let mut cut: String = text.chars().take(width.saturating_sub(1)).collect();
        cut.push('…');
        cut
    }
}

#[derive(Clone, Copy)]
pub enum Mark {
    Done,
    Info,
    Warn,
    Fail,
    /// A dim `[*]`: a fact worth one quiet line.
    Quiet,
}

impl Mark {
    /// The color and sign of the `[ ]` marker, and the text color.
    pub fn style(self) -> (&'static str, &'static str, &'static str) {
        match self {
            Mark::Done => (GREEN, "*", TEXT),
            Mark::Info => (ACCENT, "i", TEXT),
            Mark::Warn => (YELLOW, "!", TEXT),
            Mark::Fail => (RED, "x", TEXT),
            Mark::Quiet => (DIM, "*", DIM),
        }
    }
}

struct Active {
    label: String,
    detail: String,
    started: Instant,
}

/// The step list: finished steps scroll up; the active one redraws in place on the last line.
pub struct Steps<'a> {
    console: &'a Console,
    active: Option<Active>,
    /// Whole seconds shown on the active line when it was last drawn.
    shown_secs: u64,
}

impl<'a> Steps<'a> {
    pub fn new(console: &'a Console) -> Self {
        Steps { console, active: None, shown_secs: 0 }
    }

    fn active_line(&self) -> String {
        let Some(a) = &self.active else { return String::new() };
        let columns = self.console.columns().saturating_sub(1);
        let secs = a.started.elapsed().as_secs();
        let time = if secs < 60 { format!("{secs} s") } else { elapsed(a.started.elapsed()) };
        let head_len = 6 + a.label.chars().count() + 2 + time.chars().count();
        let mut line = format!("  {ACCENT}[·]{RESET} {TEXT}{}{RESET}  {DIM}{time}", fit(&a.label, columns.saturating_sub(12)));
        if !a.detail.is_empty() && head_len + 5 < columns {
            line += &format!("  · {}", fit(&a.detail, columns - head_len - 4));
        }
        line + RESET
    }

    fn redraw(&mut self) {
        self.shown_secs = self.active.as_ref().map_or(0, |a| a.started.elapsed().as_secs());
        let text = format!("\r{}\x1b[K", self.active_line());
        self.console.write(&text);
    }

    /// Keeps the active step's elapsed time current; call often (it redraws only when the shown second changes).
    pub fn tick(&mut self) {
        if self.active.as_ref().is_some_and(|a| a.started.elapsed().as_secs() != self.shown_secs) {
            self.redraw();
        }
    }

    pub fn begin(&mut self, label: impl Into<String>) {
        let label = label.into();
        if self.active.as_ref().is_some_and(|a| a.label == label) {
            return;
        }
        self.done();
        self.active = Some(Active { label, detail: String::new(), started: Instant::now() });
        self.redraw();
    }

    pub fn detail(&mut self, detail: impl Into<String>) {
        if let Some(a) = &mut self.active {
            a.detail = detail.into();
            self.redraw();
        }
    }

    /// Prints a finished line above the active step.
    pub fn line(&mut self, mark: Mark, text: &str) {
        let (color, sign, text_color) = mark.style();
        let body = fit(text, self.console.columns().saturating_sub(8));
        let tail = self.active_line();
        self.console.write(&format!("\r  {color}[{sign}]{RESET} {text_color}{body}{RESET}\x1b[K\n{tail}\x1b[K"));
    }

    /// Finishes the active step as done, with its time.
    pub fn done(&mut self) {
        if let Some(a) = self.active.take() {
            let time = elapsed(a.started.elapsed());
            self.console.write(&format!(
                "\r  {GREEN}[*]{RESET} {TEXT}{}{RESET}  {DIM}{time}{RESET}\x1b[K\n",
                fit(&a.label, self.console.columns().saturating_sub(20))
            ));
        }
    }

    pub fn fail(&mut self, why: &str) {
        if let Some(a) = self.active.take() {
            self.console.write(&format!("\r  {RED}[x]{RESET} {TEXT}{}{RESET}\x1b[K\n", a.label));
        }
        for line in why.lines() {
            self.line(Mark::Fail, line);
        }
    }
}

pub enum Choice {
    Picked(usize),
    Quit,
}

/// An arrow-key / number menu. With `countdown`, the default is taken after that many seconds
/// unless a key is pressed first.
/// `tag` marks one item (e.g. the current setting) with a highlighted note after it.
pub fn menu(
    console: &Console,
    title: &str,
    items: &[(String, String)],
    default: usize,
    tag: Option<(usize, &str)>,
    countdown: Option<u64>,
) -> Choice {
    let mut selected = default.min(items.len().saturating_sub(1));
    let deadline = countdown.map(|s| Instant::now() + Duration::from_secs(s));
    let mut counting = deadline.is_some();
    let lines = items.len() + 2;
    let name_width = items.iter().map(|(n, _)| n.chars().count()).max().unwrap_or(0) + 3;
    let mut first = true;
    loop {
        let columns = console.columns().saturating_sub(1);
        let mut text = String::new();
        if !first {
            text += &format!("\x1b[{}A", lines);
        }
        first = false;
        text += &format!("\r  {ACCENT}[?]{RESET} {BOLD}{TEXT}{title}{RESET}\x1b[K\n");
        for (i, (name, note)) in items.iter().enumerate() {
            let (pointer, color) = if i == selected { (format!("{ACCENT}❯"), TEXT) } else { (" ".into(), DIM) };
            let mark = tag.filter(|(at, _)| *at == i).map(|(_, t)| format!("  ← {t}"));
            let room = columns.saturating_sub(8 + mark.as_ref().map_or(0, |m| m.chars().count()));
            let line = fit(&format!("{:>2}) {name:<name_width$}{note}", i + 1), room);
            let mark = mark.map(|m| format!("{ACCENT}{m}")).unwrap_or_default();
            text += &format!("\r    {pointer} {color}{line}{mark}{RESET}\x1b[K\n");
        }
        let keys = format!("↑/↓ or 1-{}, Enter to choose, q to quit", items.len());
        let hint = match (counting, deadline) {
            (true, Some(d)) => format!(
                "{keys} · {ACCENT}picks ❯ in {} s{RESET}",
                d.saturating_duration_since(Instant::now()).as_secs() + 1
            ),
            _ => keys,
        };
        text += &format!("\r      {DIM}{hint}{RESET}\x1b[K\n");
        console.write(&text);
        let wait = if counting { Duration::from_millis(250) } else { Duration::from_secs(3600) };
        let key = console.key(wait);
        if key.is_some() {
            counting = false;
        }
        let picked = match key {
            None if counting && deadline.is_some_and(|d| Instant::now() >= d) => Some(selected),
            None => None,
            Some(Key::Up) => {
                selected = (selected + items.len() - 1) % items.len();
                None
            }
            Some(Key::Down) => {
                selected = (selected + 1) % items.len();
                None
            }
            Some(Key::Enter) => Some(selected),
            Some(Key::Char(c)) if c.is_ascii_digit() => {
                let n = c as usize - '0' as usize;
                (1..=items.len()).contains(&n).then(|| n - 1)
            }
            Some(Key::Char('q') | Key::Escape | Key::Interrupt) => {
                console.write(&format!("\x1b[{lines}A\r\x1b[J"));
                return Choice::Quit;
            }
            Some(_) => None,
        };
        if let Some(i) = picked {
            // Collapse the menu into one line.
            console.write(&format!(
                "\x1b[{lines}A\r\x1b[J  {GREEN}[*]{RESET} {TEXT}{title:<8} {BOLD}{}{RESET}\n",
                items[i].0
            ));
            return Choice::Picked(i);
        }
    }
}

/// Waits for any key (for messages that must not vanish with the window).
pub fn pause(console: &Console, prompt: &str) -> Key {
    console.drain();
    console.write(&format!("\n  {DIM}{prompt}{RESET}"));
    loop {
        if let Some(key) = console.key(Duration::from_secs(3600)) {
            console.write("\r\x1b[K");
            return key;
        }
    }
}
