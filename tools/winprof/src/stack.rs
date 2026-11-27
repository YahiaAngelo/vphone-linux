//! Unwind copies of thread stacks after resuming the target. StackWalk64 sees
//! captured stack bytes and mapped image bytes only, never a running stack.
use crate::{symbols::{Module, module_at}, win::{self, Context, RawHandle}};
use std::{cell::Cell, ffi::c_void, ptr::null_mut};

const STACK_BYTES: usize = 1024;
const MAX_DEPTH: usize = 24;

pub struct Snapshot {
    // Integer and control registers are at the front of the Windows context.
    registers: [u64; 32],
    bytes: [u8; STACK_BYTES],
    len: usize,
}
impl Snapshot {
    pub fn capture(process: RawHandle, ctx: &Context) -> Option<Self> {
        let mut result = Self { registers: [0; 32], bytes: [0; STACK_BYTES], len: 0 };
        result.len = win::read_remote(process, ctx.rsp, &mut result.bytes);
        if result.len < 8 {
            let tail = STACK_BYTES.min(4096 - (ctx.rsp as usize & 4095));
            if tail != STACK_BYTES { result.len = win::read_remote(process, ctx.rsp, &mut result.bytes[..tail]); }
        }
        if result.len < 8 { return None; }
        unsafe { std::ptr::copy_nonoverlapping(ctx as *const Context as *const u64, result.registers.as_mut_ptr(), result.registers.len()); }
        Some(result)
    }
    fn context(&self) -> Context {
        let mut ctx = Context::new();
        unsafe { std::ptr::copy_nonoverlapping(self.registers.as_ptr(), (&mut ctx as *mut Context).cast::<u64>(), self.registers.len()); }
        ctx
    }
}

#[repr(C)]
#[derive(Default)]
struct Address { offset: u64, segment: u16, mode: u32 }
impl Address { fn flat(offset: u64) -> Self { Self { offset, segment: 0, mode: 3 } } }
#[repr(C)]
#[derive(Default)]
struct StackFrame {
    pc: Address, ret: Address, frame: Address, stack: Address, bstore: Address,
    function_entry: usize, params: [u64; 4], far: i32, virtual_: i32, reserved: [u64; 3],
    kdhelp: [u64; 14],
}

type ReadMemory = extern "system" fn(RawHandle, u64, *mut u8, u32, *mut u32) -> i32;
type FunctionTable = extern "system" fn(RawHandle, u64) -> *const c_void;
type ModuleBase = extern "system" fn(RawHandle, u64) -> u64;
#[link(name = "dbghelp")]
unsafe extern "system" {
    fn StackWalk64(machine: u32, process: RawHandle, thread: RawHandle, frame: *mut StackFrame,
        context: *mut Context, read: ReadMemory, function_table: FunctionTable, module_base: ModuleBase,
        translate: Option<extern "system" fn(RawHandle, RawHandle, *mut Address) -> u64>) -> i32;
}

struct Walker<'a> { modules: &'a [Module], stack: &'a [u8], rsp: u64 }
thread_local! { static WALKER: Cell<*const Walker<'static>> = const { Cell::new(std::ptr::null()) }; }
fn with_walker<T>(default: T, f: impl FnOnce(&Walker<'_>) -> T) -> T {
    WALKER.with(|slot| unsafe { slot.get().as_ref().map_or(default, f) })
}
extern "system" fn read(process: RawHandle, address: u64, output: *mut u8, size: u32, bytes_read: *mut u32) -> i32 {
    if output.is_null() { return 0; }
    with_walker(0, |w| {
        let out = unsafe { std::slice::from_raw_parts_mut(output, size as usize) };
        let len = if let Some(src) = address.checked_sub(w.rsp).and_then(|delta| {
            let start = delta as usize;
            w.stack.get(start..start.checked_add(out.len())?)
        }) {
            out.copy_from_slice(src);
            out.len()
        } else if module_at(w.modules, address).is_some_and(|m| address.saturating_add(u64::from(size)) <= m.image.end) {
            win::read_remote(process, address, out)
        } else { 0 };
        if !bytes_read.is_null() { unsafe { *bytes_read = len as u32; } }
        i32::from(len == out.len())
    })
}
extern "system" fn function_table(_: RawHandle, address: u64) -> *const c_void {
    with_walker(std::ptr::null(), |w| module_at(w.modules, address).and_then(|m| m.function(address))
        .map_or(std::ptr::null(), |f| std::ptr::from_ref(f).cast()))
}
extern "system" fn module_base(_: RawHandle, address: u64) -> u64 {
    with_walker(0, |w| module_at(w.modules, address).map_or(0, |m| m.image.base))
}

pub fn walk(process: RawHandle, modules: &[Module], sample: &Snapshot, mut visit: impl FnMut(u64)) -> bool {
    let mut ctx = sample.context();
    let walker = Walker { modules, stack: &sample.bytes[..sample.len], rsp: ctx.rsp };
    let mut frame = StackFrame { pc: Address::flat(ctx.rip), frame: Address::flat(ctx.rbp), stack: Address::flat(ctx.rsp), ..StackFrame::default() };
    let mut previous = (ctx.rip, ctx.rsp);
    let mut caller = false;
    visit(ctx.rip);
    for _ in 0..MAX_DEPTH {
        // Scope the borrowed pointer to the synchronous StackWalk64 call.
        let ok = WALKER.with(|slot| {
            slot.set(std::ptr::from_ref(&walker).cast());
            let ok = unsafe { StackWalk64(win::AMD64, process, null_mut(), &mut frame, &mut ctx, read, function_table, module_base, None) };
            slot.set(std::ptr::null());
            ok
        });
        if ok == 0 || frame.pc.offset == 0 { break; }
        let next = (frame.pc.offset, frame.stack.offset);
        if next != previous {
            if next.1 <= previous.1 || next.1 - walker.rsp > sample.len as u64 { break; }
            // A caller PC is a return address, possibly one past its function.
            visit(next.0 - 1);
            caller = true;
        }
        if frame.ret.offset == 0 || (next == previous && caller) { break; }
        previous = next;
        if module_at(modules, next.0).is_none() { break; } // no .pdata for JIT/private code
    }
    caller
}
