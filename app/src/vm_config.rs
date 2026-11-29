//! Windows normal-boot QEMU command and environment (the same contract as tools/run-warwin.py).

use std::{env, fs, io};
use std::io::{Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use windows_sys::Win32::Security::Cryptography::{BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG};

pub fn resolve(path: &Path) -> io::Result<PathBuf> {
    // QEMU and the Python tools use ordinary DOS/UNC paths. In particular the verbatim
    // prefix must not consume bytes in the AF_UNIX sun_path field.
    let full = path.canonicalize()?;
    let s = full.to_str().ok_or_else(|| io::Error::other("path is not UTF-8"))?;
    Ok(if let Some(unc) = s.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{unc}"))
    } else {
        PathBuf::from(s.strip_prefix(r"\\?\").unwrap_or(s))
    })
}

pub fn random<const N: usize>() -> io::Result<[u8; N]> {
    let mut bytes = [0; N];
    let status = unsafe { BCryptGenRandom(std::ptr::null_mut(), bytes.as_mut_ptr(), N as u32, BCRYPT_USE_SYSTEM_PREFERRED_RNG) };
    if status != 0 {
        return Err(io::Error::other(format!("BCryptGenRandom: {status:#x}")));
    }
    Ok(bytes)
}

pub fn nonce() -> io::Result<String> {
    use std::fmt::Write as _;
    let mut s = String::with_capacity(32);
    for b in random::<16>()? {
        write!(s, "{b:02x}").unwrap();
    }
    Ok(s)
}

pub fn cid(vm: &Path) -> io::Result<u32> {
    match fs::read_to_string(vm.join("cid")) {
        Ok(s) => s.trim().parse().ok().filter(|n| (3..u32::MAX).contains(n))
            .ok_or_else(|| io::Error::other("vsock CID must be between 3 and 4294967294")),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(3),
        Err(e) => Err(e),
    }
}

pub fn dimensions(path: &Path) -> io::Result<(u32, u32)> {
    let text = fs::read_to_string(path)?;
    text.trim().split_once('x').and_then(|(w, h)| {
        let part = |s: &str| {
            (!s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit())).then(|| s.parse().ok()).flatten()
        };
        Some((part(w)?, part(h)?))
    }).ok_or_else(|| io::Error::other(format!("{} must contain WIDTHxHEIGHT", path.display())))
}

pub fn network_enabled(config: &plist::Value) -> bool {
    config.as_dictionary().and_then(|c| c.get("networkConfig")).and_then(plist::Value::as_dictionary)
        .and_then(|c| c.get("mode")).and_then(plist::Value::as_string) != Some("off")
}

/// WARWIN_HOST_AUDIO, the guest speaker on Windows (as tools/run-warwin.py's host_audio): unset or
/// 0 adds no sound device; 1 or wasapi plays through WASAPI to the default output device; dsound
/// uses QEMU's DirectSound backend. One output stream only, so the host microphone stays closed.
pub fn host_audio(value: Option<&str>) -> io::Result<Option<&'static str>> {
    match value {
        None | Some("") | Some("0") => Ok(None),
        Some("1") | Some("wasapi") => Ok(Some("wasapi,id=warwin-audio")),
        Some("dsound") => Ok(Some("dsound,id=warwin-audio")),
        Some(other) => Err(io::Error::other(format!("WARWIN_HOST_AUDIO must be 0, 1, wasapi or dsound, not {other:?}"))),
    }
}

fn bundle_file<'a>(vm: &Path, value: Option<&'a plist::Value>, key: &str) -> io::Result<&'a str> {
    let name = value.and_then(plist::Value::as_string).filter(|s| !s.is_empty() &&
        s.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c)))
        .ok_or_else(|| io::Error::other(format!("invalid bundle filename: {key}")))?;
    let path = vm.join(name);
    if !path.is_file() || resolve(&path)?.parent() != Some(vm) {
        return Err(io::Error::other(format!("missing local bundle file: {}", path.display())));
    }
    Ok(name)
}

fn save_mac(vm: &Path, config: &mut plist::Value, binary: bool) -> io::Result<String> {
    let [a, b, c, d, e, f] = random()?;
    let a = (a & 0xfe) | 2;
    let mac = format!("{a:02x}:{b:02x}:{c:02x}:{d:02x}:{e:02x}:{f:02x}");
    let root = config.as_dictionary_mut().unwrap();
    if !root.contains_key("networkConfig") {
        let mut network = plist::Dictionary::new();
        network.insert("mode".into(), "nat".into());
        root.insert("networkConfig".into(), plist::Value::Dictionary(network));
    }
    root.get_mut("networkConfig").and_then(plist::Value::as_dictionary_mut)
        .ok_or_else(|| io::Error::other("invalid networkConfig"))?.insert("macAddress".into(), mac.clone().into());
    let file = vm.join("config.plist");
    let tmp = vm.join("config.plist.tmp");
    if binary { config.to_file_binary(&tmp) } else { config.to_file_xml(&tmp) }.map_err(io::Error::other)?;
    fs::rename(tmp, file)?;
    Ok(mac)
}

pub fn qemu(launch: &crate::vm::Launch, run: &Path, qmp: u16) -> io::Result<(Command, u64)> {
    let vm = &launch.vm;
    let raw = fs::read(vm.join("config.plist"))?;
    let mut config = plist::Value::from_reader(io::Cursor::new(&raw)).map_err(io::Error::other)?;
    let root = config.as_dictionary().ok_or_else(|| io::Error::other("invalid config.plist"))?;
    let string = |key| root.get(key).and_then(plist::Value::as_string);
    if string("platformType") != Some("vresearch101") {
        return Err(io::Error::other("config.plist is not a vresearch101 bundle"));
    }
    let ecid = u64::from_str_radix(fs::read_to_string(vm.join("ecid"))?.trim().trim_start_matches("0x"), 16)
        .map_err(io::Error::other)?;
    let id = root.get("machineIdentifier").and_then(plist::Value::as_data)
        .ok_or_else(|| io::Error::other("invalid machineIdentifier"))?;
    let id = plist::Value::from_reader(io::Cursor::new(id)).map_err(io::Error::other)?;
    if ecid == 0 || id.as_dictionary().and_then(|dict| dict.get("ECID")).and_then(plist::Value::as_unsigned_integer) != Some(ecid) {
        return Err(io::Error::other("ecid does not match the VM's machineIdentifier"));
    }
    let disk = bundle_file(vm, root.get("diskImage"), "diskImage")?;
    let nvram = bundle_file(vm, root.get("nvramStorage"), "nvramStorage")?;
    let sep = bundle_file(vm, root.get("sepStorage"), "sepStorage")?;
    let roms = root.get("romImages").and_then(plist::Value::as_dictionary)
        .ok_or_else(|| io::Error::other("missing romImages"))?;
    let avp = bundle_file(vm, roms.get("avpBooter"), "avpBooter")?;
    let sep_rom = bundle_file(vm, roms.get("avpSEPBooter"), "avpSEPBooter")?;
    if vm.join("Disk.qcow2").exists() {
        return Err(io::Error::other("the Windows launcher accepts raw bundles, not a Disk.qcow2 overlay"));
    }
    let cpus = root.get("cpuCount").and_then(plist::Value::as_unsigned_integer).filter(|n| (1..u64::MAX).contains(n));
    let memory = root.get("memorySize").and_then(plist::Value::as_unsigned_integer).filter(|n| *n != 0 && n % (1 << 20) == 0);
    let (Some(cpus), Some(memory)) = (cpus, memory) else {
        return Err(io::Error::other("config.plist requires positive cpuCount and memorySize in whole MiB"));
    };
    let memory = format!("{}M", memory >> 20);
    let (w, h) = dimensions(&vm.join("gfx-res"))?;
    let network = network_enabled(&config);
    let audio = host_audio(env::var("WARWIN_HOST_AUDIO").ok().as_deref())?;
    let mut machine = format!("vresearch101,ecid=0x{ecid:x},sep-rom={sep_rom},gfx-device=apple-gfx-mmio,gfx-modes={w}x{h}@60,memory-backend=shared");
    if network || audio.is_some() { machine.push_str(",msi-base-spi=48"); }
    let tb_size = env::var("TB_SIZE").unwrap_or_else(|_| "2048".into());
    let mut cmd = Command::new(&launch.qemu);
    cmd.current_dir(vm).args([
        "-machine", &machine, "-accel", &format!("tcg,tb-size={tb_size}"),
        "-smp", &format!("{cpus},maxcpus={}", cpus + 1), "-m", &memory,
        "-nodefaults", "-display", "none", "-monitor", "none", "-serial", "stdio", "-bios", avp,
        "-object", &format!("memory-backend-ram,id=shared,size={memory},share=on"),
        "-device", "qemu-xhci,id=input", "-device", "usb-kbd,bus=input.0,port=1",
        "-device", "usb-hub,bus=input.0,port=2,nonremovable=1", "-device", "usb-touchscreen,bus=input.0,port=2.1",
        "-drive", &format!("file={nvram},if=pflash,format=raw,offset=16384"),
        "-drive", &format!("file={disk},if=pflash,format=raw"),
        "-drive", &format!("file={disk},if=none,id=root-pci,format=raw"),
        "-drive", &format!("file={nvram},if=none,id=aux-pci,format=raw,offset=16384,discard=unmap"),
        "-drive", &format!("file={sep},if=none,id=sep-storage,format=raw"),
    ]);
    let nvram = vm.join(nvram);
    if network {
        let mac = config.as_dictionary().and_then(|c| c.get("networkConfig")).and_then(plist::Value::as_dictionary)
            .and_then(|c| c.get("macAddress")).and_then(plist::Value::as_string).filter(|s| !s.is_empty());
        let device = if let Some(mac) = mac { format!("vresearch-virtio-net-pci,netdev=net0,mac={mac}") }
        else { format!("vresearch-virtio-net-pci,netdev=net0,mac={}", save_mac(vm, &mut config, raw.starts_with(b"bplist"))?) };
        cmd.args(["-netdev", "user,id=net0", "-device", &device]);
    }
    cmd.args(["-qmp", &format!("tcp:127.0.0.1:{qmp},server=on,wait=off"), "-device",
        &format!("virtio-vsock-uds-pci,guest-cid={},uds-path={}", launch.cid, launch.vsock_uds.to_string_lossy().replace(',', ",,")),
        "-name", &launch.name]);
    if env::var("WARWIN_HOST_BATTERY").as_deref() == Ok("1") {
        cmd.args(["-device", "vresearch-battery-pci"]);
    }
    if let Some(audio) = audio {
        // The guest's VPhoneVirtIOSound HAL plugin publishes it as the iPhone speaker (tools/run-warwin.py host_audio).
        cmd.args(["-audiodev", audio, "-device", "virtio-sound-pci,audiodev=warwin-audio,streams=1"]);
    }
    prepare_nvram(&nvram)?;

    // QEMU's -display none disables its own UI, not the renderer's SDL window.
    cmd.env("REIMS_VGPU_WINDOW", if launch.headless { "0" } else { "1" });
    if let Some(token) = crate::window_actions::token(&launch.name).filter(|_| !launch.headless) {
        cmd.env(crate::window_actions::SESSION_ENV, token);
    } else {
        cmd.env_remove(crate::window_actions::SESSION_ENV);
    }

    let default = |cmd: &mut Command, key, value| { if env::var_os(key).is_none() { cmd.env(key, value); } };
    for (k, v) in [
        ("REIMS_VGPU_WINDOW_TITLE", "Warwin for Windows"), ("REIMS_VGPU_SIM_TITLE_HINT", "0"),
        ("VPHONE_XHCI_NONREMOVABLE", "0x1fe"), ("VPHONE_KBD_FAST_POLL", "1"), ("VPHONE_TOUCH_PRESERVE_EDGES", "1"),
        ("VPHONE_TARGET_PAGE_BITS", "14"),
        ("VPHONE_TLB_RANGE_PAGES", "1"),
        ("VPHONE_XPAGE_LINKS", "1"), ("VPHONE_RET_PREFETCH", "2"), ("QEMU_TLB_UNSYNCED", "2"),
        ("REIMS_VGPU_LOW_LATENCY_BOOST", "1"), ("REIMS_VGPU_STATS", "1"),
        // Windows TCG (see tools/run-warwin.py qemu_env): BQL-free exceptions/ERET, lazy cross-vCPU work.
        ("VPHONE_EXC_NOBQL", "1"), ("VPHONE_LAZY_WORK", "128"), ("VPHONE_WORK_IN_LOOP", "1"),
    ] { default(&mut cmd, k, v); }
    if launch.icon.is_file() && env::var_os("REIMS_VGPU_WINDOW_ICON").is_none() {
        cmd.env("REIMS_VGPU_WINDOW_ICON", &launch.icon);
    }
    let cache = env::var_os("WARWIN_CACHE").filter(|s| !s.is_empty()).map(PathBuf::from).unwrap_or_else(|| launch.cache.clone());
    fs::create_dir_all(&cache)?;
    cmd.env("HOME", resolve(&cache)?);
    let w3 = dimensions(&vm.join("gfx-res.3x")).map_or(1290, |(w, _)| w);
    if u64::from(w) * 2 >= u64::from(w3) { default(&mut cmd, "REIMS_VGPU_EXACT", "host_page_textures"); }
    if env::var_os("REIMS_VGPU_CENSUS_DIR").is_none() {
        let census = vm.join(".windows-census");
        fs::create_dir_all(&census)?;
        cmd.env("REIMS_VGPU_CENSUS_DIR", census);
    }
    if env::var("VPHONE_USB_TRACE").as_deref() == Ok("1") && env::var_os("VPHONE_USB_TRACE_FILE").is_none() {
        cmd.env("VPHONE_USB_TRACE_FILE", run.join("usb-trace.jsonl"));
    }
    let old_path = env::var_os("PATH").unwrap_or_default();
    cmd.env("PATH", env::join_paths(std::iter::once(launch.dlls.clone()).chain(env::split_paths(&old_path)))
        .map_err(io::Error::other)?);
    Ok((cmd, ecid))
}

fn adler32(data: &[u8]) -> u32 {
    let (mut a, mut b) = (1u32, 0u32);
    for chunk in data.chunks(5552) {
        for &x in chunk { a += u32::from(x); b += a; }
        a %= 65521;
        b %= 65521;
    }
    b << 16 | a
}

fn part_name(header: &[u8]) -> &[u8] {
    header[4..16].split(|&b| b == 0).next().unwrap()
}

/// Normal mode's `nvram-autoboot.py --auto-boot true`: validate banks before editing,
/// drop restore boot-args and rewrite only the partitions whose environment changed.
fn prepare_nvram(path: &Path) -> io::Result<()> {
    const BANK_SIZES: [usize; 5] = [0x80000, 0x100000, 0x40000, 0x10000, 0x2000];
    let mut data = fs::read(path)?;
    let mut last = None;
    let mut patches = Vec::new();
    for base in (0..data.len().saturating_sub(32)).step_by(16) {
        let header = &data[base..base + 32];
        if header[0] != 0x5a || part_name(header) != b"nvram" || last.is_some_and(|p| base - p < 0x2000) { continue; }
        let checksum = header[2..16].iter().fold(header[0], |sum, &b| {
            let (v, carry) = sum.overflowing_add(b);
            v.wrapping_add(u8::from(carry))
        });
        if header[1] != checksum { continue; }
        let adler = u32::from_le_bytes(header[16..20].try_into().unwrap());
        let Some(end) = BANK_SIZES.into_iter().map(|n| base + n)
            .find(|&end| end <= data.len() && adler32(&data[base + 20..end]) == adler) else { continue };
        last = Some(base);
        let mut pos = base + 32;
        while pos + 16 <= end {
            let header = &data[pos..pos + 16];
            if matches!(header[0], 0 | 0x7f) { break; }
            let size = (u16::from_be_bytes([header[2], header[3]]) as usize) * 16;
            if size < 16 { break; }
            if part_name(header) == b"common" {
                let start = pos + 16;
                let end_of_env = (pos + size).min(end);
                let clear = (end_of_env - start).min(0x1000);
                let block = &data[start..end_of_env];
                let mut desired = Vec::with_capacity(clear);
                for entry in block.split_inclusive(|&b| b == 0) {
                    if entry == [0] || entry.last() != Some(&0) { break; }
                    let Some(eq) = entry.iter().position(|&b| b == b'=') else { continue };
                    let name = &entry[..eq];
                    if name.is_empty() || name.starts_with(b"-") || name.contains(&b' ') || name == b"boot-args" { continue; }
                    desired.extend_from_slice(if name == b"auto-boot" { b"auto-boot=true\0" } else { entry });
                    if desired.len() > clear { return Err(io::Error::other("NVRAM environment does not fit")); }
                }
                desired.resize(clear, 0);
                if data[start..start + clear] != desired {
                    data[start..start + clear].copy_from_slice(&desired);
                    let updated = adler32(&data[base + 20..end]).to_le_bytes();
                    data[base + 16..base + 20].copy_from_slice(&updated);
                    patches.push((start, start + clear));
                    patches.push((base + 16, base + 20));
                }
                break;
            }
            pos += size;
        }
    }
    if last.is_none() { return Err(io::Error::other(format!("{}: no NVRAM bank with a valid adler32", path.display()))); }
    if !patches.is_empty() {
        let mut file = fs::OpenOptions::new().write(true).open(path)?;
        for (start, end) in patches {
            file.seek(SeekFrom::Start(start as u64))?;
            file.write_all(&data[start..end])?;
        }
    }
    Ok(())
}
