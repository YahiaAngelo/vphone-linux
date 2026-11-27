use crate::win::{Image, Region};
use std::{collections::BTreeMap, fs::File, io::{self, Read, Seek, SeekFrom}, path::Path, process::Command};

#[derive(Clone, Copy)]
#[repr(C)]
pub struct RuntimeFunction { pub begin: u32, end: u32, unwind: u32 }

pub struct Module {
    pub image: Image,
    pe: Option<Pe>,
    names: Vec<(u32, String)>,
    pub coff_count: usize,
    pub export_count: usize,
}
impl Module {
    pub fn new(image: Image, nm: &Path) -> Self {
        let mut names = BTreeMap::new();
        let mut export_count = 0;
        let mut coff_count = 0;
        let pe = match Pe::read(&image.path) {
            Ok(mut pe) => {
                for (rva, name) in pe.exports.drain(..) {
                    let old = names.entry(rva).or_insert_with(|| name.clone());
                    // ntdll publishes aliases (e.g. NtWaitForSingleObject / ZwWaitForSingleObject).
                    if name.starts_with("Nt") && old.starts_with("Zw") { *old = name; }
                    export_count += 1;
                }
                if pe.has_coff {
                    match Command::new(nm).args(["--numeric-sort", "--defined-only", "--demangle"]).arg(&image.path).output() {
                        Ok(result) if result.status.success() => {
                            for line in String::from_utf8_lossy(&result.stdout).lines() {
                                let mut fields = line.splitn(3, ' ');
                                let (Some(va), Some(kind), Some(name)) = (fields.next(), fields.next(), fields.next()) else { continue; };
                                if !matches!(kind, "t" | "T") || name.starts_with('.') { continue; }
                                let Some(rva) = u64::from_str_radix(va, 16).ok().and_then(|va| va.checked_sub(pe.preferred_base)).and_then(|rva| u32::try_from(rva).ok()) else { continue; };
                                if pe.exec_section(rva).is_none() { continue; }
                                names.insert(rva, name.to_owned());
                                coff_count += 1;
                            }
                        }
                        Ok(result) => eprintln!("llvm-nm {}: {}", image.path.display(), String::from_utf8_lossy(&result.stderr).trim()),
                        Err(e) => eprintln!("llvm-nm {}: {e}", image.path.display()),
                    }
                }
                Some(pe)
            }
            Err(e) => { eprintln!("PE {}: {e}", image.path.display()); None }
        };
        Self { image, pe, names: names.into_iter().collect(), coff_count, export_count }
    }
    pub fn function(&self, address: u64) -> Option<&RuntimeFunction> {
        self.pe.as_ref()?.function(u32::try_from(address.checked_sub(self.image.base)?).ok()?)
    }
    pub fn symbol(&self, address: u64) -> Option<&str> {
        let rva = u32::try_from(address.checked_sub(self.image.base)?).ok()?;
        let pe = self.pe.as_ref()?;
        let section = pe.exec_section(rva)?;
        let idx = self.names.partition_point(|&(start, _)| start <= rva).checked_sub(1)?;
        let (start, name) = &self.names[idx];
        if *start < section.rva { return None; }
        if *start == rva { return Some(name); }
        if let Some(fn_) = pe.function(rva) {
            return (*start >= fn_.begin || pe.function(*start).is_some_and(|entry| entry.unwind == fn_.unwind && entry.end == fn_.begin)).then_some(name);
        }
        if pe.function(*start).is_some() { return None; }
        // No unwind row: COFF includes local function labels, so use the next
        // symbol in this section. For export-only images, don't extend arbitrary
        // names across private text; recognize native syscall stubs only.
        if self.coff_count != 0 || (matches!(self.image.name.as_str(), "ntdll.dll" | "win32u.dll")
            && name.starts_with("Nt") && rva - start < 0x18) {
            return Some(name);
        }
        None
    }
    pub fn label(&self, address: u64) -> String {
        match self.symbol(address) {
            Some(name) => format!("{}!{name}", self.image.name),
            None => format!("{}!+{:#x}", self.image.name, address - self.image.base),
        }
    }
}

pub fn image_at(images: &[Image], address: u64) -> Option<&Image> {
    let idx = images.partition_point(|image| image.base <= address).checked_sub(1)?;
    (address < images[idx].end).then(|| &images[idx])
}
pub fn module_at(modules: &[Module], address: u64) -> Option<&Module> {
    let idx = modules.partition_point(|module| module.image.base <= address).checked_sub(1)?;
    (address < modules[idx].image.end).then(|| &modules[idx])
}
pub fn region_at(regions: &[Region], address: u64) -> Option<&Region> {
    let idx = regions.partition_point(|region| region.base <= address).checked_sub(1)?;
    (address < regions[idx].end).then(|| &regions[idx])
}

// VirtualQueryEx splits one allocation at each guard page: rank whole
// allocations by their sum of committed executable private bytes.
pub fn largest_exec_allocation(regions: &[Region]) -> Option<(u64, u64)> {
    let mut sizes = BTreeMap::new();
    for region in regions { *sizes.entry(region.allocation).or_insert(0) += region.end - region.base; }
    sizes.into_iter().filter(|&(_, bytes)| bytes >= 8 * 1024 * 1024).max_by_key(|&(_, bytes)| bytes)
}

#[derive(Clone, Copy)]
struct Section { rva: u32, virtual_size: u32, file_offset: u32, file_size: u32, flags: u32 }
struct Pe {
    preferred_base: u64,
    has_coff: bool,
    sections: Vec<Section>,
    exports: Vec<(u32, String)>,
    functions: Vec<RuntimeFunction>,
}
fn u16_at(data: &[u8], offset: usize) -> Option<u16> { Some(u16::from_le_bytes(data.get(offset..offset.checked_add(2)?)?.try_into().ok()?)) }
fn u32_at(data: &[u8], offset: usize) -> Option<u32> { Some(u32::from_le_bytes(data.get(offset..offset.checked_add(4)?)?.try_into().ok()?)) }
fn u64_at(data: &[u8], offset: usize) -> Option<u64> { Some(u64::from_le_bytes(data.get(offset..offset.checked_add(8)?)?.try_into().ok()?)) }
fn invalid() -> io::Error { io::Error::new(io::ErrorKind::InvalidData, "invalid or unsupported PE/x64 image") }
fn load(f: &mut File, offset: u64, size: usize) -> io::Result<Vec<u8>> {
    let mut bytes = vec![0; size];
    f.seek(SeekFrom::Start(offset))?;
    f.read_exact(&mut bytes)?;
    Ok(bytes)
}
impl Pe {
    fn read(path: &Path) -> io::Result<Self> {
        let mut f = File::open(path)?;
        let dos = load(&mut f, 0, 64)?;
        if &dos[..2] != b"MZ" { return Err(invalid()); }
        let pe_offset = u64::from(u32_at(&dos, 60).ok_or_else(invalid)?);
        let header = load(&mut f, pe_offset, 24)?;
        if &header[..4] != b"PE\0\0" || u16_at(&header, 4) != Some(0x8664) { return Err(invalid()); }
        let section_count = usize::from(u16_at(&header, 6).ok_or_else(invalid)?);
        let size = usize::from(u16_at(&header, 20).ok_or_else(invalid)?);
        let optional = load(&mut f, pe_offset + 24, size)?;
        if u16_at(&optional, 0) != Some(0x20b) { return Err(invalid()); }
        let preferred_base = u64_at(&optional, 24).ok_or_else(invalid)?;
        let section_data = load(&mut f, pe_offset + 24 + size as u64, section_count * 40)?;
        let sections = section_data.chunks_exact(40).map(|s| Section {
            virtual_size: u32_at(s, 8).unwrap(), rva: u32_at(s, 12).unwrap(),
            file_size: u32_at(s, 16).unwrap(), file_offset: u32_at(s, 20).unwrap(), flags: u32_at(s, 36).unwrap(),
        }).collect();
        let mut pe = Self {
            preferred_base, has_coff: u32_at(&header, 12).unwrap() != 0 && u32_at(&header, 16).unwrap() != 0,
            sections, exports: Vec::new(), functions: Vec::new(),
        };
        let directory = |idx: usize| -> Option<(u32, u32)> {
            if idx >= u32_at(&optional, 108)? as usize { return None; }
            let rva = u32_at(&optional, 112 + idx * 8)?;
            let size = u32_at(&optional, 116 + idx * 8)?;
            (rva != 0 && size != 0).then_some((rva, size))
        };
        if let Some((rva, size)) = directory(0) {
            if let Some(exports) = pe.read_exports(&mut f, rva, size) {
                pe.exports = exports;
            } else {
                eprintln!("PE {}: could not decode export directory", path.display());
            }
        }
        if let Some((rva, size)) = directory(3) {
            let offset = pe.file_range(rva, size).ok_or_else(invalid)?;
            let data = load(&mut f, offset, size as usize)?;
            pe.functions = data.chunks_exact(12).filter_map(|entry| {
                let begin = u32_at(entry, 0)?;
                let end = u32_at(entry, 4)?;
                let unwind = u32_at(entry, 8)?;
                (begin < end).then_some(RuntimeFunction { begin, end, unwind })
            }).collect();
            pe.functions.sort_unstable_by_key(|f| f.begin);
        }
        Ok(pe)
    }
    fn file_range(&self, rva: u32, size: u32) -> Option<u64> {
        self.sections.iter().find_map(|section| {
            let offset = rva.checked_sub(section.rva)?;
            (offset.checked_add(size)? <= section.file_size).then_some(u64::from(section.file_offset) + u64::from(offset))
        })
    }
    fn exec_section(&self, rva: u32) -> Option<&Section> {
        self.sections.iter().find(|s| s.flags & 0x2000_0000 != 0 && rva >= s.rva && rva - s.rva < s.virtual_size.max(s.file_size))
    }
    fn function(&self, rva: u32) -> Option<&RuntimeFunction> {
        let idx = self.functions.partition_point(|entry| entry.begin <= rva).checked_sub(1)?;
        (rva < self.functions[idx].end).then(|| &self.functions[idx])
    }
    fn read_exports(&self, f: &mut File, rva: u32, size: u32) -> Option<Vec<(u32, String)>> {
        let dir = load(f, self.file_range(rva, 40)?, 40).ok()?;
        let count = u32_at(&dir, 24)?;
        if count == 0 { return Some(Vec::new()); }
        // Some system DLLs place export tables before the export directory.
        // Resolve each table by RVA instead of constraining it to that span.
        let table = |f: &mut File, field, bytes| {
            load(f, self.file_range(u32_at(&dir, field)?, bytes)?, bytes as usize).ok()
        };
        let functions = table(f, 28, u32_at(&dir, 20)?.checked_mul(4)?)?;
        let names = table(f, 32, count.checked_mul(4)?)?;
        let ordinals = table(f, 36, count.checked_mul(2)?)?;
        let strings = load(f, self.file_range(rva, size)?, size as usize).ok()?;
        let mut result = Vec::with_capacity(count as usize);
        for i in 0..count as usize {
            let index = usize::from(u16_at(&ordinals, i * 2)?);
            let address = u32_at(&functions, index * 4)?;
            if address.wrapping_sub(rva) < size || self.exec_section(address).is_none() { continue; }
            let name = u32_at(&names, i * 4)?;
            let fast = name.checked_sub(rva).and_then(|offset| strings.get(offset as usize..))
                .and_then(|s| s.iter().position(|&b| b == 0).map(|end| &s[..end]));
            let label = if let Some(s) = fast {
                String::from_utf8_lossy(s).into_owned()
            } else {
                let tail = self.sections.iter().find_map(|s| s.file_size.checked_sub(name.checked_sub(s.rva)?).filter(|&n| n != 0))?;
                let bytes = tail.min(4096);
                let data = load(f, self.file_range(name, bytes)?, bytes as usize).ok()?;
                let end = data.iter().position(|&b| b == 0)?;
                String::from_utf8_lossy(&data[..end]).into_owned()
            };
            result.push((address, label));
        }
        Some(result)
    }
}
