#[cfg(not(all(target_os = "windows", target_arch = "x86_64")))]
compile_error!("winprof requires native x86-64 Windows");

mod stack;
mod symbols;
mod win;

use std::{collections::{BTreeMap, HashMap, HashSet}, ffi::OsString, fs::File, io::{self, BufWriter, Write}, path::{Path, PathBuf}, sync::atomic::{AtomicBool, Ordering}, thread, time::{Duration, Instant}};
use symbols::{Module, image_at, largest_exec_allocation, module_at, region_at};
use win::{Context, Process, Thread, Timer, Times};

const USAGE: &str = "Usage: winprof PID [--seconds 40] [--hz 1000] [--cold-hz 100 --hot 12] [--hot-tids 1,2 --lanes 4] [--stack-hz 16] [--nm llvm-nm] [--out winprof]\n\
Samples via SuspendThread/GetThreadContext/ResumeThread (same user, no debugger attach).\n\
--hz targets samples/s/thread. --cold-hz limits non-hot threads to a separate rate.\n\
Hot selection favors named vCPUs and recent CPU time unless --hot-tids pins it.\n\
--lanes splits explicitly selected hot threads across sampler threads (default 1,\n\
serial; >1 also creates a cold lane). --stack-hz limits copied Windows stacks\n\
per thread; zero (default) disables stacks. Output:\n\
PREFIX.threads.tsv, PREFIX.flat.tsv, PREFIX.stacks.folded, PREFIX.maps.tsv and a text summary.";

struct Config {
    pid: u32, duration: Duration, hz: u32, cold_hz: u32, hot: usize, hot_tids: Option<Vec<u32>>,
    lanes: usize, stack_hz: u32, nm: PathBuf, out: PathBuf,
}
impl Config {
    fn parse() -> Result<Option<Self>, String> {
        let mut args = std::env::args_os().skip(1);
        let Some(first) = args.next() else { return Ok(None); };
        if first == "--help" || first == "-h" { return Ok(None); }
        fn number<T: std::str::FromStr>(input: OsString, label: &str) -> Result<T, String> {
            input.to_str().and_then(|s| s.parse().ok()).ok_or_else(|| format!("invalid {label}: {}", input.to_string_lossy()))
        }
        let mut c = Self { pid: number(first, "PID")?, duration: Duration::from_secs(40), hz: 1000, cold_hz: 0, hot: 12,
            hot_tids: None, lanes: 1, stack_hz: 0, nm: "llvm-nm".into(), out: "winprof".into() };
        while let Some(flag) = args.next() {
            let raw = args.next().ok_or_else(|| format!("missing value for {}", flag.to_string_lossy()))?;
            match flag.to_str() {
                Some("--seconds") => { let seconds: u64 = number(raw, "duration")?; c.duration = Duration::from_secs(seconds); }
                Some("--hz") => c.hz = number(raw, "Hz")?,
                Some("--cold-hz") => c.cold_hz = number(raw, "cold Hz")?,
                Some("--hot") => c.hot = number(raw, "hot count")?,
                Some("--hot-tids") => {
                    let mut tids: Vec<u32> = raw.to_str().ok_or("invalid TIDs")?.split(',')
                        .map(|tid| tid.parse().map_err(|_| format!("invalid TID: {tid}"))).collect::<Result<_, _>>()?;
                    tids.sort_unstable();
                    tids.dedup();
                    if tids.contains(&0) { return Err("TIDs must be positive".into()); }
                    c.hot_tids = Some(tids);
                }
                Some("--lanes") => c.lanes = number(raw, "lane count")?,
                Some("--stack-hz") => c.stack_hz = number(raw, "stack Hz")?,
                Some("--nm") => c.nm = raw.into(),
                Some("--out") => c.out = raw.into(),
                _ => return Err(format!("unknown option {}", flag.to_string_lossy())),
            }
        }
        if c.cold_hz == 0 { c.cold_hz = c.hz; }
        if c.pid == 0 || c.duration.is_zero() || c.duration > Duration::from_secs(3600) || !(1..=4000).contains(&c.hz)
            || c.cold_hz > c.hz || c.stack_hz > c.hz {
            return Err("require PID > 0, seconds 1..3600, cold-hz <= hz and stack-hz <= hz (1..4000)".into());
        }
        if !(1..=8).contains(&c.lanes) || (c.lanes > 1 && (c.hot_tids.as_ref().is_none_or(|ids| ids.len() < c.lanes))) {
            return Err("--lanes must be 1..8 and >1 requires at least that many explicit --hot-tids".into());
        }
        Ok(Some(c))
    }
}

struct ThreadData {
    tid: u32, thread: Thread, first: Times, last: Times, last_cpu_delta: u64,
    alive: bool, hot: bool, due: Instant, stack_due: Instant, attempts: u64, samples: u64,
    capture_ns: u64, max_capture_ns: u64,
    leaves: HashMap<u64, u64>, stacks: Vec<stack::Snapshot>,
}
impl ThreadData {
    fn new(tid: u32, thread: Thread, times: Times, now: Instant) -> Self {
        Self { tid, thread, first: times, last: times, last_cpu_delta: 0, alive: true, hot: false,
            due: now, stack_due: now, attempts: 0, samples: 0, capture_ns: 0, max_capture_ns: 0,
            leaves: HashMap::new(), stacks: Vec::new() }
    }
}

fn refresh(config: &Config, threads: &mut Vec<ThreadData>, now: Instant, lane: usize, unavailable: &mut HashSet<u32>) -> io::Result<()> {
    let pid = config.pid;
    let ids: HashSet<u32> = win::thread_ids(pid)?.into_iter().collect();
    let belongs = |tid| config.lanes == 1 || config.hot_tids.as_ref().unwrap().binary_search(&tid).map_or(lane == 0, |i| (i % config.lanes) + 1 == lane);
    for row in threads.iter_mut().filter(|t| t.alive) {
        if let Ok(times) = row.thread.times() {
            row.last_cpu_delta = times.total().saturating_sub(row.last.total());
            row.last = times;
            row.alive = times.exit == 0 && ids.contains(&row.tid);
        } else { row.alive = false; }
    }
    let known: HashSet<_> = threads.iter().filter(|t| t.alive).map(|t| t.tid).collect();
    for tid in ids.difference(&known).filter(|&&tid| belongs(tid)) {
        match Thread::open(pid, *tid).and_then(|thread| thread.times().map(|times| (thread, times))) {
            Ok((thread, times)) if times.exit == 0 => threads.push(ThreadData::new(*tid, thread, times, now)),
            _ => { unavailable.insert(*tid); }
        }
    }
    if let Some(tids) = &config.hot_tids {
        for row in threads.iter_mut().filter(|t| t.alive) { row.hot = tids.binary_search(&row.tid).is_ok(); }
        return Ok(());
    }
    let mut ranked: Vec<_> = threads.iter_mut().filter(|t| t.alive).collect();
    ranked.sort_unstable_by_key(|t| std::cmp::Reverse((t.thread.name.contains("/TCG"), t.last_cpu_delta, t.last.total(), t.tid)));
    for (i, thread) in ranked.into_iter().enumerate() { thread.hot = i < config.hot; }
    Ok(())
}

fn jitter(seed: &mut u32, period: Duration) -> Duration {
    *seed ^= *seed << 13;
    *seed ^= *seed >> 17;
    *seed ^= *seed << 5;
    Duration::from_nanos((period.as_nanos() as u64 / 3) * u64::from(*seed & 1023) / 1024)
}

fn wait_module(name: &str) -> bool {
    matches!(name, "ntdll.dll" | "kernelbase.dll" | "kernel32.dll" | "win32u.dll" | "user32.dll")
}
fn wait_leaf(module: &str, symbol: &str) -> bool {
    wait_module(module) && (symbol.starts_with("NtWaitFor") || symbol.starts_with("NtRemoveIoCompletion")
        || matches!(symbol, "NtDelayExecution" | "NtUserGetMessage" | "NtUserWaitMessage" | "NtUserMsgWaitForMultipleObjectsEx" | "NtAlpcSendWaitReceivePort"))
}

struct Capture<'a> {
    config: &'a Config,
    target: &'a Process,
    images: &'a [win::Image],
    private: &'a [win::Region],
    jit: Option<u64>,
    started: Instant,
    aborted: AtomicBool,
}
impl Capture<'_> {
    fn lane(&self, lane: usize) -> io::Result<(Vec<ThreadData>, HashSet<u32>)> {
        let result = self.record(lane);
        if result.is_err() { self.aborted.store(true, Ordering::Relaxed); }
        result
    }
    fn record(&self, lane: usize) -> io::Result<(Vec<ThreadData>, HashSet<u32>)> {
        let config = self.config;
        let hot_period = Duration::from_secs(1) / config.hz;
        let cold_period = Duration::from_secs(1) / config.cold_hz;
        let stack_period = if config.stack_hz != 0 { Duration::from_secs(1) / config.stack_hz } else { Duration::ZERO };
        let timer = Timer::new()?;
        let mut threads = Vec::new();
        let mut unavailable = HashSet::new();
        refresh(config, &mut threads, Instant::now(), lane, &mut unavailable)?;
        if threads.is_empty() && config.lanes == 1 {
            return Err(io::Error::new(io::ErrorKind::NotFound, "no accessible target threads"));
        }
        let deadline = self.started + config.duration;
        let mut next_refresh = self.started + Duration::from_secs(1);
        let mut seed = 0x9e37_79b9 ^ lane as u32;
        let mut ctx = Context::new();
        // Spread cold threads throughout the period rather than stopping the
        // hot lane to sample them all in one large burst.
        let total = threads.len().max(1) as u32;
        for (i, row) in threads.iter_mut().enumerate().filter(|(_, t)| !t.hot) {
            row.due = self.started + cold_period * i as u32 / total;
        }
        let stopped = || win::STOP.load(Ordering::Relaxed) || self.aborted.load(Ordering::Relaxed);
        'record: loop {
            let now = Instant::now();
            if stopped() || now >= deadline { break; }
            if now >= next_refresh {
                if self.target.times()?.exit != 0 { break; }
                refresh(config, &mut threads, now, lane, &mut unavailable)?;
                next_refresh = now + Duration::from_secs(1);
            }
            let mut next = deadline.min(next_refresh);
            for data in threads.iter_mut().filter(|t| t.alive) {
                let now = Instant::now();
                if now >= deadline || stopped() { break 'record; }
                if data.due > now { next = next.min(data.due); continue; }
                let period = if data.hot { hot_period } else { cold_period };
                // Absolute deadlines keep resume latency out of the commanded rate.
                data.due = data.due.max(now - period / 2) + period * 5 / 6 + jitter(&mut seed, period);
                next = next.min(data.due);
                data.attempts += 1;
                let Ok(suspended) = win::Suspended::new(&data.thread.handle) else { continue; };
                let stack_due = config.stack_hz != 0 && data.stack_due <= now;
                let got_context = suspended.context(&mut ctx, stack_due);
                let snapshot = if got_context && stack_due && image_at(self.images, ctx.rip).is_some_and(|m| wait_module(&m.name)) {
                    stack::Snapshot::capture(self.target.0.raw(), &ctx)
                } else { None };
                if let Err(e) = suspended.resume() {
                    if data.thread.times().is_ok_and(|t| t.exit != 0) { data.alive = false; continue; }
                    return Err(io::Error::new(e.kind(), format!("ResumeThread tid {}: {e}", data.tid)));
                }
                if stack_due { data.stack_due = now + stack_period; }
                if got_context {
                    data.samples += 1;
                    let ns = now.elapsed().as_nanos() as u64;
                    data.capture_ns += ns;
                    data.max_capture_ns = data.max_capture_ns.max(ns);
                    let key = if let (Some(jit), Some(range)) = (self.jit, region_at(self.private, ctx.rip)) {
                        if range.allocation == jit { jit } else { ctx.rip }
                    } else { ctx.rip };
                    *data.leaves.entry(key).or_insert(0) += 1;
                    if let Some(snapshot) = snapshot { data.stacks.push(snapshot); }
                }
            }
            timer.until(next)?;
        }
        for data in &mut threads { if let Ok(times) = data.thread.times() { data.last = times; } }
        Ok((threads, unavailable))
    }
}

fn sample(config: &Config) -> io::Result<()> {
    let target = Process::open(config.pid)?;
    let image = target.image()?;
    let initial_images = win::images(config.pid)?;
    let private = target.exec_private()?;
    let jit = largest_exec_allocation(&private);
    let is_qemu = image.file_name().and_then(|s| s.to_str()).is_some_and(|s| s.to_ascii_lowercase().starts_with("qemu-system-"));
    // Don't identify another runtime's private executable allocation as QEMU TCG.
    let jit = if is_qemu { jit.map(|(base, _)| base) } else { None };
    win::handle_cancel()?;
    let self_process = win::self_times()?;
    let initial_cpu = target.times()?;
    let initial_faults = target.faults();
    let started_at = win::timestamp();
    let started = Instant::now();
    let capture = Capture { config, target: &target, images: &initial_images, private: &private, jit, started, aborted: AtomicBool::new(false) };
    eprintln!("recording pid={} for up to {:.1}s ({}/{}/{} Hz hot/cold/stacks; {} hot lanes)", config.pid, config.duration.as_secs_f64(), config.hz, config.cold_hz, config.stack_hz, config.lanes);
    let (mut threads, unavailable) = thread::scope(|scope| -> io::Result<_> {
        let capture = &capture;
        let mut workers = Vec::new();
        if config.lanes > 1 {
            workers.reserve_exact(config.lanes);
            for lane in 1..=config.lanes {
                match thread::Builder::new().spawn_scoped(scope, move || capture.lane(lane)) {
                    Ok(worker) => workers.push(worker),
                    Err(e) => { capture.aborted.store(true, Ordering::Relaxed); return Err(e); }
                }
            }
        }
        let (mut threads, mut unavailable) = capture.lane(0)?;
        for worker in workers {
            let (other, missing) = worker.join().map_err(|_| io::Error::other("sampling lane panicked"))??;
            threads.extend(other);
            unavailable.extend(missing);
        }
        Ok((threads, unavailable))
    })?;
    if threads.iter().all(|thread| thread.samples == 0) {
        return Err(io::Error::new(io::ErrorKind::NotFound, "no thread contexts captured"));
    }
    let elapsed = started.elapsed().as_secs_f64();
    let profiler_cpu = (win::self_times()?.total() - self_process.total()) as f64 / 1e7;
    let final_cpu = target.times()?;
    let faults = initial_faults.zip(target.faults()).map(|(a, b)| b.wrapping_sub(a));
    eprintln!("captured {:.3}s on {} threads; symbolizing and unwinding", elapsed, threads.len());
    let mut images = initial_images;
    if let Ok(end) = win::images(config.pid) {
        // Include lazy-loaded DLLs. Do not silently replace earlier images at a
        // reused address; those ranges have time-ambiguous provenance.
        for module in end {
            if let Some(old) = images.iter_mut().find(|m| m.base < module.end && module.base < m.end) {
                if old.base != module.base || old.end != module.end || old.path != module.path {
                    old.name = "ambiguous-image".into();
                    old.path.clear();
                    old.base = old.base.min(module.base);
                    old.end = old.end.max(module.end);
                }
            } else { images.push(module); }
        }
    }
    images.sort_unstable_by_key(|image| image.base);
    let modules: Vec<_> = images.into_iter().map(|m| Module::new(m, &config.nm)).collect();
    threads.sort_unstable_by_key(|t| std::cmp::Reverse(t.last.total().saturating_sub(t.first.total())));

    let mut thread_out = output(&config.out, ".threads.tsv")?;
    let mut flat_out = output(&config.out, ".flat.tsv")?;
    let mut maps_out = output(&config.out, ".maps.tsv")?;
    let mut stack_out = output(&config.out, ".stacks.folded")?;
    writeln!(thread_out, "tid\trole\tname\tstart_address\tstart_symbol\tuser_cpu_s\tkernel_cpu_s\tsamples\tfailed\thz\tstacks\twith_caller\tcapture_mean_us\tcapture_max_us")?;
    writeln!(flat_out, "tid\tclass\tmodule\tsymbol\tsamples\tthread_pct")?;
    writeln!(maps_out, "kind\tbase\tend\tallocation\tprotection\tcoff\texports\tpath")?;
    for m in &modules {
        writeln!(maps_out, "module\t{:#x}\t{:#x}\t\t\t{}\t{}\t{}", m.image.base, m.image.end, m.coff_count, m.export_count, m.image.path.display())?;
    }
    for region in &private {
        let kind = if Some(region.allocation) == jit { "tcg-candidate" } else { "private-exec" };
        writeln!(maps_out, "{kind}\t{:#x}\t{:#x}\t{:#x}\t{:#x}\t\t\t", region.base, region.end, region.allocation, region.protect)?;
    }
    let age = started_at.saturating_sub(initial_cpu.create) as f64 / 1e7;
    println!("pid={} image={} process_age_s={age:.3} elapsed_s={elapsed:.3} profiler_cpu_s={profiler_cpu:.3}", config.pid, image.display());
    println!("user_cpu_s={:.3} kernel_cpu_s={:.3} page_faults_delta={} unopenable_tids={} request_hz={}/{}", 
        final_cpu.user.saturating_sub(initial_cpu.user) as f64 / 1e7, final_cpu.kernel.saturating_sub(initial_cpu.kernel) as f64 / 1e7,
        faults.map_or_else(|| "unknown".into(), |n| n.to_string()), unavailable.len(), config.hz, config.cold_hz);
    if let Some(base) = jit {
        let bytes: u64 = private.iter().filter(|r| r.allocation == base).map(|r| r.end - r.base).sum();
        println!("TCG candidate allocation {base:#x}, {:.3} MiB executable", bytes as f64 / 1048576.0);
    }
    for data in threads {
        let start_module = module_at(&modules, data.thread.start);
        let start_symbol = start_module.and_then(|m| m.symbol(data.thread.start));
        let mut buckets: HashMap<(_, _, _), u64> = HashMap::new();
        for (address, count) in data.leaves {
            let item = if Some(address) == jit {
                ("tcg-jit", "[tcg]", "[generated code]".to_owned())
            } else if let Some(m) = module_at(&modules, address) {
                let name = &m.image.name;
                let symbol = m.symbol(address);
                let kind = if name.starts_with("qemu-system-") { "qemu" }
                    else if symbol.is_some_and(|s| wait_leaf(name, s)) { "windows-wait" }
                    else if wait_module(name) { "windows-runtime" }
                    else if name.starts_with("nv") || name == "vulkan-1.dll" { "graphics-dll" }
                    else { "module" };
                (kind, name.as_str(), symbol.map_or_else(|| format!("+{:#x}", address - m.image.base), str::to_owned))
            } else if region_at(&private, address).is_some() {
                ("private-exec", "[private]", format!("{address:#x}"))
            } else { ("unknown", "[unknown]", format!("{address:#x}")) };
            *buckets.entry(item).or_default() += count;
        }
        let mut vcpu = data.thread.name.contains("/TCG") || start_symbol == Some("mttcg_cpu_thread_fn")
            || buckets.keys().any(|(kind, _, _)| *kind == "tcg-jit");
        let mut folded = BTreeMap::new();
        let mut with_caller = 0;
        let stack_count = data.stacks.len();
        let mut frames = Vec::new();
        for snapshot in &data.stacks {
            frames.clear();
            with_caller += usize::from(stack::walk(target.0.raw(), &modules, snapshot, |address| frames.push(address)));
            vcpu |= frames.iter().any(|&pc| module_at(&modules, pc).and_then(|m| m.symbol(pc)) == Some("mttcg_cpu_thread_fn"));
            let labels = frames.iter().rev().map(|&address| {
                if region_at(&private, address).is_some_and(|r| Some(r.allocation) == jit) { "[tcg]".into() }
                else { module_at(&modules, address).map_or_else(|| format!("{address:#x}"), |m| m.label(address)).replace(';', ":") }
            }).collect::<Vec<_>>().join(";");
            *folded.entry(labels).or_insert(0u64) += 1;
        }
        let role = if vcpu { "vcpu" } else { "other" };
        for (label, count) in folded { writeln!(stack_out, "tid:{};{label} {count}", data.tid)?; }
        let user = data.last.user.saturating_sub(data.first.user) as f64 / 1e7;
        let kernel = data.last.kernel.saturating_sub(data.first.kernel) as f64 / 1e7;
        let name = tsv(&data.thread.name);
        let start_label = start_module.map_or_else(String::new, |m| m.label(data.thread.start));
        let failed = data.attempts - data.samples;
        let hz = pct(data.samples, elapsed);
        let mean_us = pct(data.capture_ns, data.samples as f64 * 1000.0);
        let max_us = data.max_capture_ns as f64 / 1000.0;
        writeln!(thread_out, "{}\t{role}\t{name}\t{:#x}\t{start_label}\t{user:.6}\t{kernel:.6}\t{}\t{failed}\t{hz:.1}\t{stack_count}\t{with_caller}\t{mean_us:.3}\t{max_us:.3}", data.tid, data.thread.start, data.samples)?;
        if data.samples != 0 && (user + kernel >= 0.05 || role == "vcpu") {
            println!("tid {:6} {role:5} {name:20} CPU {:6.3}s (kernel {kernel:.3}s), {hz:.0} Hz, {failed} failed, callers {with_caller}/{stack_count}, entry {start_label}", data.tid, user + kernel);
        }
        let mut leaves: Vec<_> = buckets.into_iter().collect();
        leaves.sort_unstable_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        for ((kind, module, symbol), count) in leaves {
            writeln!(flat_out, "{}\t{kind}\t{module}\t{}\t{count}\t{:.5}", data.tid, tsv(&symbol), pct(count, data.samples as f64 / 100.0))?;
        }
    }
    for writer in [&mut thread_out, &mut flat_out, &mut maps_out, &mut stack_out] { writer.flush()?; }
    Ok(())
}

fn pct(value: u64, denominator: f64) -> f64 { if denominator > 0.0 { value as f64 / denominator } else { 0.0 } }
fn tsv(value: &str) -> String { value.replace(['\t', '\r', '\n'], " ") }
fn output(path: &Path, suffix: &str) -> io::Result<BufWriter<File>> {
    let mut filename = path.as_os_str().to_owned();
    filename.push(suffix);
    Ok(BufWriter::new(File::create(filename)?))
}

fn main() -> std::process::ExitCode {
    let result = match Config::parse() {
        Ok(Some(config)) => sample(&config).map_err(|e| e.to_string()),
        Ok(None) => { println!("{USAGE}"); return std::process::ExitCode::SUCCESS; }
        Err(e) => Err(format!("{e}\n{USAGE}")),
    };
    if let Err(e) = result { eprintln!("winprof: {e}"); return std::process::ExitCode::FAILURE; }
    std::process::ExitCode::SUCCESS
}
