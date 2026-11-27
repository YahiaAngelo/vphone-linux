//! The host checks a new user needs: the Rio terminal (installed per-user when missing), a Vulkan
//! GPU, free disk space and internet reachability before a phone is created.

use std::env;
use std::ffi::{c_char, c_void};
use std::fs;
use std::io::Read;
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::Duration;

use windows_sys::Win32::Security::Cryptography::{BCRYPT_SHA256_ALG_HANDLE, BCryptHash};
use windows_sys::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;
use windows_sys::Win32::Foundation::FreeLibrary;
use windows_sys::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryW};

use crate::ui::Steps;

/// Rio's official portable build (github.com/raphamorim/rio), pinned by version, size and SHA-256.
pub const RIO_VERSION: &str = "0.5.32";
const RIO_URL: &str = "https://github.com/raphamorim/rio/releases/download/v0.5.32/rio-portable-x86_64.exe";
const RIO_SIZE: u64 = 24_635_904;
const RIO_SHA256: &str = "33210e1a2ddc748f3ff09ddd93cb79744c9fb3094220a8f33833fb38c2cbf616";

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

/// Lower-case hex SHA-256 of a file (Windows' CNG).
pub fn sha256(path: &Path) -> Result<String, String> {
    let mut data = Vec::new();
    fs::File::open(path).and_then(|mut f| f.read_to_end(&mut data)).map_err(|e| format!("{}: {e}", path.display()))?;
    let mut out = [0u8; 32];
    let status = unsafe {
        BCryptHash(BCRYPT_SHA256_ALG_HANDLE, std::ptr::null(), 0, data.as_ptr(), data.len() as u32, out.as_mut_ptr(), 32)
    };
    if status != 0 {
        return Err(format!("BCryptHash failed: 0x{status:08x}"));
    }
    Ok(out.iter().map(|b| format!("{b:02x}")).collect())
}

/// Downloads Rio's portable rio.exe into `folder` with the system curl.exe (resuming a partial
/// download), checks its size and SHA-256, and returns its path. Needs no administrator rights.
pub fn install_rio(folder: &Path, steps: &mut Steps) -> Result<PathBuf, String> {
    let exe = folder.join("rio.exe");
    let part = folder.join("rio.exe.part");
    fs::create_dir_all(folder).map_err(|e| format!("{}: {e}", folder.display()))?;
    let system = env::var_os("SystemRoot").map(PathBuf::from).unwrap_or_else(|| r"C:\Windows".into());
    let curl = system.join(r"System32\curl.exe");
    if !curl.is_file() {
        return Err("Windows' curl.exe is missing".into());
    }
    let size = |p: &Path| fs::metadata(p).map(|m| m.len()).unwrap_or(0);
    if size(&part) > RIO_SIZE {
        let _ = fs::remove_file(&part);
    }
    if size(&part) < RIO_SIZE {
        let mut child = Command::new(&curl)
            .args(["--fail", "--location", "--silent", "--show-error", "--retry", "2", "--connect-timeout", "10"])
            .args(["--continue-at", "-", "--output"])
            .arg(&part)
            .arg(RIO_URL)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| format!("curl.exe: {e}"))?;
        let status = loop {
            if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                break status;
            }
            steps.detail(format!("{:.1} of {:.1} MB", size(&part) as f64 / 1e6, RIO_SIZE as f64 / 1e6));
            steps.tick();
            thread::sleep(Duration::from_millis(100));
        };
        if !status.success() {
            let mut err = String::new();
            let _ = child.stderr.take().map(|mut s| s.read_to_string(&mut err));
            return Err(err.lines().last().map_or_else(|| format!("curl.exe {status}"), |l| l.trim().to_string()));
        }
    }
    if size(&part) != RIO_SIZE {
        let _ = fs::remove_file(&part);
        return Err(format!("the download has {} bytes, not {RIO_SIZE}", size(&part)));
    }
    steps.detail("checking its SHA-256");
    let digest = sha256(&part)?;
    if digest != RIO_SHA256 {
        let _ = fs::remove_file(&part);
        return Err(format!("the download's SHA-256 {digest} is not the pinned {RIO_SHA256}"));
    }
    fs::rename(&part, &exe).map_err(|e| format!("{}: {e}", exe.display()))?;
    Ok(exe)
}

#[repr(C)]
struct ApplicationInfo {
    s_type: u32,
    next: *const c_void,
    application_name: *const c_char,
    application_version: u32,
    engine_name: *const c_char,
    engine_version: u32,
    api_version: u32,
}

#[repr(C)]
struct InstanceCreateInfo {
    s_type: u32,
    next: *const c_void,
    flags: u32,
    application_info: *const ApplicationInfo,
    layer_count: u32,
    layers: *const *const c_char,
    extension_count: u32,
    extensions: *const *const c_char,
}

type CreateInstance = unsafe extern "system" fn(*const InstanceCreateInfo, *const c_void, *mut *mut c_void) -> i32;
type EnumerateDevices = unsafe extern "system" fn(*mut c_void, *mut u32, *mut *mut c_void) -> i32;
type DeviceProperties = unsafe extern "system" fn(*mut c_void, *mut u8);
type DestroyInstance = unsafe extern "system" fn(*mut c_void, *const c_void);

/// The best Vulkan GPU (discrete over integrated; software renderers do not count), as
/// "NAME · Vulkan X.Y.Z", by asking the installed Vulkan loader (vulkan-1.dll) directly.
pub fn vulkan() -> Result<String, String> {
    const NO_VULKAN: &str = "Warwin needs a graphics card with Vulkan, and this PC has no Vulkan driver \
        (vulkan-1.dll). Install the latest driver from NVIDIA, AMD or Intel, then open Warwin again.";
    let library = unsafe { LoadLibraryW(wide("vulkan-1.dll").as_ptr()) };
    if library.is_null() {
        return Err(NO_VULKAN.into());
    }
    let symbol = |name: &[u8]| unsafe { GetProcAddress(library, name.as_ptr()) };
    let result = (|| {
        let (Some(create), Some(enumerate), Some(properties), Some(destroy)) = (
            symbol(b"vkCreateInstance\0"),
            symbol(b"vkEnumeratePhysicalDevices\0"),
            symbol(b"vkGetPhysicalDeviceProperties\0"),
            symbol(b"vkDestroyInstance\0"),
        ) else {
            return Err(NO_VULKAN.to_string());
        };
        let (create, enumerate, properties, destroy): (CreateInstance, EnumerateDevices, DeviceProperties, DestroyInstance) = unsafe {
            (std::mem::transmute(create), std::mem::transmute(enumerate), std::mem::transmute(properties), std::mem::transmute(destroy))
        };
        let app = ApplicationInfo {
            s_type: 0,
            next: std::ptr::null(),
            application_name: c"Warwin".as_ptr(),
            application_version: 0,
            engine_name: std::ptr::null(),
            engine_version: 0,
            api_version: 1 << 22 | 1 << 12, // 1.1
        };
        let info = InstanceCreateInfo {
            s_type: 1,
            next: std::ptr::null(),
            flags: 0,
            application_info: &app,
            layer_count: 0,
            layers: std::ptr::null(),
            extension_count: 0,
            extensions: std::ptr::null(),
        };
        let mut instance = std::ptr::null_mut();
        let code = unsafe { create(&info, std::ptr::null(), &mut instance) };
        if code != 0 {
            return Err(format!(
                "Warwin needs a graphics card with Vulkan, and the Vulkan driver did not start (error {code}). \
                 Install the latest driver from NVIDIA, AMD or Intel, then open Warwin again."
            ));
        }
        let mut count = 0u32;
        unsafe { enumerate(instance, &mut count, std::ptr::null_mut()) };
        let mut devices = vec![std::ptr::null_mut(); count as usize];
        unsafe { enumerate(instance, &mut count, devices.as_mut_ptr()) };
        devices.truncate(count as usize);
        // VkPhysicalDeviceProperties: apiVersion at 0, deviceType at 16, deviceName[256] at 20.
        let mut best: Option<(u32, u32, String)> = None;
        for device in devices {
            let mut props = [0u64; 128];
            unsafe { properties(device, props.as_mut_ptr().cast()) };
            let bytes: &[u8] = unsafe { std::slice::from_raw_parts(props.as_ptr().cast(), 1024) };
            let word = |at: usize| u32::from_le_bytes(bytes[at..at + 4].try_into().unwrap());
            let name = &bytes[20..276];
            let name = String::from_utf8_lossy(&name[..name.iter().position(|&b| b == 0).unwrap_or(256)]).into_owned();
            // 2 discrete, 1 integrated, 3 virtual; 4 (CPU) is a software renderer.
            let rank = match word(16) {
                2 => 3,
                1 => 2,
                3 => 1,
                _ => continue,
            };
            if best.as_ref().is_none_or(|(r, _, _)| rank > *r) {
                best = Some((rank, word(0), name));
            }
        }
        unsafe { destroy(instance, std::ptr::null()) };
        match best {
            Some((_, api, name)) => Ok(format!("{name} · Vulkan {}.{}.{}", api >> 22 & 0x7f, api >> 12 & 0x3ff, api & 0xfff)),
            None => Err("Warwin needs a graphics card with Vulkan, and Vulkan found no GPU (only software \
                rendering). Install the latest driver from NVIDIA, AMD or Intel, then open Warwin again."
                .into()),
        }
    })();
    unsafe { FreeLibrary(library) };
    result
}

/// Bytes free for this user on the drive holding `path` (or its nearest existing parent).
pub fn free_bytes(path: &Path) -> Option<u64> {
    let existing = path.ancestors().find(|p| p.exists())?;
    let mut free = 0u64;
    let ok = unsafe {
        GetDiskFreeSpaceExW(wide(&existing.to_string_lossy()).as_ptr(), &mut free, std::ptr::null_mut(), std::ptr::null_mut())
    };
    (ok != 0).then_some(free)
}

/// Whether a TCP connection to host:443 opens within 5 s.
pub fn reachable(host: &str) -> bool {
    (host, 443)
        .to_socket_addrs()
        .map(|addrs| addrs.into_iter().any(|a| TcpStream::connect_timeout(&a, Duration::from_secs(5)).is_ok()))
        .unwrap_or(false)
}

/// Total size of the files directly in `dir` (the downloads already there).
pub fn folder_bytes(dir: &Path) -> u64 {
    fs::read_dir(dir)
        .map(|entries| entries.flatten().filter_map(|e| e.metadata().ok()).filter(|m| m.is_file()).map(|m| m.len()).sum())
        .unwrap_or(0)
}
