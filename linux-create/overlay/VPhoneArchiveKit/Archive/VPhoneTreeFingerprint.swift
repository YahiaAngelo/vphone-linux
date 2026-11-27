// vphone-linux overlay: off_t is Int on Linux (Int64 on macOS).
// vphone-windows: the capture over Win32 metadata, streams and DACLs (see `#if os(Windows)`).
#if os(Windows)
import WinSDK
#endif
import CryptoKit
import Foundation

/// A complete description of a directory tree, for comparing two of them.
///
/// `diff -r` plus `stat` is not enough to decide that GNU tar and libarchive
/// produced the same result, and the four things it misses are exactly the
/// four most likely to differ: ACLs, extended attributes, which files are
/// hardlinked to which, and sparse-file occupancy. All four change how a guest
/// behaves and none of them shows up in a diff.
///
/// The output is deterministic and JSON, so two trees compare with a plain
/// equality check and any difference names itself.
public struct VPhoneTreeFingerprint: Codable, Equatable, Sendable {
    public struct Entry: Codable, Equatable, Sendable {
        /// Path relative to the tree root, so two trees in different places
        /// still compare.
        public let path: String
        /// file, dir, symlink, fifo, socket, blockdev, chardev
        public let type: String
        /// Permission bits including setuid, setgid and sticky, as octal.
        public let mode: String
        /// Numeric, never resolved to a name: the whole point of restoring
        /// ownership by number is that the name means something different on
        /// the host than it does in the guest.
        public let uid: Int
        public let gid: Int
        public let size: Int64
        /// Whole nanoseconds, because ARCHIVE_EXTRACT_TIME claims to restore
        /// them.
        public let mtimeNanoseconds: Int64
        /// Unresolved target of a symlink.
        public let linkTarget: String?
        /// Which files share an inode, normalised to a sequence number.
        ///
        /// Comparing inode numbers directly is meaningless across two
        /// extractions; what has to match is the *grouping*. Files with no
        /// other link have no id.
        public let hardlinkGroup: Int?
        /// Extended attribute names with a SHA-256 of each value. Covers the
        /// `com.apple.*` ones, which is where AppleDouble handling shows up.
        public let xattrs: [String: String]
        /// `acl_to_text` output, or nil when there is no ACL. libarchive and
        /// GNU tar disagree here more readily than anywhere else.
        public let acl: String?
        /// Blocks actually allocated. Two files can have the same logical size
        /// and different occupancy, which is what a lost sparse hole looks
        /// like.
        public let blocks: Int64
        /// Content digest, regular files only.
        public let contentSHA256: String?
    }

    public let root: String
    public let entries: [Entry]

    // MARK: - Capture

    #if os(Windows)
    /// vphone-windows: the same capture over Win32. Each entry is opened by
    /// path without following a reparse point at its name (lstat semantics).
    /// Windows has no POSIX mode or numeric owner: `mode` records the
    /// read-only, hidden and system attributes as "attributes:<hex>", and
    /// `uid`/`gid` are -1. Extended attributes are the NTFS alternate data
    /// streams (SHA-256 of each named stream), and the ACL is the SDDL text of
    /// the entry's explicit (non-inherited) DACL entries, nil when it has none:
    /// the counterpart of an extended ACL, which inherited entries are not.
    public static func capture(_ root: URL, includeContentHashes: Bool = true) throws -> Self {
        let resolvedRoot = try VPhoneArchivePaths.resolved(root)
        let rootPath = resolvedRoot.path

        var paths: [String] = []
        func walk(_ directory: String) throws {
            let names = try FileManager.default.contentsOfDirectory(atPath: directory)
            for name in names.sorted() {
                let full = directory + "/" + name
                paths.append(full)
                if WindowsMetadata(path: full)?.kind == "dir" {
                    try walk(full)
                }
            }
        }
        try walk(rootPath)

        var groupOf: [String: Int] = [:]
        var linkCounts: [String: Int] = [:]
        for path in paths {
            guard let info = WindowsMetadata(path: path), info.links > 1 else { continue }
            linkCounts[info.identity, default: 0] += 1
        }
        var nextGroup = 0
        for path in paths {
            guard let info = WindowsMetadata(path: path), info.links > 1 else { continue }
            guard linkCounts[info.identity] ?? 0 > 1, groupOf[info.identity] == nil else { continue }
            groupOf[info.identity] = nextGroup
            nextGroup += 1
        }

        var entries: [Entry] = []
        entries.reserveCapacity(paths.count)
        for path in paths {
            guard let info = WindowsMetadata(path: path) else { continue }
            entries.append(Entry(
                path: VPhoneArchivePaths.relative(path, under: rootPath),
                type: info.kind,
                mode: "attributes:" + String(info.attributes, radix: 16),
                uid: -1,
                gid: -1,
                size: info.kind == "file" ? info.size : 0,
                mtimeNanoseconds: info.modifiedNanoseconds,
                linkTarget: info.kind == "symlink" ? try? FileManager.default.destinationOfSymbolicLink(atPath: path) : nil,
                hardlinkGroup: info.links > 1 ? groupOf[info.identity] : nil,
                xattrs: info.streams,
                acl: info.explicitACL,
                blocks: info.allocated / 512,
                contentSHA256: includeContentHashes && info.kind == "file" ? digest(of: path) : nil,
            ))
        }
        return VPhoneTreeFingerprint(root: rootPath, entries: entries)
    }

    /// One entry's Windows metadata, read through a handle to the entry itself.
    private struct WindowsMetadata {
        let kind: String
        let identity: String
        let links: UInt32
        let size: Int64
        let allocated: Int64
        let attributes: UInt32
        let modifiedNanoseconds: Int64
        let streams: [String: String]
        let explicitACL: String?

        init?(path: String) {
            let native = URL(fileURLWithPath: path).withUnsafeFileSystemRepresentation { $0.map { String(cString: $0) } } ?? path
            let handle = native.withCString(encodedAs: UTF16.self) {
                CreateFileW($0, DWORD(FILE_READ_ATTRIBUTES) | DWORD(READ_CONTROL),
                            DWORD(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE), nil, DWORD(OPEN_EXISTING),
                            DWORD(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT), nil)
            }
            guard let handle, handle != INVALID_HANDLE_VALUE else { return nil }
            defer { CloseHandle(handle) }
            var id = FILE_ID_INFO()
            var standard = FILE_STANDARD_INFO()
            var tag = FILE_ATTRIBUTE_TAG_INFO()
            var basic = FILE_BASIC_INFO()
            guard GetFileInformationByHandleEx(handle, FileIdInfo, &id, DWORD(MemoryLayout<FILE_ID_INFO>.size)),
                  GetFileInformationByHandleEx(handle, FileStandardInfo, &standard, DWORD(MemoryLayout<FILE_STANDARD_INFO>.size)),
                  GetFileInformationByHandleEx(handle, FileAttributeTagInfo, &tag, DWORD(MemoryLayout<FILE_ATTRIBUTE_TAG_INFO>.size)),
                  GetFileInformationByHandleEx(handle, FileBasicInfo, &basic, DWORD(MemoryLayout<FILE_BASIC_INFO>.size))
            else { return nil }
            let reparse = tag.FileAttributes & DWORD(FILE_ATTRIBUTE_REPARSE_POINT) != 0
            if reparse {
                // IO_REPARSE_TAG_SYMLINK; any other tag (junction, ...) is not a link here.
                kind = tag.ReparseTag == 0xA000_000C ? "symlink" : "reparse"
            } else {
                kind = standard.Directory != 0 ? "dir" : "file"
            }
            let fileID = withUnsafeBytes(of: id.FileId) { $0.map { String(format: "%02x", $0) }.joined() }
            identity = "\(id.VolumeSerialNumber):\(fileID)"
            links = standard.NumberOfLinks
            size = standard.EndOfFile.QuadPart
            allocated = standard.AllocationSize.QuadPart
            attributes = tag.FileAttributes & DWORD(FILE_ATTRIBUTE_READONLY | FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM)
            // FILETIME ticks (100 ns since 1601) to nanoseconds since 1970.
            modifiedNanoseconds = (basic.LastWriteTime.QuadPart - 116_444_736_000_000_000) * 100
            streams = reparse ? [:] : Self.streams(of: handle, path: native)
            explicitACL = Self.explicitACL(of: handle)
        }

        /// SHA-256 of every named data stream (`name:$DATA`, not the unnamed
        /// main stream).
        private static func streams(of handle: HANDLE, path: String) -> [String: String] {
            var buffer = [UInt8](repeating: 0, count: 64 * 1024)
            let listed = buffer.withUnsafeMutableBytes {
                GetFileInformationByHandleEx(handle, FileStreamInfo, $0.baseAddress, DWORD($0.count))
            }
            guard listed else { return [:] }
            var result: [String: String] = [:]
            buffer.withUnsafeBytes { raw in
                var offset = 0
                while offset + MemoryLayout<FILE_STREAM_INFO>.size <= raw.count {
                    let next = Int(raw.loadUnaligned(fromByteOffset: offset, as: DWORD.self))
                    let nameBytes = Int(raw.loadUnaligned(fromByteOffset: offset + 4, as: DWORD.self))
                    let nameStart = offset + MemoryLayout<FILE_STREAM_INFO>.offset(of: \FILE_STREAM_INFO.StreamName)!
                    guard nameStart + nameBytes <= raw.count else { break }
                    let units = (0 ..< nameBytes / 2).map { raw.loadUnaligned(fromByteOffset: nameStart + 2 * $0, as: UInt16.self) }
                    let stream = String(decoding: units, as: UTF16.self)
                    if stream != "::$DATA", stream.hasSuffix(":$DATA") {
                        let name = String(stream.dropFirst().dropLast(":$DATA".count))
                        if let data = FileManager.default.contents(atPath: path + ":" + name) {
                            result[name] = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
                        }
                    }
                    guard next > 0 else { break }
                    offset += next
                }
            }
            return result
        }

        /// The SDDL text of the DACL's explicit entries (those without the
        /// inherited flag "ID"), with the DACL's own flags; nil when there are
        /// none and the DACL is not protected.
        private static func explicitACL(of handle: HANDLE) -> String? {
            var needed: DWORD = 0
            let information = DWORD(DACL_SECURITY_INFORMATION)
            _ = GetKernelObjectSecurity(handle, information, nil, 0, &needed)
            guard needed > 0 else { return nil }
            var descriptor = [UInt8](repeating: 0, count: Int(needed))
            let sddl: String? = descriptor.withUnsafeMutableBytes { raw in
                guard GetKernelObjectSecurity(handle, information, raw.baseAddress, needed, &needed) else { return nil }
                var text: LPWSTR?
                guard ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    raw.baseAddress, DWORD(SDDL_REVISION_1), information, &text, nil,
                ), let text else { return nil }
                defer { LocalFree(text) }
                return String(decodingCString: text, as: UTF16.self)
            }
            guard let sddl, let dacl = sddl.range(of: "D:") else { return nil }
            let body = sddl[dacl.upperBound...]
            let flags = body.prefix { $0 != "(" }
            var explicit: [Substring] = []
            var rest = body.dropFirst(flags.count)
            while rest.first == "(", let close = rest.firstIndex(of: ")") {
                let ace = rest[rest.startIndex ... close]
                let fields = ace.dropFirst().dropLast().split(separator: ";", omittingEmptySubsequences: false)
                if fields.count > 1, !fields[1].contains("ID") {
                    explicit.append(ace)
                }
                rest = rest[rest.index(after: close)...]
            }
            guard !explicit.isEmpty || flags.contains("P") else { return nil }
            return "D:" + flags + explicit.joined()
        }
    }
    #else
    public static func capture(_ root: URL, includeContentHashes: Bool = true) throws -> Self {
        let resolvedRoot = try VPhoneArchivePaths.resolved(root)
        let rootPath = resolvedRoot.path

        var paths: [String] = []

        // An explicit walk rather than FileManager's enumerator, which follows
        // its own rules about symlinks and packages. This has to see exactly
        // what is on disk, in a stable order.
        func walk(_ directory: String) throws {
            let names = try FileManager.default.contentsOfDirectory(atPath: directory)
            for name in names.sorted() {
                let full = directory + "/" + name
                paths.append(full)
                var info = stat()
                guard lstat(full, &info) == 0 else { continue }
                if (info.st_mode & S_IFMT) == S_IFDIR {
                    try walk(full)
                }
            }
        }
        try walk(rootPath)

        // Hardlink groups, assigned in path order so the numbering is stable.
        var groupOf: [String: Int] = [:] // "dev:ino" -> group
        var linkCounts: [String: Int] = [:]
        for path in paths {
            var info = stat()
            guard lstat(path, &info) == 0, info.st_nlink > 1 else { continue }
            let key = "\(info.st_dev):\(info.st_ino)"
            linkCounts[key, default: 0] += 1
        }
        var nextGroup = 0
        for path in paths {
            var info = stat()
            guard lstat(path, &info) == 0, info.st_nlink > 1 else { continue }
            let key = "\(info.st_dev):\(info.st_ino)"
            guard linkCounts[key] ?? 0 > 1, groupOf[key] == nil else { continue }
            groupOf[key] = nextGroup
            nextGroup += 1
        }

        var entries: [Entry] = []
        entries.reserveCapacity(paths.count)
        for path in paths {
            var info = stat()
            guard lstat(path, &info) == 0 else { continue }
            let relative = VPhoneArchivePaths.relative(path, under: rootPath)
            let fileType = info.st_mode & S_IFMT
            let key = "\(info.st_dev):\(info.st_ino)"

            entries.append(Entry(
                path: relative,
                type: describe(fileType),
                mode: String(info.st_mode & 0o7777, radix: 8),
                uid: Int(info.st_uid),
                gid: Int(info.st_gid),
                size: fileType == S_IFREG ? Int64(info.st_size) : 0,
                mtimeNanoseconds: Int64(info.st_mtimespec.tv_sec) * 1_000_000_000
                    + Int64(info.st_mtimespec.tv_nsec),
                linkTarget: fileType == S_IFLNK
                    ? try? FileManager.default.destinationOfSymbolicLink(atPath: path)
                    : nil,
                hardlinkGroup: info.st_nlink > 1 ? groupOf[key] : nil,
                xattrs: extendedAttributes(of: path),
                acl: accessControlList(of: path),
                blocks: Int64(info.st_blocks),
                contentSHA256: includeContentHashes && fileType == S_IFREG
                    ? digest(of: path)
                    : nil,
            ))
        }

        return VPhoneTreeFingerprint(root: rootPath, entries: entries)
    }
    #endif

    /// Every way the two trees differ, described by path.
    ///
    /// The root itself is not compared: two extractions of the same archive
    /// into different directories are supposed to differ there.
    public func differences(from other: VPhoneTreeFingerprint) -> [String] {
        var found: [String] = []
        let mine = Dictionary(uniqueKeysWithValues: entries.map { ($0.path, $0) })
        let theirs = Dictionary(uniqueKeysWithValues: other.entries.map { ($0.path, $0) })

        for path in Set(mine.keys).subtracting(theirs.keys).sorted() {
            found.append("\(path): only in \(root)")
        }
        for path in Set(theirs.keys).subtracting(mine.keys).sorted() {
            found.append("\(path): only in \(other.root)")
        }
        for path in Set(mine.keys).intersection(theirs.keys).sorted() {
            let a = mine[path]!, b = theirs[path]!
            if a == b {
                continue
            }
            if a.type != b.type {
                found.append("\(path): type \(a.type) vs \(b.type)")
            }
            if a.mode != b.mode {
                found.append("\(path): mode \(a.mode) vs \(b.mode)")
            }
            if a.uid != b.uid || a.gid != b.gid {
                found.append("\(path): owner \(a.uid):\(a.gid) vs \(b.uid):\(b.gid)")
            }
            if a.size != b.size {
                found.append("\(path): size \(a.size) vs \(b.size)")
            }
            if a.mtimeNanoseconds != b.mtimeNanoseconds {
                found.append("\(path): mtime \(a.mtimeNanoseconds) vs \(b.mtimeNanoseconds)")
            }
            if a.linkTarget != b.linkTarget {
                found.append("\(path): symlink \(a.linkTarget ?? "-") vs \(b.linkTarget ?? "-")")
            }
            if a.hardlinkGroup != b.hardlinkGroup {
                found.append("\(path): hardlink group \(a.hardlinkGroup.map(String.init) ?? "-") vs \(b.hardlinkGroup.map(String.init) ?? "-")")
            }
            if a.xattrs != b.xattrs {
                found.append("\(path): xattrs \(a.xattrs.keys.sorted()) vs \(b.xattrs.keys.sorted())")
            }
            if a.acl != b.acl {
                found.append("\(path): ACL differs")
            }
            if a.blocks != b.blocks {
                found.append("\(path): occupancy \(a.blocks) vs \(b.blocks) blocks (sparseness)")
            }
            if a.contentSHA256 != b.contentSHA256 {
                found.append("\(path): contents differ")
            }
        }
        return found
    }

    // MARK: - Details

    #if !os(Windows)
    private static func describe(_ fileType: mode_t) -> String {
        switch fileType {
        case S_IFREG: "file"
        case S_IFDIR: "dir"
        case S_IFLNK: "symlink"
        case S_IFIFO: "fifo"
        case S_IFSOCK: "socket"
        case S_IFBLK: "blockdev"
        case S_IFCHR: "chardev"
        default: "other"
        }
    }

    private static func extendedAttributes(of path: String) -> [String: String] {
        let size = listxattr(path, nil, 0, XATTR_NOFOLLOW)
        guard size > 0 else { return [:] }

        var names = [CChar](repeating: 0, count: size)
        guard listxattr(path, &names, size, XATTR_NOFOLLOW) == size else { return [:] }

        var result: [String: String] = [:]
        for chunk in names.split(separator: 0) {
            let name = String(decoding: chunk.map { UInt8(bitPattern: $0) }, as: UTF8.self)
            guard !name.isEmpty else { continue }
            let valueSize = getxattr(path, name, nil, 0, 0, XATTR_NOFOLLOW)
            guard valueSize >= 0 else { continue }
            var value = [UInt8](repeating: 0, count: max(valueSize, 1))
            guard getxattr(path, name, &value, valueSize, 0, XATTR_NOFOLLOW) == valueSize else { continue }
            result[name] = SHA256.hash(data: Data(value.prefix(valueSize)))
                .map { String(format: "%02x", $0) }.joined()
        }
        return result
    }

    private static func accessControlList(of path: String) -> String? {
        guard let acl = acl_get_link_np(path, ACL_TYPE_EXTENDED) else { return nil }
        defer { acl_free(UnsafeMutableRawPointer(acl)) }
        guard let text = acl_to_text(acl, nil) else { return nil }
        defer { acl_free(UnsafeMutableRawPointer(text)) }
        let value = String(cString: text)
        return value.isEmpty ? nil : value
    }
    #endif

    private static func digest(of path: String) -> String? {
        guard let handle = FileHandle(forReadingAtPath: path) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        while let chunk = try? handle.read(upToCount: 1 << 20), !chunk.isEmpty {
            hasher.update(data: chunk)
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }
}
