// vphone-windows overlay (new file, Windows only): the handle-anchored file
// primitives the Windows branches of VPhoneCoreKit share. Everything below
// goes through WinSys (Shims/WinSys/include/winfs.h): a path is opened once as
// a root, and every further step names one validated component relative to a
// held directory handle, never following a reparse point.
#if os(Windows)
import Foundation
import WinSDK
import WinSys

// MARK: - Errors

/// A Win32 error code with the operation and path it belongs to.
public struct VPhoneWindowsError: Error, CustomStringConvertible, Equatable, Sendable {
    public let operation: String
    public let path: String
    public let code: UInt32

    public init(_ operation: String, _ path: String, _ code: UInt32) {
        self.operation = operation
        self.path = path
        self.code = code
    }

    public var description: String {
        "\(operation) failed for \(path): \(VPhoneWindowsFiles.message(for: code)) (Win32 error \(code))"
    }
}

/// A POSIX operation that has no Windows counterpart. Thrown instead of
/// pretending the operation happened.
public struct VPhoneWindowsUnsupported: Error, CustomStringConvertible, Equatable, Sendable {
    public let operation: String
    public let reason: String

    public init(_ operation: String, _ reason: String) {
        self.operation = operation
        self.reason = reason
    }

    public var description: String {
        "\(operation) is not supported on Windows: \(reason)"
    }
}

// MARK: - Status

/// What `winfs_query_info` reports for one open handle: the Windows
/// counterpart of the `stat` fields vphone-cli reads. There is no owner or
/// mode; Windows access is the entry's ACL. An entry of a remote POSIX
/// directory (VPhoneConfinedDirectory.remote) carries its real owner and
/// mode in `posix` instead.
public struct VPhoneWindowsFileStatus: Sendable, Equatable {
    public enum Kind: Sendable, Equatable {
        case regular
        case directory
        /// A symbolic link, junction, mount point or any other reparse tag
        /// (a remote symbolic link has IO_REPARSE_TAG_SYMLINK).
        case reparsePoint(tag: UInt32)
        /// A device, FIFO or socket on a remote POSIX file system, with its
        /// S_IFMT bits. Local entries are never special.
        case special(type: UInt32)
    }

    public let kind: Kind
    /// Volume serial number (the `st_dev` counterpart).
    public let volume: UInt64
    /// The 128-bit file ID (the `st_ino` counterpart).
    public let fileID: [UInt8]
    public let size: UInt64
    public let allocatedSize: UInt64
    public let linkCount: UInt32
    public let attributes: UInt32
    /// The SFTP attributes of a remote entry (owner, full st_mode, times);
    /// nil for a local one.
    public let posix: VPhoneSFTPAttributes?

    init(_ info: winfs_info) {
        switch info.kind {
        case WINFS_KIND_DIRECTORY: kind = .directory
        case WINFS_KIND_REPARSE_POINT: kind = .reparsePoint(tag: info.reparse_tag)
        default: kind = .regular
        }
        volume = info.volume_serial
        fileID = withUnsafeBytes(of: info.file_id) { Array($0) }
        size = info.size
        allocatedSize = info.allocation_size
        linkCount = info.link_count
        attributes = info.attributes
        posix = nil
    }

    /// A remote entry, from its LSTAT/FSTAT attributes. SFTP v3 has no
    /// inode number, link count or allocation: `fileID` is empty (no two
    /// remote statuses are the same file by identity), `linkCount` is 0 and
    /// `allocatedSize` is the size. `attributes` holds the Win32 flags the
    /// type and write bits correspond to.
    init(remote posix: VPhoneSFTPAttributes, device: UInt64) {
        let mode = posix.permissions ?? 0
        var flags: UInt32 = mode & 0o222 == 0 ? UInt32(FILE_ATTRIBUTE_READONLY) : 0
        switch mode & VPhoneSFTPAttributes.typeMask {
        case VPhoneSFTPAttributes.directoryType:
            kind = .directory
            flags |= UInt32(FILE_ATTRIBUTE_DIRECTORY)
        case VPhoneSFTPAttributes.regularType:
            kind = .regular
        case VPhoneSFTPAttributes.symbolicLinkType:
            kind = .reparsePoint(tag: 0xA000_000C) // IO_REPARSE_TAG_SYMLINK
            flags |= UInt32(FILE_ATTRIBUTE_REPARSE_POINT)
        case let type:
            kind = .special(type: type)
        }
        volume = device
        fileID = []
        size = posix.size ?? 0
        allocatedSize = size
        linkCount = 0
        attributes = flags == 0 ? UInt32(FILE_ATTRIBUTE_NORMAL) : flags
        self.posix = posix
    }

    public var isDirectory: Bool { kind == .directory }
    public var isRegularFile: Bool { kind == .regular }
    public var isReparsePoint: Bool {
        if case .reparsePoint = kind { return true }
        return false
    }

    /// Same volume and file ID: the same file, whatever its name. Remote
    /// entries have no file ID and are never the same file by this test.
    public func isSameFile(as other: VPhoneWindowsFileStatus) -> Bool {
        !fileID.isEmpty && volume == other.volume && fileID == other.fileID
    }
}

// MARK: - Handles

/// An owned kernel handle, closed when the last reference goes away.
public final class VPhoneWindowsHandle: @unchecked Sendable {
    public let raw: HANDLE

    init(_ raw: HANDLE) {
        self.raw = raw
    }

    deinit {
        CloseHandle(raw)
    }
}

// MARK: - Primitives

/// Shared with VPhoneArchiveKit's Windows branches through the public members.
public enum VPhoneWindowsFiles {
    static let success = DWORD(ERROR_SUCCESS)
    /// winfs.h codes the SDK headers may not name.
    static let reparsePointEncountered: DWORD = 4395 // ERROR_REPARSE_POINT_ENCOUNTERED
    static let directoryNotSupported: DWORD = 336 // ERROR_DIRECTORY_NOT_SUPPORTED

    /// The POSIX error a Win32 code corresponds to, for APIs that report
    /// POSIXError. Codes without a counterpart are EIO.
    public static func posixCode(for code: DWORD) -> POSIXErrorCode {
        switch code {
        case DWORD(ERROR_ALREADY_EXISTS), DWORD(ERROR_FILE_EXISTS): .EEXIST
        case DWORD(ERROR_FILE_NOT_FOUND), DWORD(ERROR_PATH_NOT_FOUND): .ENOENT
        case DWORD(ERROR_ACCESS_DENIED), DWORD(ERROR_SHARING_VIOLATION): .EACCES
        case DWORD(ERROR_INVALID_NAME), DWORD(ERROR_INVALID_PARAMETER): .EINVAL
        case DWORD(ERROR_FILENAME_EXCED_RANGE): .ENAMETOOLONG
        // Windows' POSIXErrorCode has no ELOOP; a reparse point refused as
        // a link is reported as not permitted.
        case reparsePointEncountered: .EPERM
        case DWORD(ERROR_DIRECTORY): .ENOTDIR
        case directoryNotSupported: .EISDIR
        case DWORD(ERROR_DISK_FULL), DWORD(ERROR_HANDLE_DISK_FULL): .ENOSPC
        default: .EIO
        }
    }

    /// FILETIME ticks (100 ns since 1601) as seconds and nanoseconds since 1970.
    static func unixTime(fromFileTime ticks: Int64) -> (seconds: Int, nanoseconds: Int) {
        let since1970 = ticks - 116_444_736_000_000_000
        let seconds = since1970 >= 0 ? since1970 / 10_000_000 : (since1970 - 9_999_999) / 10_000_000
        return (Int(seconds), Int(since1970 - seconds * 10_000_000) * 100)
    }

    public static func message(for code: UInt32) -> String {
        var buffer: LPWSTR?
        let length = withUnsafeMutablePointer(to: &buffer) { pointer in
            pointer.withMemoryRebound(to: WCHAR.self, capacity: 1) {
                FormatMessageW(
                    DWORD(FORMAT_MESSAGE_ALLOCATE_BUFFER | FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS),
                    nil, code, 0, $0, 0, nil,
                )
            }
        }
        guard length > 0, let buffer else { return "Win32 error \(code)" }
        defer { LocalFree(buffer) }
        let text = String(decoding: UnsafeBufferPointer(start: buffer, count: Int(length)), as: UTF16.self)
        return text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// The Win32 spelling of a file system path: Foundation's file system
    /// representation ("C:\dir", "\\server\share\dir"), with any "\\?\"
    /// prefix of a drive or UNC path removed.
    public static func win32Path(_ path: String) -> String {
        let native = URL(fileURLWithPath: path).withUnsafeFileSystemRepresentation { $0.map { String(cString: $0) } }
        return VPhoneResources.win32Path(native ?? path)
    }

    /// Split a Win32 path into its parent (keeping a root's separator: "C:\"
    /// is the drive root, "C:" is not) and its last component.
    static func splitParent(_ path: String) -> (parent: String, leaf: String)? {
        var trimmed = Substring(path)
        while let last = trimmed.last, last == "\\" || last == "/", trimmed.count > 3 {
            trimmed = trimmed.dropLast()
        }
        guard let separator = trimmed.lastIndex(where: { $0 == "\\" || $0 == "/" }) else { return nil }
        let leaf = String(trimmed[trimmed.index(after: separator)...])
        guard !leaf.isEmpty else { return nil }
        return (String(trimmed[...separator]), leaf)
    }

    static func openRoot(_ path: String) -> (code: DWORD, handle: VPhoneWindowsHandle?, status: VPhoneWindowsFileStatus?) {
        guard !path.unicodeScalars.contains("\0") else { return (DWORD(ERROR_INVALID_NAME), nil, nil) }
        var handle: HANDLE?
        var info = winfs_info()
        let code = path.withCString(encodedAs: UTF16.self) { winfs_open_root($0, &handle, &info) }
        guard code == success, let handle else { return (code == success ? DWORD(ERROR_GEN_FAILURE) : code, nil, nil) }
        return (code, VPhoneWindowsHandle(handle), VPhoneWindowsFileStatus(info))
    }

    static func open(
        _ name: String,
        in directory: HANDLE,
        _ mode: winfs_open_mode,
    ) -> (code: DWORD, handle: VPhoneWindowsHandle?, status: VPhoneWindowsFileStatus?) {
        guard !name.unicodeScalars.contains("\0") else { return (DWORD(ERROR_INVALID_NAME), nil, nil) }
        var handle: HANDLE?
        var info = winfs_info()
        let code = name.withCString(encodedAs: UTF16.self) { winfs_open_at(directory, $0, mode, &handle, &info) }
        guard code == success, let handle else { return (code == success ? DWORD(ERROR_GEN_FAILURE) : code, nil, nil) }
        return (code, VPhoneWindowsHandle(handle), VPhoneWindowsFileStatus(info))
    }

    static func status(of handle: HANDLE) -> (code: DWORD, status: VPhoneWindowsFileStatus?) {
        var info = winfs_info()
        let code = winfs_query_info(handle, &info)
        return code == success ? (code, VPhoneWindowsFileStatus(info)) : (code, nil)
    }

    static func replace(_ source: HANDLE, in directory: HANDLE, named name: String) -> DWORD {
        guard !name.unicodeScalars.contains("\0") else { return DWORD(ERROR_INVALID_NAME) }
        return name.withCString(encodedAs: UTF16.self) { winfs_replace_at(source, directory, $0) }
    }

    static func publish(_ source: HANDLE, in directory: HANDLE, named name: String) -> DWORD {
        guard !name.unicodeScalars.contains("\0") else { return DWORD(ERROR_INVALID_NAME) }
        return name.withCString(encodedAs: UTF16.self) { winfs_publish_at(source, directory, $0) }
    }

    /// Every name in the directory, without "." and "..", in listing order.
    static func names(in directory: HANDLE) -> (code: DWORD, names: [String]) {
        var buffer = [WCHAR](repeating: 0, count: Int(WINFS_DIRECTORY_BATCH_UNITS))
        var names: [String] = []
        var restart = true
        while true {
            var used: DWORD = 0
            let code = buffer.withUnsafeMutableBufferPointer {
                winfs_read_directory(directory, restart, $0.baseAddress, DWORD($0.count), &used)
            }
            restart = false
            if code == DWORD(ERROR_NO_MORE_FILES) { return (success, names) }
            guard code == success else { return (code, []) }
            var start = 0
            for index in 0 ..< Int(used) where buffer[index] == 0 {
                names.append(String(decoding: buffer[start ..< index], as: UTF16.self))
                start = index + 1
            }
        }
    }

    /// The handle's current path ("C:\dir\file"), from the final path the
    /// kernel resolves for it.
    static func path(of handle: HANDLE) -> (code: DWORD, path: String?) {
        var capacity = Int(MAX_PATH)
        while true {
            var buffer = [WCHAR](repeating: 0, count: capacity)
            let length = Int(GetFinalPathNameByHandleW(handle, &buffer, DWORD(capacity), DWORD(FILE_NAME_NORMALIZED)))
            if length == 0 { return (GetLastError(), nil) }
            if length < capacity {
                return (success, VPhoneResources.win32Path(String(decoding: buffer[..<length], as: UTF16.self)))
            }
            guard capacity < 32768 else { return (DWORD(ERROR_FILENAME_EXCED_RANGE), nil) }
            capacity = min(max(length + 1, capacity * 2), 32768)
        }
    }

    static func read(_ handle: HANDLE, into buffer: UnsafeMutableRawBufferPointer) -> (code: DWORD, count: Int) {
        var count: DWORD = 0
        let wanted = DWORD(min(buffer.count, 1 << 30))
        guard ReadFile(handle, buffer.baseAddress, wanted, &count, nil) else {
            let code = GetLastError()
            // A pipe's writer closing is the end of the data, not an error.
            return code == DWORD(ERROR_BROKEN_PIPE) ? (success, 0) : (code, 0)
        }
        return (success, Int(count))
    }

    static func writeAll(_ handle: HANDLE, _ bytes: UnsafeRawBufferPointer) -> DWORD {
        var offset = 0
        while offset < bytes.count {
            var written: DWORD = 0
            let chunk = DWORD(min(bytes.count - offset, 1 << 30))
            guard WriteFile(handle, bytes.baseAddress! + offset, chunk, &written, nil) else { return GetLastError() }
            guard written > 0 else { return DWORD(ERROR_WRITE_FAULT) }
            offset += Int(written)
        }
        return success
    }

    static func readAll(_ handle: HANDLE, sizeHint: UInt64 = 0) -> (code: DWORD, data: Data) {
        var data = Data(capacity: Int(min(sizeHint, 1 << 32)))
        var buffer = [UInt8](repeating: 0, count: 1 << 20)
        while true {
            let (code, count) = buffer.withUnsafeMutableBytes { read(handle, into: $0) }
            guard code == success else { return (code, data) }
            if count == 0 { return (success, data) }
            data.append(contentsOf: buffer[0 ..< count])
        }
    }

    /// Copy from `input`'s current position to its end into `output`.
    static func copy(from input: HANDLE, to output: HANDLE) -> DWORD {
        var buffer = [UInt8](repeating: 0, count: 1 << 20)
        while true {
            let (code, count) = buffer.withUnsafeMutableBytes { read(input, into: $0) }
            guard code == success else { return code }
            if count == 0 { return success }
            let written = buffer.withUnsafeBytes { writeAll(output, UnsafeRawBufferPointer(rebasing: $0[0 ..< count])) }
            guard written == success else { return written }
        }
    }

    static func seek(_ handle: HANDLE, to offset: Int64) -> DWORD {
        var distance = LARGE_INTEGER()
        distance.QuadPart = offset
        return SetFilePointerEx(handle, distance, nil, DWORD(FILE_BEGIN)) ? success : GetLastError()
    }

    static func truncate(_ handle: HANDLE, to length: Int64) -> DWORD {
        let moved = seek(handle, to: length)
        guard moved == success else { return moved }
        return SetEndOfFile(handle) ? success : GetLastError()
    }

    static func flush(_ handle: HANDLE) -> DWORD {
        FlushFileBuffers(handle) ? success : GetLastError()
    }

    /// The one POSIX permission bit Windows has a native counterpart for: a
    /// mode without any write bit sets FILE_ATTRIBUTE_READONLY on a regular
    /// file. Every other bit (execute, set-ID, sticky, group/other split) has
    /// no meaning here; access is the ACL the entry inherited from its folder.
    /// The handle needs FILE_WRITE_ATTRIBUTES (every CREATE_FILE handle has it).
    static func applyReadOnly(_ handle: HANDLE, mode: UInt32) -> DWORD {
        guard mode & 0o222 == 0 else { return success }
        var basic = FILE_BASIC_INFO()
        guard GetFileInformationByHandleEx(handle, FileBasicInfo, &basic, DWORD(MemoryLayout<FILE_BASIC_INFO>.size)) else {
            return GetLastError()
        }
        basic.FileAttributes |= DWORD(FILE_ATTRIBUTE_READONLY)
        return SetFileInformationByHandle(handle, FileBasicInfo, &basic, DWORD(MemoryLayout<FILE_BASIC_INFO>.size))
            ? success : GetLastError()
    }

    /// Clear FILE_ATTRIBUTE_READONLY (the Windows counterpart of adding the
    /// write bits). The handle needs FILE_WRITE_ATTRIBUTES.
    static func clearReadOnly(_ handle: HANDLE) -> DWORD {
        var basic = FILE_BASIC_INFO()
        guard GetFileInformationByHandleEx(handle, FileBasicInfo, &basic, DWORD(MemoryLayout<FILE_BASIC_INFO>.size)) else {
            return GetLastError()
        }
        guard basic.FileAttributes & DWORD(FILE_ATTRIBUTE_READONLY) != 0 else { return success }
        basic.FileAttributes &= ~DWORD(FILE_ATTRIBUTE_READONLY)
        return SetFileInformationByHandle(handle, FileBasicInfo, &basic, DWORD(MemoryLayout<FILE_BASIC_INFO>.size))
            ? success : GetLastError()
    }

    static func delete(_ handle: HANDLE) -> DWORD {
        winfs_delete(handle)
    }

    /// Mark the existing regular file at `url` sparse (FSCTL_SET_SPARSE), so
    /// extending it with SetEndOfFile allocates nothing, as `ftruncate`
    /// does on APFS. The file is opened by path: callers use it on a file
    /// they have just created in a folder of their own.
    static func makeSparse(_ url: URL) throws {
        let path = win32Path(url.path)
        let handle = path.withCString(encodedAs: UTF16.self) {
            CreateFileW($0, DWORD(GENERIC_READ) | DWORD(GENERIC_WRITE), DWORD(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE),
                        nil, DWORD(OPEN_EXISTING), DWORD(FILE_FLAG_OPEN_REPARSE_POINT), nil)
        }
        guard let handle, handle != INVALID_HANDLE_VALUE else {
            throw VPhoneWindowsError("open", url.path, GetLastError())
        }
        defer { CloseHandle(handle) }
        var returned: DWORD = 0
        let setSparse: DWORD = 0x0009_00C4 // FSCTL_SET_SPARSE; CTL_CODE is a function-like macro
        guard DeviceIoControl(handle, setSparse, nil, 0, nil, 0, &returned, nil) else {
            throw VPhoneWindowsError("FSCTL_SET_SPARSE", url.path, GetLastError())
        }
    }

    /// One ReadFile or WriteFile at an absolute offset (the pread/pwrite
    /// counterpart; the OVERLAPPED offset is honored on synchronous handles).
    /// A read at or past the end of the file returns 0 bytes, not an error.
    static func transfer(
        _ handle: HANDLE,
        _ pointer: UnsafeMutableRawPointer,
        _ count: Int,
        at offset: Int64,
        writing: Bool,
    ) -> (code: DWORD, count: Int) {
        var overlapped = OVERLAPPED()
        overlapped.Offset = DWORD(truncatingIfNeeded: offset)
        overlapped.OffsetHigh = DWORD(truncatingIfNeeded: offset >> 32)
        var done: DWORD = 0
        let chunk = DWORD(min(count, 1 << 30))
        let succeeded = writing
            ? WriteFile(handle, pointer, chunk, &done, &overlapped)
            : ReadFile(handle, pointer, chunk, &done, &overlapped)
        guard succeeded else {
            let code = GetLastError()
            return (!writing && code == DWORD(ERROR_HANDLE_EOF)) ? (success, 0) : (code, 0)
        }
        return (success, Int(done))
    }

    /// The allocated ranges of `handle` in `start ..< limit`, sorted and
    /// merged, from FSCTL_QUERY_ALLOCATED_RANGES: the SEEK_DATA/SEEK_HOLE
    /// counterpart. A file that is not sparse is all data. `ranges` is nil
    /// when the file system cannot report ranges at all (FAT, some
    /// redirectors), which callers treat as all data.
    static func allocatedRanges(_ handle: HANDLE, from start: Int64 = 0, upTo limit: Int64)
        -> (code: DWORD, ranges: [Range<Int64>]?)
    {
        let queryAllocatedRanges: DWORD = 0x0009_40CF // FSCTL_QUERY_ALLOCATED_RANGES
        var ranges: [Range<Int64>] = []
        var offset = start
        while offset < limit {
            var query = FILE_ALLOCATED_RANGE_BUFFER()
            query.FileOffset.QuadPart = offset
            query.Length.QuadPart = limit - offset
            var output = [FILE_ALLOCATED_RANGE_BUFFER](repeating: FILE_ALLOCATED_RANGE_BUFFER(), count: 512)
            var returned: DWORD = 0
            let succeeded = output.withUnsafeMutableBytes { buffer in
                DeviceIoControl(handle, queryAllocatedRanges, &query, DWORD(MemoryLayout<FILE_ALLOCATED_RANGE_BUFFER>.size),
                                buffer.baseAddress, DWORD(buffer.count), &returned, nil)
            }
            let code = succeeded ? success : GetLastError()
            guard code == success || code == DWORD(ERROR_MORE_DATA) else {
                return code == DWORD(ERROR_INVALID_FUNCTION) ? (success, nil) : (code, nil)
            }
            let count = Int(returned) / MemoryLayout<FILE_ALLOCATED_RANGE_BUFFER>.size
            for range in output[..<count] {
                let lower = max(range.FileOffset.QuadPart, offset)
                let upper = min(range.FileOffset.QuadPart + range.Length.QuadPart, limit)
                guard lower < upper else { continue }
                if let last = ranges.last, last.upperBound == lower {
                    ranges[ranges.count - 1] = last.lowerBound ..< upper
                } else {
                    ranges.append(lower ..< upper)
                }
                offset = upper
            }
            guard code == DWORD(ERROR_MORE_DATA), count > 0 else { break }
        }
        return (success, ranges)
    }

    static func size(of handle: HANDLE) -> (code: DWORD, size: Int64) {
        var size = LARGE_INTEGER()
        return GetFileSizeEx(handle, &size) ? (success, size.QuadPart) : (GetLastError(), -1)
    }

    /// Opens an existing file by path (following links, as open(2) does),
    /// shared like every winfs handle.
    static func openPath(_ path: String, writable: Bool) -> (code: DWORD, handle: VPhoneWindowsHandle?) {
        let access = DWORD(GENERIC_READ) | (writable ? DWORD(GENERIC_WRITE) : 0)
        let handle = win32Path(path).withCString(encodedAs: UTF16.self) {
            CreateFileW($0, access, DWORD(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE), nil,
                        DWORD(OPEN_EXISTING), DWORD(FILE_ATTRIBUTE_NORMAL), nil)
        }
        guard let handle, handle != INVALID_HANDLE_VALUE else { return (GetLastError(), nil) }
        return (success, VPhoneWindowsHandle(handle))
    }

    // MARK: Path-level calls

    /// The entry at `path` itself, as `lstat` sees it: its folder is opened as
    /// a root and the last component relative to it, never following a
    /// reparse point there.
    public static func entryStatus(atPath path: String) -> (code: DWORD, status: VPhoneWindowsFileStatus?) {
        guard let (parent, leaf) = splitParent(win32Path(path)) else { return (DWORD(ERROR_INVALID_NAME), nil) }
        let root = openRoot(parent)
        guard let folder = root.handle else { return (root.code, nil) }
        let opened = open(leaf, in: folder.raw, WINFS_OPEN_ENTRY)
        return (opened.code, opened.status)
    }

    /// `renamex_np(RENAME_EXCL)`: MoveFileExW without
    /// MOVEFILE_REPLACE_EXISTING never replaces an existing destination
    /// (ERROR_ALREADY_EXISTS or ERROR_FILE_EXISTS).
    static func moveExclusive(_ source: String, to destination: String) -> DWORD {
        let moved = win32Path(source).withCString(encodedAs: UTF16.self) { from in
            win32Path(destination).withCString(encodedAs: UTF16.self) { MoveFileExW(from, $0, 0) }
        }
        return moved ? success : GetLastError()
    }

    static func isAlreadyExists(_ code: DWORD) -> Bool {
        code == DWORD(ERROR_ALREADY_EXISTS) || code == DWORD(ERROR_FILE_EXISTS)
    }

    /// `rmdir`: removes only an empty folder.
    static func removeEmptyDirectory(_ path: String) -> DWORD {
        win32Path(path).withCString(encodedAs: UTF16.self) { RemoveDirectoryW($0) } ? success : GetLastError()
    }

    /// `mkdir`: the new folder inherits its parent's ACL.
    static func createDirectory(_ path: String) -> DWORD {
        win32Path(path).withCString(encodedAs: UTF16.self) { CreateDirectoryW($0, nil) } ? success : GetLastError()
    }

    /// Replaces the file at `destination` with `staged` in one rename on the
    /// same volume (MoveFileExW with MOVEFILE_REPLACE_EXISTING, rename(2)
    /// semantics). FileManager.replaceItemAt is not implemented on Windows.
    static func replaceFile(at destination: URL, with staged: URL) throws {
        let moved = win32Path(staged.path).withCString(encodedAs: UTF16.self) { from in
            win32Path(destination.path).withCString(encodedAs: UTF16.self) {
                MoveFileExW(from, $0, DWORD(MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
            }
        }
        guard moved else { throw VPhoneWindowsError("replace", destination.path, GetLastError()) }
    }

    /// Replaces the folder at `destination` with `staged`. Windows cannot
    /// exchange two folders atomically, so the old folder is renamed aside
    /// first and `staged` renamed into place; when that second rename fails
    /// the old folder is renamed back. Only the moment between the two
    /// renames has no folder at `destination`. The old folder is deleted last.
    static func replaceDirectory(at destination: URL, with staged: URL) throws {
        let aside = destination.deletingLastPathComponent()
            .appendingPathComponent(".\(destination.lastPathComponent).old-\(UUID().uuidString)")
        let first = moveExclusive(destination.path, to: aside.path)
        guard first == success else { throw VPhoneWindowsError("move aside", destination.path, first) }
        let second = moveExclusive(staged.path, to: destination.path)
        guard second == success else {
            let restored = moveExclusive(aside.path, to: destination.path)
            throw VPhoneWindowsError(
                restored == success ? "replace" : "replace (the previous folder is left at \(aside.path))",
                destination.path, second,
            )
        }
        try FileManager.default.removeItem(at: aside)
    }
}

// MARK: - Lock files

/// The `flock(LOCK_EX)` counterpart: an exclusive LockFileEx byte-range lock
/// on the first byte of a lock file, opened relative to its folder without
/// following a reparse point. The kernel drops it when the handle closes,
/// including when the process exits.
public final class VPhoneWindowsFileLock: @unchecked Sendable {
    private var file: VPhoneWindowsHandle?
    /// The lock file as opened (regular, never a reparse point).
    public let status: VPhoneWindowsFileStatus

    private init(_ file: VPhoneWindowsHandle, status: VPhoneWindowsFileStatus) {
        self.file = file
        self.status = status
    }

    public enum Outcome {
        case locked(VPhoneWindowsFileLock)
        /// Another handle holds the lock (only when not waiting).
        case busy
        case failed(DWORD)
    }

    /// Opens (creating it when asked) the lock file `path` and takes the lock.
    static func acquire(_ path: String, create: Bool, wait: Bool) -> Outcome {
        guard let (parent, leaf) = VPhoneWindowsFiles.splitParent(VPhoneWindowsFiles.win32Path(path)) else {
            return .failed(DWORD(ERROR_INVALID_NAME))
        }
        let root = VPhoneWindowsFiles.openRoot(parent)
        guard let folder = root.handle else { return .failed(root.code) }
        var opened = VPhoneWindowsFiles.open(leaf, in: folder.raw, WINFS_OPEN_FILE_READ_WRITE)
        if create, opened.code == DWORD(ERROR_FILE_NOT_FOUND) {
            opened = VPhoneWindowsFiles.open(leaf, in: folder.raw, WINFS_CREATE_FILE)
            if VPhoneWindowsFiles.isAlreadyExists(opened.code) {
                opened = VPhoneWindowsFiles.open(leaf, in: folder.raw, WINFS_OPEN_FILE_READ_WRITE)
            }
        }
        guard let file = opened.handle, let status = opened.status else { return .failed(opened.code) }
        var overlapped = OVERLAPPED()
        let flags = DWORD(LOCKFILE_EXCLUSIVE_LOCK) | (wait ? 0 : DWORD(LOCKFILE_FAIL_IMMEDIATELY))
        guard LockFileEx(file.raw, flags, 0, 1, 0, &overlapped) else {
            let code = GetLastError()
            return code == DWORD(ERROR_LOCK_VIOLATION) ? .busy : .failed(code)
        }
        return .locked(VPhoneWindowsFileLock(file, status: status))
    }

    public func release() {
        guard let file else { return }
        var overlapped = OVERLAPPED()
        _ = UnlockFileEx(file.raw, 0, 1, 0, &overlapped)
        self.file = nil
    }

    deinit {
        release()
    }
}
#endif
