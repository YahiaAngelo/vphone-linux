//! Windows x64 ABI bindings and sampling. No debug attach or target writes.
use std::{
    ffi::c_void, io, mem::size_of, os::windows::ffi::OsStringExt, path::PathBuf,
    ptr::{null, null_mut}, sync::atomic::{AtomicBool, Ordering}, time::{Duration, Instant},
};

pub type RawHandle = *mut c_void;
const INVALID: RawHandle = usize::MAX as RawHandle;
const PROCESS_RIGHTS: u32 = 0x0400 | 0x0010; // QUERY_INFORMATION | VM_READ
const THREAD_RIGHTS: u32 = 0x0040 | 0x0002 | 0x0008; // QUERY_INFORMATION | SUSPEND_RESUME | GET_CONTEXT
const ERROR_NO_MORE_FILES: i32 = 18;
const INFINITE: u32 = u32::MAX;
pub const AMD64: u32 = 0x8664;
pub static STOP: AtomicBool = AtomicBool::new(false);

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct FileTime { low: u32, high: u32 }
impl FileTime {
    fn as_u64(self) -> u64 { (u64::from(self.high) << 32) | u64::from(self.low) }
}

#[repr(C)]
struct ThreadEntry { size: u32, usage: u32, tid: u32, owner: u32, priority: i32, delta: i32, flags: u32 }
#[repr(C)]
struct ModuleEntry {
    size: u32, module_id: u32, pid: u32, global_usage: u32, process_usage: u32,
    base: *mut u8, image_size: u32, module: RawHandle, name: [u16; 256], path: [u16; 260],
}
#[repr(C)]
#[derive(Default)]
struct MemoryInfo {
    base: usize, allocation_base: usize, allocation_protect: u32, partition_id: u16,
    size: usize, state: u32, protect: u32, kind: u32,
}
#[repr(C)]
#[derive(Default)]
struct ProcessMemory {
    size: u32, faults: u32, peak_working_set: usize, working_set: usize,
    peak_paged_pool: usize, paged_pool: usize, peak_nonpaged_pool: usize, nonpaged_pool: usize,
    pagefile: usize, peak_pagefile: usize,
}

#[repr(C, align(16))]
#[derive(Clone, Copy)]
pub struct Context {
    home: [u64; 6], flags: u32, mxcsr: u32, segments: [u16; 6], eflags: u32,
    debug: [u64; 6], rax: u64, rcx: u64, rdx: u64, rbx: u64,
    pub rsp: u64, pub rbp: u64,
    rsi: u64, rdi: u64, r8: u64, r9: u64, r10: u64, r11: u64,
    r12: u64, r13: u64, r14: u64, r15: u64,
    pub rip: u64,
    extended: [u64; 122],
}
const _: () = assert!(size_of::<Context>() == 1232 && std::mem::offset_of!(Context, rip) == 248);
impl Context {
    pub fn new() -> Self { unsafe { std::mem::zeroed() } }
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn OpenProcess(access: u32, inherit: i32, pid: u32) -> RawHandle;
    fn OpenThread(access: u32, inherit: i32, tid: u32) -> RawHandle;
    fn CloseHandle(handle: RawHandle) -> i32;
    fn GetCurrentProcessId() -> u32;
    fn GetProcessIdOfThread(thread: RawHandle) -> u32;
    fn CreateToolhelp32Snapshot(flags: u32, pid: u32) -> RawHandle;
    fn Thread32First(snapshot: RawHandle, info: *mut ThreadEntry) -> i32;
    fn Thread32Next(snapshot: RawHandle, info: *mut ThreadEntry) -> i32;
    fn Module32FirstW(snapshot: RawHandle, info: *mut ModuleEntry) -> i32;
    fn Module32NextW(snapshot: RawHandle, info: *mut ModuleEntry) -> i32;
    fn QueryFullProcessImageNameW(process: RawHandle, flags: u32, name: *mut u16, len: *mut u32) -> i32;
    fn IsWow64Process2(process: RawHandle, process_machine: *mut u16, native_machine: *mut u16) -> i32;
    fn GetProcessTimes(process: RawHandle, create: *mut FileTime, exit: *mut FileTime, kernel: *mut FileTime, user: *mut FileTime) -> i32;
    fn GetThreadTimes(thread: RawHandle, create: *mut FileTime, exit: *mut FileTime, kernel: *mut FileTime, user: *mut FileTime) -> i32;
    fn K32GetProcessMemoryInfo(process: RawHandle, info: *mut ProcessMemory, size: u32) -> i32;
    fn GetSystemTimePreciseAsFileTime(time: *mut FileTime);
    fn GetThreadDescription(thread: RawHandle, description: *mut *mut u16) -> i32;
    fn LocalFree(memory: *mut c_void) -> *mut c_void;
    fn VirtualQueryEx(process: RawHandle, address: usize, info: *mut MemoryInfo, size: usize) -> usize;
    fn ReadProcessMemory(process: RawHandle, address: u64, buffer: *mut u8, size: usize, read: *mut usize) -> i32;
    fn SuspendThread(thread: RawHandle) -> u32;
    fn ResumeThread(thread: RawHandle) -> u32;
    fn GetThreadContext(thread: RawHandle, context: *mut Context) -> i32;
    fn SetConsoleCtrlHandler(handler: extern "system" fn(u32) -> i32, add: i32) -> i32;
    fn CreateWaitableTimerExW(attributes: *const c_void, name: *const u16, flags: u32, access: u32) -> RawHandle;
    fn SetWaitableTimer(timer: RawHandle, due: *const i64, period: i32, completion: *const c_void, arg: *const c_void, resume: i32) -> i32;
    fn WaitForSingleObject(object: RawHandle, milliseconds: u32) -> u32;
}
#[link(name = "ntdll")]
unsafe extern "system" {
    fn NtQueryInformationThread(thread: RawHandle, info_class: u32, info: *mut c_void, len: u32, returned: *mut u32) -> i32;
}

pub struct Handle(RawHandle);
// Kernel handles belong to the process, not the thread that opened them.
// Ownership still closes each handle exactly once, after all borrows finish.
unsafe impl Send for Handle {}
unsafe impl Sync for Handle {}
impl Handle {
    fn new(raw: RawHandle) -> io::Result<Self> {
        if raw.is_null() || raw == INVALID { Err(io::Error::last_os_error()) } else { Ok(Self(raw)) }
    }
    pub fn raw(&self) -> RawHandle { self.0 }
    fn snapshot(flags: u32, pid: u32) -> io::Result<Self> {
        // Toolhelp can race the loader (ERROR_BAD_LENGTH).
        for _ in 0..4 {
            match Self::new(unsafe { CreateToolhelp32Snapshot(flags, pid) }) {
                Err(e) if e.raw_os_error() == Some(24) => continue,
                result => return result,
            }
        }
        Err(io::Error::from_raw_os_error(24))
    }
}
impl Drop for Handle { fn drop(&mut self) { unsafe { CloseHandle(self.0); } } }

#[derive(Clone, Copy, Default)]
pub struct Times { pub create: u64, pub exit: u64, pub kernel: u64, pub user: u64 }
impl Times {
    pub fn total(self) -> u64 { self.kernel + self.user }
}
fn times(handle: RawHandle, thread: bool) -> io::Result<Times> {
    let [mut create, mut exit, mut kernel, mut user] = [FileTime::default(); 4];
    let query = if thread { GetThreadTimes } else { GetProcessTimes };
    if unsafe { query(handle, &mut create, &mut exit, &mut kernel, &mut user) } == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(Times { create: create.as_u64(), exit: exit.as_u64(), kernel: kernel.as_u64(), user: user.as_u64() })
}
pub fn self_times() -> io::Result<Times> { times(INVALID, false) } // GetCurrentProcess pseudo-handle
pub fn timestamp() -> u64 {
    let mut time = FileTime::default();
    unsafe { GetSystemTimePreciseAsFileTime(&mut time); }
    time.as_u64()
}

pub struct Process(pub Handle);
impl Process {
    pub fn open(pid: u32) -> io::Result<Self> {
        if pid == unsafe { GetCurrentProcessId() } {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "cannot sample winprof itself"));
        }
        let handle = Handle::new(unsafe { OpenProcess(PROCESS_RIGHTS, 0, pid) })?;
        let (mut machine, mut native) = (0, 0);
        if unsafe { IsWow64Process2(handle.0, &mut machine, &mut native) } == 0 {
            return Err(io::Error::last_os_error());
        }
        if machine != 0 || native != AMD64 as u16 {
            return Err(io::Error::new(io::ErrorKind::Unsupported, "target must be native x64"));
        }
        Ok(Self(handle))
    }
    pub fn image(&self) -> io::Result<PathBuf> {
        let mut path = vec![0; 32768];
        let mut len = path.len() as u32;
        if unsafe { QueryFullProcessImageNameW(self.0.0, 0, path.as_mut_ptr(), &mut len) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(std::ffi::OsString::from_wide(&path[..len as usize]).into())
    }
    pub fn times(&self) -> io::Result<Times> { times(self.0.raw(), false) }
    pub fn faults(&self) -> Option<u32> {
        let size = size_of::<ProcessMemory>() as u32;
        let mut info = ProcessMemory { size, ..ProcessMemory::default() };
        (unsafe { K32GetProcessMemoryInfo(self.0.0, &mut info, size) } != 0).then_some(info.faults)
    }
    pub fn exec_private(&self) -> io::Result<Vec<Region>> {
        let mut addr = 0;
        let mut regions = Vec::new();
        loop {
            let mut info = MemoryInfo::default();
            if unsafe { VirtualQueryEx(self.0.0, addr, &mut info, size_of::<MemoryInfo>()) } == 0 {
                let e = io::Error::last_os_error();
                if addr != 0 && e.raw_os_error() == Some(87) { break; }
                return Err(e);
            }
            let Some(end) = info.base.checked_add(info.size).filter(|&end| end > addr) else { break; };
            if info.state == 0x1000 && info.kind == 0x20000 && info.protect & 0xf0 != 0 && info.protect & 0x100 == 0 {
                regions.push(Region { base: info.base as u64, end: end as u64, allocation: info.allocation_base as u64, protect: info.protect });
            }
            addr = end;
        }
        Ok(regions)
    }
}

#[derive(Clone, Copy)]
pub struct Region { pub base: u64, pub end: u64, pub allocation: u64, pub protect: u32 }

pub struct Image { pub base: u64, pub end: u64, pub name: String, pub path: PathBuf }
fn wide_slice(chars: &[u16]) -> &[u16] { &chars[..chars.iter().position(|&c| c == 0).unwrap_or(chars.len())] }
pub fn images(pid: u32) -> io::Result<Vec<Image>> {
    let snapshot = Handle::snapshot(0x8, pid)?;
    let mut info: ModuleEntry = unsafe { std::mem::zeroed() };
    info.size = size_of::<ModuleEntry>() as u32;
    let mut ok = unsafe { Module32FirstW(snapshot.0, &mut info) };
    let mut images = Vec::new();
    while ok != 0 {
        let base = info.base as u64;
        images.push(Image {
            base, end: base + u64::from(info.image_size),
            name: String::from_utf16_lossy(wide_slice(&info.name)).to_ascii_lowercase(),
            path: std::ffi::OsString::from_wide(wide_slice(&info.path)).into(),
        });
        ok = unsafe { Module32NextW(snapshot.0, &mut info) };
    }
    let e = io::Error::last_os_error();
    if images.is_empty() || e.raw_os_error() != Some(ERROR_NO_MORE_FILES) { return Err(e); }
    images.sort_unstable_by_key(|image| image.base);
    Ok(images)
}

pub fn thread_ids(pid: u32) -> io::Result<Vec<u32>> {
    let snapshot = Handle::snapshot(0x4, 0)?;
    let mut info: ThreadEntry = unsafe { std::mem::zeroed() };
    let size = size_of::<ThreadEntry>() as u32;
    info.size = size;
    let mut ok = unsafe { Thread32First(snapshot.0, &mut info) };
    let mut ids = Vec::new();
    while ok != 0 {
        if info.size >= 16 && info.owner == pid { ids.push(info.tid); }
        info.size = size;
        ok = unsafe { Thread32Next(snapshot.0, &mut info) };
    }
    let e = io::Error::last_os_error();
    if e.raw_os_error() != Some(ERROR_NO_MORE_FILES) { return Err(e); }
    Ok(ids)
}

pub struct Thread { pub handle: Handle, pub start: u64, pub name: String }
impl Thread {
    pub fn open(pid: u32, tid: u32) -> io::Result<Self> {
        let handle = Handle::new(unsafe { OpenThread(THREAD_RIGHTS, 0, tid) })?;
        if unsafe { GetProcessIdOfThread(handle.0) } != pid {
            return Err(io::Error::new(io::ErrorKind::NotFound, "thread no longer belongs to target"));
        }
        let mut start = 0u64;
        let status = unsafe { NtQueryInformationThread(handle.0, 9, (&mut start as *mut u64).cast(), 8, null_mut()) };
        let mut text = null_mut();
        let name = if unsafe { GetThreadDescription(handle.0, &mut text) } >= 0 && !text.is_null() {
            let len = (0..).find(|&i| unsafe { *text.add(i) } == 0).unwrap();
            let name = String::from_utf16_lossy(unsafe { std::slice::from_raw_parts(text, len) });
            unsafe { LocalFree(text.cast()); }
            name
        } else { String::new() };
        Ok(Self { handle, start: if status >= 0 { start } else { 0 }, name })
    }
    pub fn times(&self) -> io::Result<Times> { times(self.handle.raw(), true) }
}

pub fn read_remote(process: RawHandle, address: u64, data: &mut [u8]) -> usize {
    let mut count = 0;
    unsafe { ReadProcessMemory(process, address, data.as_mut_ptr(), data.len(), &mut count); }
    count
}

pub struct Suspended<'a>(&'a Handle, bool, bool);
impl<'a> Suspended<'a> {
    pub fn new(thread: &'a Handle) -> io::Result<Self> {
        let prior = unsafe { SuspendThread(thread.0) };
        if prior == u32::MAX { return Err(io::Error::last_os_error()); }
        Ok(Self(thread, prior == 0, true))
    }
    pub fn context(&self, ctx: &mut Context, stacks: bool) -> bool {
        if !self.1 { return false; } // another debugger already owns a suspend count
        ctx.flags = if stacks { 0x0010_0003 } else { 0x0010_0001 }; // CONTROL, plus INTEGER for unwind
        unsafe { GetThreadContext(self.0.0, ctx) != 0 }
    }
    pub fn resume(mut self) -> io::Result<()> {
        if unsafe { ResumeThread(self.0.0) } == u32::MAX { return Err(io::Error::last_os_error()); }
        self.2 = false;
        Ok(())
    }
}
impl Drop for Suspended<'_> {
    fn drop(&mut self) { if self.2 { unsafe { ResumeThread(self.0.0); } } }
}

extern "system" fn on_cancel(event: u32) -> i32 {
    if event > 1 { return 0; }
    STOP.store(true, Ordering::Relaxed);
    1
}
pub fn handle_cancel() -> io::Result<()> {
    if unsafe { SetConsoleCtrlHandler(on_cancel, 1) } == 0 { Err(io::Error::last_os_error()) } else { Ok(()) }
}

pub struct Timer(Handle);
impl Timer {
    pub fn new() -> io::Result<Self> {
        Handle::new(unsafe { CreateWaitableTimerExW(null(), null(), 0x2, 0x0010_0002) }).map(Self)
    }
    pub fn until(&self, deadline: Instant) -> io::Result<()> {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining < Duration::from_micros(20) { return Ok(()); }
        let due = -i64::try_from(remaining.as_nanos().div_ceil(100)).unwrap_or(i64::MAX);
        if unsafe { SetWaitableTimer(self.0.0, &due, 0, null(), null(), 0) } == 0
            || unsafe { WaitForSingleObject(self.0.0, INFINITE) } != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
}
