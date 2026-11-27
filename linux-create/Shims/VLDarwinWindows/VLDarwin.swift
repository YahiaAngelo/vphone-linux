// vphone-windows: the module vphone-cli's `import Darwin` is rewritten to on Windows.
//
// It re-exports the Universal CRT and adds only what is honest on Windows: the
// POSIX type names that appear in vphone-cli's public signatures (so shared
// declarations keep compiling) and a few helpers with a real Windows meaning.
// It deliberately provides no uid/gid, chown, fork, setuid or similar calls:
// Windows has no such concepts, and every vphone-cli call site that needs one
// has a `#if os(Windows)` branch (overlay/) that throws an explicit error or
// uses the native equivalent. Note that the CRT's own `stat`/`lseek`/`off_t`
// are 32-bit on Windows; ported code uses Win32 handles for file sizes and
// offsets instead.
@_exported import ucrt
import Foundation

/// POSIX ID and mode type names. They only type values that Windows code
/// never produces: no API here returns a user or group ID.
public typealias uid_t = UInt32
public typealias gid_t = UInt32
public typealias mode_t = UInt32
public typealias pid_t = Int32
public typealias ssize_t = Int

// Windows Foundation has no Objective-C autorelease runtime.
public func autoreleasepool<Result>(invoking body: () throws -> Result) rethrows -> Result {
    try body()
}

/// memmem(3), a BSD/GNU extension the Universal CRT lacks: the first byte is
/// found with memchr, then the rest compared with memcmp, so long scans stay
/// memchr-driven as on macOS.
public func memmem(
    _ haystack: UnsafeRawPointer?,
    _ haystackLength: Int,
    _ needle: UnsafeRawPointer?,
    _ needleLength: Int,
) -> UnsafeMutableRawPointer? {
    guard let haystack else { return nil }
    guard needleLength > 0, let needle else { return UnsafeMutableRawPointer(mutating: haystack) }
    guard haystackLength >= needleLength else { return nil }
    let first = Int32(needle.load(as: UInt8.self))
    var start = haystack
    let last = haystack + (haystackLength - needleLength)
    while start <= last {
        guard let hit = memchr(start, first, last - start + 1) else { return nil }
        if memcmp(hit, needle, needleLength) == 0 {
            return hit
        }
        start = UnsafeRawPointer(hit) + 1
    }
    return nil
}

// macOS confstr(_CS_DARWIN_USER_CACHE_DIR) is the per-user cache directory
// (edits/VPhoneCoreKit.txt rewrites the call to this name). Windows' per-user
// cache root is the local application data folder Foundation reports as the
// caches directory (%LOCALAPPDATA%). Same contract as the Linux shim: the
// path with a trailing separator, NUL-terminated; the needed length when
// `buffer` is nil, 0 when `length` is too small.
public func vphoneUserCacheDir(_ buffer: UnsafeMutablePointer<CChar>?, _ length: Int) -> Int {
    guard let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else { return 0 }
    let path = caches.withUnsafeFileSystemRepresentation { $0.map { String(cString: $0) } } ?? caches.path
    let terminated = path.hasSuffix("\\") ? path : path + "\\"
    return terminated.withCString { source in
        let needed = strlen(source) + 1
        guard let buffer else { return needed }
        guard length >= needed else { return 0 }
        buffer.update(from: source, count: needed)
        return needed
    }
}

/// fnmatch(3)'s "no match" result.
public let FNM_NOMATCH: Int32 = 1

/// fnmatch(3) with flags 0, which the Universal CRT lacks: `*` matches any
/// run of bytes ('/' and a leading '.' included), `?` any one byte, `[...]`
/// a bracket expression (ranges, `!` or `^` negation, `]` first is literal),
/// and `\` quotes the next byte. Bytes are compared exactly, as in the "C"
/// locale. Returns 0 on a match, FNM_NOMATCH otherwise. Other flags are not
/// implemented, and passing one is a programming error.
public func fnmatch(_ pattern: UnsafePointer<CChar>, _ string: UnsafePointer<CChar>, _ flags: Int32) -> Int32 {
    precondition(flags == 0, "fnmatch: only flags 0 is implemented on Windows")
    let p = Array(UnsafeBufferPointer(start: pattern, count: strlen(pattern))).map { UInt8(bitPattern: $0) }
    let s = Array(UnsafeBufferPointer(start: string, count: strlen(string))).map { UInt8(bitPattern: $0) }

    // The bracket expression at p[i] (just after '['): whether it matches
    // `byte`, and the index after its ']'; nil when unterminated ('[' is then
    // an ordinary character).
    func bracket(_ i: Int, _ byte: UInt8) -> (Bool, Int)? {
        var j = i
        var negate = false
        if j < p.count, p[j] == UInt8(ascii: "!") || p[j] == UInt8(ascii: "^") {
            negate = true
            j += 1
        }
        var matched = false
        var first = true
        while j < p.count, first || p[j] != UInt8(ascii: "]") {
            first = false
            var low = p[j]
            if low == UInt8(ascii: "\\"), j + 1 < p.count {
                j += 1
                low = p[j]
            }
            var high = low
            if j + 2 < p.count, p[j + 1] == UInt8(ascii: "-"), p[j + 2] != UInt8(ascii: "]") {
                j += 2
                high = p[j]
                if high == UInt8(ascii: "\\"), j + 1 < p.count {
                    j += 1
                    high = p[j]
                }
            }
            if low <= byte, byte <= high {
                matched = true
            }
            j += 1
        }
        guard j < p.count else { return nil }
        return (matched != negate, j + 1)
    }

    // Iterative matcher with single-star backtracking.
    var pi = 0
    var si = 0
    var star: (p: Int, s: Int)?
    while si < s.count {
        if pi < p.count {
            switch p[pi] {
            case UInt8(ascii: "*"):
                star = (pi, si)
                pi += 1
                continue
            case UInt8(ascii: "?"):
                pi += 1
                si += 1
                continue
            case UInt8(ascii: "["):
                if let (ok, next) = bracket(pi + 1, s[si]) {
                    if ok {
                        pi = next
                        si += 1
                        continue
                    }
                } else if s[si] == p[pi] {
                    pi += 1
                    si += 1
                    continue
                }
            case UInt8(ascii: "\\") where pi + 1 < p.count:
                if s[si] == p[pi + 1] {
                    pi += 2
                    si += 1
                    continue
                }
            default:
                if s[si] == p[pi] {
                    pi += 1
                    si += 1
                    continue
                }
            }
        }
        guard let resume = star else { return FNM_NOMATCH }
        pi = resume.p + 1
        si = resume.s + 1
        star = (resume.p, resume.s + 1)
    }
    while pi < p.count, p[pi] == UInt8(ascii: "*") {
        pi += 1
    }
    return pi == p.count ? 0 : FNM_NOMATCH
}

// CoreFoundation type IDs, for the one use vphone-cli has: "is this NSNumber a
// boolean". As on Linux, Foundation's booleans are NSNumbers whose objCType is
// "B" or "c" (property lists decode integers as "q").
public typealias CFTypeRef = AnyObject
public func CFBooleanGetTypeID() -> UInt { 1 }
public func CFGetTypeID(_ number: NSNumber) -> UInt {
    let type = String(cString: number.objCType)
    return type == "B" || type == "c" ? CFBooleanGetTypeID() : 2
}
/// Any other bridged value: only an NSNumber can be a boolean.
public func CFGetTypeID(_ object: AnyObject) -> UInt {
    (object as? NSNumber).map { CFGetTypeID($0) } ?? 0
}
