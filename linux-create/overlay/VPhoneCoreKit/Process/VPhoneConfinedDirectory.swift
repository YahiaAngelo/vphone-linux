// vphone-linux overlay: mountedFrom() through /proc/self/mountinfo.
// vphone-windows: a handle-anchored Windows implementation over Shims/WinSys (see "Windows").
#if os(Windows)
import WinSDK
import WinSys
#endif
import Darwin
import Foundation

// MARK: - Errors

public enum VPhoneConfinedDirectoryError: Error, CustomStringConvertible, Equatable {
    /// Empty, absolute, or containing an empty, `.` or `..` component.
    case invalidPath(String)
    case missing(String)
    case symbolicLink(String)
    case notDirectory(String)
    case notRegularFile(String)
    case crossesDevice(String)
    case hardLinked(String)
    case foreignOwner(String, uid_t)
    case unsupportedFileType(String)
    case changedDuringOpen(String)
    case system(String, Int32)
    #if os(Windows)
    /// A Win32 error code from the handle-anchored layer.
    case win32(String, UInt32)
    /// A POSIX operation Windows has no counterpart for, and why.
    case unsupported(String, String)
    /// vphone-windows: an SFTP server's answer for a remote directory (see
    /// VPhoneConfinedDirectory+Remote.swift).
    case remote(String, VPhoneSFTPError)
    #endif

    public var description: String {
        switch self {
        case let .invalidPath(path):
            "\(path) is not a plain relative path."
        case let .missing(path):
            "\(path) does not exist."
        case let .symbolicLink(path):
            "\(path) is a symbolic link or passes through one."
        case let .notDirectory(path):
            "\(path) is not a folder."
        case let .notRegularFile(path):
            "\(path) is not a regular file."
        case let .crossesDevice(path):
            "\(path) is on another volume."
        case let .hardLinked(path):
            "\(path) has more than one hard link."
        case let .foreignOwner(path, uid):
            "\(path) is owned by user ID \(uid), not the account that started the install."
        case let .unsupportedFileType(path):
            "\(path) is a device, socket or pipe."
        case let .changedDuringOpen(path):
            "\(path) changed while it was being opened."
        case let .system(path, code):
            "\(path): \(String(cString: strerror(code)))"
        #if os(Windows)
        case let .win32(path, code):
            "\(path): \(VPhoneWindowsFiles.message(for: code)) (Win32 error \(code))"
        case let .unsupported(path, reason):
            "\(path): not supported on Windows: \(reason)."
        case let .remote(path, error):
            "\(path): \(error)"
        #endif
        }
    }

    static func from(_ code: Int32, _ path: String) -> VPhoneConfinedDirectoryError {
        switch code {
        case ENOENT: .missing(path)
        case ELOOP: .symbolicLink(path)
        case ENOTDIR: .notDirectory(path)
        default: .system(path, code)
        }
    }

    #if os(Windows)
    static func fromWin32(_ code: UInt32, _ path: String) -> VPhoneConfinedDirectoryError {
        switch code {
        case DWORD(ERROR_FILE_NOT_FOUND), DWORD(ERROR_PATH_NOT_FOUND): .missing(path)
        case VPhoneWindowsFiles.reparsePointEncountered: .symbolicLink(path)
        case DWORD(ERROR_DIRECTORY): .notDirectory(path)
        case VPhoneWindowsFiles.directoryNotSupported: .notRegularFile(path)
        case DWORD(ERROR_INVALID_NAME), DWORD(ERROR_FILENAME_EXCED_RANGE): .invalidPath(path)
        default: .win32(path, code)
        }
    }
    #endif
}

#if os(Windows)
// MARK: - Windows

// vphone-windows: the same confinement over Win32 handles. Every open is
// winfs_open_at (Shims/WinSys) relative to a held directory handle: one
// validated component at a time, never following a reparse point (symbolic
// link, junction, mount point or any other tag), and a walk never leaves the
// volume. Where POSIX has a concept Windows lacks, the method says so:
// - Owners (uid/gid): Windows has no numeric owner. Every `owner:` or
//   `requireOwner:` argument other than nil throws `.unsupported`; nil keeps
//   the default, which on Windows is the ACL the entry inherits from its
//   folder (winfs never supplies a security descriptor).
// - Modes: only the write bits have a native counterpart. A new regular file
//   whose mode has no write bit gets FILE_ATTRIBUTE_READONLY; the rest of a
//   mode (execute, set-ID, group/other split) does not exist here. setMode
//   and setPermissions, which exist only to change those bits, throw.
// - Symbolic links: creating or reading one needs a privilege Windows grants
//   only to administrators or Developer Mode, and the tree may hold junctions
//   as well. Leaves that are reparse points are still removed or replaced as
//   themselves (never followed), but are not created, read or copied.
// - Clones: this layer does not clone blocks; `clone` reports false and
//   callers copy, as they do off APFS.
// - Remote directories: `remote(session:path:)` (VPhoneConfinedDirectory+Remote.swift)
//   opens a directory on a POSIX file system behind an SFTP server, where
//   owners, modes and symbolic links are real again. Such a directory (and a
//   file opened in it) has no Win32 handle: `handle` is INVALID_HANDLE_VALUE
//   and every method below hands over to the remote implementation first.

/// A regular file opened without following a reparse point, with the
/// identity of the handle itself rather than of a path.
public final class VPhoneConfinedFile: @unchecked Sendable {
    public let handle: HANDLE
    /// Volume serial number (the `st_dev` counterpart).
    public let device: UInt64
    public let status: VPhoneWindowsFileStatus
    public var size: Int64 { Int64(clamping: status.size) }

    init(handle: VPhoneWindowsHandle, status: VPhoneWindowsFileStatus) {
        owner = handle
        self.handle = handle.raw
        device = status.volume
        self.status = status
        remoteFile = nil
    }

    /// A file opened over SFTP; `handle` is INVALID_HANDLE_VALUE.
    init(remote file: VPhoneRemoteFile, status: VPhoneWindowsFileStatus) {
        owner = nil
        handle = INVALID_HANDLE_VALUE
        device = status.volume
        self.status = status
        remoteFile = file
    }

    /// The SFTP file behind a remote file; nil for a local one.
    let remoteFile: VPhoneRemoteFile?

    /// The whole file, read through this handle (never reopened by name). A
    /// remote file is read from its start.
    public func readToEnd() throws -> Data {
        if let remoteFile {
            return try VPhoneRemoteDirectory.mapped(remoteFile.path) {
                try remoteFile.session.readToEnd(remoteFile.handle, sizeHint: status.size)
            }
        }
        let (code, data) = VPhoneWindowsFiles.readAll(handle, sizeHint: status.size)
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32("open file", code)
        }
        return data
    }

    /// pread(2): one read of up to `buffer.count` bytes at `offset` through
    /// this handle; 0 at or past the end of the file. Windows moves a
    /// synchronous handle's position past a positioned read, which pread does
    /// not, so the position is put back: a later `readToEnd` still starts
    /// where it would have.
    public func read(into buffer: UnsafeMutableRawBufferPointer, at offset: Int64) throws -> Int {
        if let remoteFile {
            return try VPhoneRemoteDirectory.mapped(remoteFile.path) {
                try remoteFile.session.read(remoteFile.handle, at: UInt64(offset), into: buffer)
            }
        }
        guard let base = buffer.baseAddress, buffer.count > 0 else { return 0 }
        var position = LARGE_INTEGER()
        guard SetFilePointerEx(handle, LARGE_INTEGER(), &position, DWORD(FILE_CURRENT)) else {
            throw VPhoneConfinedDirectoryError.win32("read file", GetLastError())
        }
        let (code, count) = VPhoneWindowsFiles.transfer(handle, base, buffer.count, at: offset, writing: false)
        let restored = VPhoneWindowsFiles.seek(handle, to: position.QuadPart)
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32("read file", code)
        }
        guard restored == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32("read file", restored)
        }
        return count
    }

    private let owner: VPhoneWindowsHandle?
}

/// A directory held open by handle, for code that works inside a tree
/// someone else controls. See the Windows notes above and the POSIX
/// description below.
public final class VPhoneConfinedDirectory: @unchecked Sendable {
    public let handle: HANDLE
    /// Volume serial number (the `st_dev` counterpart).
    public let device: UInt64
    private let owner: VPhoneWindowsHandle?
    private let identity: VPhoneWindowsFileStatus
    /// The SFTP side of a remote directory; nil for a local one.
    let remoteDirectory: VPhoneRemoteDirectory?

    private init(adopting handle: VPhoneWindowsHandle, status: VPhoneWindowsFileStatus, name: String) throws {
        guard status.isDirectory else {
            throw VPhoneConfinedDirectoryError.notDirectory(name)
        }
        owner = handle
        self.handle = handle.raw
        device = status.volume
        identity = status
        remoteDirectory = nil
    }

    /// A remote directory; `handle` is INVALID_HANDLE_VALUE.
    init(remote directory: VPhoneRemoteDirectory) {
        owner = nil
        handle = INVALID_HANDLE_VALUE
        device = directory.device
        identity = directory.status
        remoteDirectory = directory
    }

    /// Open `path` as the confinement root. Only the last component is
    /// checked for a reparse point; use `pin` when the whole path matters.
    public convenience init(root path: String) throws {
        let opened = VPhoneWindowsFiles.openRoot(VPhoneWindowsFiles.win32Path(path))
        guard let handle = opened.handle, let status = opened.status else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, path)
        }
        try self.init(adopting: handle, status: status, name: path)
    }

    /// Open an absolute path ("X:\…" or "\\server\share\…") from its volume
    /// root one component at a time, refusing a reparse point anywhere in it.
    /// Volume changes cannot happen on the way down: a mounted folder is a
    /// reparse point and is refused.
    public static func pin(absolutePath: String, requireOwner owner: uid_t? = nil) throws -> VPhoneConfinedDirectory {
        if owner != nil {
            throw VPhoneConfinedDirectoryError.unsupported(
                absolutePath, "Windows has no numeric file owner; access is the folder's ACL",
            )
        }
        let path = VPhoneWindowsFiles.win32Path(absolutePath)
        let parts = path.split(whereSeparator: { $0 == "\\" || $0 == "/" }).map(String.init)
        let root: String
        let rest: ArraySlice<String>
        if path.hasPrefix(#"\\"#), parts.count >= 2 {
            root = #"\\"# + parts[0] + "\\" + parts[1] + "\\"
            rest = parts.dropFirst(2)
        } else if let first = parts.first, first.count == 2, first.hasSuffix(":"),
                  path.dropFirst(2).first.map({ $0 == "\\" || $0 == "/" }) == true
        {
            root = first + "\\"
            rest = parts.dropFirst()
        } else {
            throw VPhoneConfinedDirectoryError.invalidPath(absolutePath)
        }
        var current = try VPhoneConfinedDirectory(root: root)
        for component in rest {
            current = try current.openChild(component, create: false, sameDevice: true, path: absolutePath)
        }
        return current
    }

    // MARK: - Identity

    /// The directory's current path, as the kernel resolves the held handle
    /// (a remote directory: its absolute path on the server).
    public var path: String {
        get throws {
            if let remoteDirectory {
                return remoteDirectory.path
            }
            let resolved = VPhoneWindowsFiles.path(of: handle)
            guard let path = resolved.path else {
                throw VPhoneConfinedDirectoryError.win32("GetFinalPathNameByHandleW", resolved.code)
            }
            return path
        }
    }

    public func metadata() throws -> VPhoneWindowsFileStatus {
        if let remoteDirectory {
            return try remoteDirectory.metadata()
        }
        let queried = VPhoneWindowsFiles.status(of: handle)
        guard let status = queried.status else {
            throw VPhoneConfinedDirectoryError.win32(".", queried.code)
        }
        return status
    }

    /// The device a mounted volume came from. Windows mounts volumes on
    /// folders through mount-point reparse points, which this layer refuses
    /// to enter, so there is no mounted volume to name; SFTP reports no
    /// mount source either.
    public func mountedFrom() throws -> String {
        if remoteDirectory != nil {
            throw VPhoneConfinedDirectoryError.unsupported("mountedFrom", "SFTP reports no mount source")
        }
        throw VPhoneConfinedDirectoryError.unsupported(
            "mountedFrom", "volumes mounted on folders are reparse points, which are never entered",
        )
    }

    // MARK: - Walking

    /// Open a subdirectory, creating missing components when asked. A new
    /// folder inherits its parent's ACL; `mode` has no Windows counterpart
    /// for folders (see the notes above).
    public func directory(_ relative: String, create: Bool = false, mode: mode_t = 0o755) throws
        -> VPhoneConfinedDirectory
    {
        if let remoteDirectory {
            return try remoteDirectory.directory(relative, create: create, mode: mode).wrapped()
        }
        var current = self
        for component in try Self.components(of: relative) {
            current = try current.openChild(component, create: create, sameDevice: true, path: relative)
        }
        return current
    }

    /// The root of a volume mounted on the direct child `name`: refused, a
    /// folder mount point is a reparse point (see `mountedFrom`). A remote
    /// directory's child is a mounted volume when its file system ID differs.
    public func mountedVolume(_ name: String) throws -> VPhoneConfinedDirectory {
        if let remoteDirectory {
            return try remoteDirectory.mountedVolume(name).wrapped()
        }
        _ = try Self.components(of: name)
        throw VPhoneConfinedDirectoryError.unsupported(
            name, "volumes mounted on folders are reparse points, which are never entered",
        )
    }

    /// The directory holding `relative`'s last component, and that component.
    public func parent(of relative: String, create: Bool = false, mode: mode_t = 0o755) throws
        -> (directory: VPhoneConfinedDirectory, leaf: String)
    {
        if let remoteDirectory {
            let (directory, leaf) = try remoteDirectory.parent(of: relative, create: create, mode: mode)
            return (directory.wrapped(), leaf)
        }
        let components = try Self.components(of: relative)
        var current = self
        for component in components.dropLast() {
            current = try current.openChild(component, create: create, sameDevice: true, path: relative)
        }
        let leaf = components[components.count - 1]
        try Self.validate(leaf, path: relative)
        return (current, leaf)
    }

    /// The names in this directory, without `.` and `..`, sorted.
    public func entries() throws -> [String] {
        if let remoteDirectory {
            return try remoteDirectory.entries()
        }
        return try Self.entries(of: handle, path: ".")
    }

    // MARK: - Inspection

    /// The entry itself (a reparse point is not followed), or nil when it or
    /// a folder above it is absent. A reparse point above the leaf throws.
    public func status(_ relative: String) throws -> VPhoneWindowsFileStatus? {
        if let remoteDirectory {
            return try remoteDirectory.status(relative)
        }
        let parent: (directory: VPhoneConfinedDirectory, leaf: String)
        do {
            parent = try self.parent(of: relative)
        } catch VPhoneConfinedDirectoryError.missing {
            return nil
        }
        let opened = VPhoneWindowsFiles.open(parent.leaf, in: parent.directory.handle, WINFS_OPEN_ENTRY)
        guard let status = opened.status else {
            if Self.isMissing(opened.code) {
                return nil
            }
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, relative)
        }
        return status
    }

    public func exists(_ relative: String) throws -> Bool {
        try status(relative) != nil
    }

    /// True for a reparse point of any tag (symbolic link, junction, ...).
    public func isSymlink(_ relative: String) throws -> Bool {
        try status(relative)?.isReparsePoint ?? false
    }

    public func isDirectory(_ relative: String) throws -> Bool {
        try status(relative)?.isDirectory ?? false
    }

    public func isRegularFile(_ relative: String) throws -> Bool {
        try status(relative)?.isRegularFile ?? false
    }

    /// Nil when `relative` is absent or not a reparse point. A reparse
    /// point's target is not read on Windows (see the notes above); a remote
    /// symbolic link's is.
    public func readLink(_ relative: String) throws -> String? {
        if let remoteDirectory {
            return try remoteDirectory.readLink(relative)
        }
        guard try isSymlink(relative) else { return nil }
        throw VPhoneConfinedDirectoryError.unsupported(relative, "reparse point targets are not read")
    }

    // MARK: - Reading

    /// Open a regular file for reading. A reparse point is refused, and so is
    /// a file with a second hard link when asked: a hard link planted in a
    /// caller's folder could otherwise hand over another account's file.
    public func openRegularFile(
        _ relative: String,
        requireOwner owner: uid_t? = nil,
        requireSingleLink: Bool = false,
    ) throws -> VPhoneConfinedFile {
        if let remoteDirectory {
            return try remoteDirectory.openRegularFile(relative, requireOwner: owner, requireSingleLink: requireSingleLink)
        }
        if owner != nil {
            throw VPhoneConfinedDirectoryError.unsupported(
                relative, "Windows has no numeric file owner; access is the file's ACL",
            )
        }
        let (directory, leaf) = try parent(of: relative)
        let opened = VPhoneWindowsFiles.open(leaf, in: directory.handle, WINFS_OPEN_FILE_READ)
        guard let handle = opened.handle, let status = opened.status else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, relative)
        }
        if requireSingleLink, status.linkCount != 1 {
            throw VPhoneConfinedDirectoryError.hardLinked(relative)
        }
        return VPhoneConfinedFile(handle: handle, status: status)
    }

    public func readData(_ relative: String) throws -> Data {
        if let remoteDirectory {
            return try remoteDirectory.readData(relative)
        }
        let file = try openRegularFile(relative)
        let (code, data) = VPhoneWindowsFiles.readAll(file.handle, sizeHint: file.status.size)
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32(relative, code)
        }
        return data
    }

    /// True when `relative` is still the file `file` was opened from.
    public func refersTo(_ relative: String, file: VPhoneConfinedFile) throws -> Bool {
        if remoteDirectory != nil || file.remoteFile != nil {
            return try mixedRefersTo(relative, file: file)
        }
        guard let status = try status(relative) else { return false }
        return status.isRegularFile && status.isSameFile(as: file.status)
    }

    // MARK: - Writing

    /// Atomically install `data` at `relative`: a new file beside it, then a
    /// rename over it. The rename replaces a reparse point at the leaf as
    /// itself; it never writes through one.
    public func writeFile(
        _ relative: String,
        contents data: Data,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)? = nil,
    ) throws {
        if let remoteDirectory {
            return try remoteDirectory.writeFile(relative, contents: data, mode: mode, owner: owner)
        }
        try install(relative, mode: mode, owner: owner) { file in
            let code = data.withUnsafeBytes { VPhoneWindowsFiles.writeAll(file, $0) }
            guard code == VPhoneWindowsFiles.success else {
                throw VPhoneConfinedDirectoryError.win32(relative, code)
            }
        }
    }

    /// Replace the contents of the regular file at `relative` in place; every
    /// hard link to it gets `data` too.
    public func overwriteFile(_ relative: String, contents data: Data) throws {
        if let remoteDirectory {
            return try remoteDirectory.overwriteFile(relative, contents: data)
        }
        let (directory, leaf) = try parent(of: relative)
        let opened = VPhoneWindowsFiles.open(leaf, in: directory.handle, WINFS_OPEN_FILE_READ_WRITE)
        guard let file = opened.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, relative)
        }
        var code = VPhoneWindowsFiles.truncate(file.raw, to: 0)
        if code == VPhoneWindowsFiles.success {
            code = data.withUnsafeBytes { VPhoneWindowsFiles.writeAll(file.raw, $0) }
        }
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32(relative, code)
        }
    }

    /// Atomically install a copy of the regular file at `source`. The source
    /// is a trusted host file; its last component still must not be a
    /// reparse point.
    public func replaceFile(
        _ relative: String,
        fromFileAt source: URL,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)? = nil,
    ) throws {
        if let remoteDirectory {
            return try remoteDirectory.replaceFile(relative, fromFileAt: source, mode: mode, owner: owner)
        }
        let input = try Self.openHostFile(source)
        try install(relative, mode: mode, owner: owner) { file in
            let code = VPhoneWindowsFiles.copy(from: input.raw, to: file)
            guard code == VPhoneWindowsFiles.success else {
                throw VPhoneConfinedDirectoryError.win32(relative, code)
            }
        }
    }

    /// Copy the regular file `source` to `destination`, in this directory or
    /// in `target`. The destination must not exist yet. The copy inherits
    /// the destination folder's ACL; a read-only source stays read-only.
    public func copyFile(from source: String, to destination: String, in target: VPhoneConfinedDirectory? = nil) throws {
        if remoteDirectory != nil || target?.remoteDirectory != nil {
            return try mixedCopyFile(from: source, to: destination, in: target ?? self)
        }
        let input = try openRegularFile(source)
        let (directory, leaf) = try (target ?? self).parent(of: destination)
        let created = VPhoneWindowsFiles.open(leaf, in: directory.handle, WINFS_CREATE_FILE)
        guard let output = created.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, destination)
        }
        var code = VPhoneWindowsFiles.copy(from: input.handle, to: output.raw)
        if code == VPhoneWindowsFiles.success, input.status.attributes & DWORD(FILE_ATTRIBUTE_READONLY) != 0 {
            code = VPhoneWindowsFiles.applyReadOnly(output.raw, mode: 0o444)
        }
        guard code == VPhoneWindowsFiles.success else {
            _ = VPhoneWindowsFiles.delete(output.raw)
            throw VPhoneConfinedDirectoryError.win32(destination, code)
        }
    }

    /// Block cloning is not done through this layer on Windows: always
    /// false, so the caller copies (its documented fallback).
    public func clone(_ file: VPhoneConfinedFile, to relative: String) throws -> Bool {
        _ = try parent(of: relative)
        return false
    }

    /// Stream an already verified open file into a new file in this directory.
    public func copy(_ file: VPhoneConfinedFile, to relative: String, mode: mode_t = 0o600) throws {
        if remoteDirectory != nil || file.remoteFile != nil {
            return try mixedCopy(file, to: relative, mode: mode)
        }
        let (directory, leaf) = try parent(of: relative)
        let created = VPhoneWindowsFiles.open(leaf, in: directory.handle, WINFS_CREATE_FILE)
        guard let output = created.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, relative)
        }
        var code = VPhoneWindowsFiles.seek(file.handle, to: 0)
        if code == VPhoneWindowsFiles.success {
            code = VPhoneWindowsFiles.copy(from: file.handle, to: output.raw)
        }
        if code == VPhoneWindowsFiles.success {
            code = VPhoneWindowsFiles.applyReadOnly(output.raw, mode: mode)
        }
        guard code == VPhoneWindowsFiles.success else {
            _ = VPhoneWindowsFiles.delete(output.raw)
            throw VPhoneConfinedDirectoryError.win32(relative, code)
        }
    }

    /// Creating a symbolic link is refused on Windows (see the notes above);
    /// a remote directory replaces whatever is at `relative` with one.
    public func createSymlink(target: String, at relative: String) throws {
        if let remoteDirectory {
            return try remoteDirectory.createSymlink(target: target, at: relative)
        }
        _ = try parent(of: relative)
        throw VPhoneConfinedDirectoryError.unsupported(
            relative, "symbolic links need SeCreateSymbolicLinkPrivilege or Developer Mode",
        )
    }

    /// Rename between two leaves, in this directory or into `target`,
    /// replacing an existing non-directory destination as rename(2) does.
    public func rename(_ source: String, to destination: String, in target: VPhoneConfinedDirectory? = nil) throws {
        if remoteDirectory != nil || target?.remoteDirectory != nil {
            return try mixedRename(source, to: destination, in: target ?? self)
        }
        let from = try parent(of: source)
        let to = try (target ?? self).parent(of: destination)
        let opened = VPhoneWindowsFiles.open(from.leaf, in: from.directory.handle, WINFS_OPEN_ENTRY_FOR_DELETE)
        guard let entry = opened.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, source)
        }
        let code = VPhoneWindowsFiles.replace(entry.raw, in: to.directory.handle, named: to.leaf)
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.fromWin32(code, source)
        }
    }

    /// linkat(2): a second name `destination` (in this directory or in
    /// `target`) for the regular file `source`, never replacing an entry. The
    /// source is opened without following a reparse point and the link made
    /// on that handle (winfs_link_at), so the name linked is the file checked.
    public func link(_ source: String, to destination: String, in target: VPhoneConfinedDirectory? = nil) throws {
        if remoteDirectory != nil || target?.remoteDirectory != nil {
            return try mixedLink(source, to: destination, in: target ?? self)
        }
        let from = try parent(of: source)
        let to = try (target ?? self).parent(of: destination)
        let opened = VPhoneWindowsFiles.open(from.leaf, in: from.directory.handle, WINFS_OPEN_ENTRY_FOR_DELETE)
        guard let file = opened.handle, let status = opened.status else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, source)
        }
        guard status.isRegularFile else {
            throw status.isReparsePoint
                ? VPhoneConfinedDirectoryError.symbolicLink(source) : VPhoneConfinedDirectoryError.notRegularFile(source)
        }
        let code = to.leaf.withCString(encodedAs: UTF16.self) { winfs_link_at(file.raw, to.directory.handle, $0) }
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.fromWin32(code, destination)
        }
    }

    /// POSIX permission bits do not exist on Windows (see the notes above);
    /// a remote directory sets them without following a link at the leaf.
    public func setMode(_ relative: String, _ mode: mode_t) throws {
        if let remoteDirectory {
            return try remoteDirectory.setMode(relative, mode)
        }
        _ = try parent(of: relative)
        throw VPhoneConfinedDirectoryError.unsupported(relative, "POSIX modes do not exist; access is the ACL")
    }

    /// POSIX permission bits and owners do not exist on Windows; a remote
    /// directory changes its own (owner first, then mode).
    public func setPermissions(mode: mode_t, owner: (uid: uid_t, gid: gid_t)? = nil) throws {
        if let remoteDirectory {
            return try remoteDirectory.setPermissions(mode: mode, owner: owner)
        }
        throw VPhoneConfinedDirectoryError.unsupported(
            (try? path) ?? ".", "POSIX modes and owners do not exist; access is the ACL",
        )
    }

    /// Numeric owners do not exist on Windows; a remote directory sets them
    /// without following a link at the leaf.
    public func setOwner(_ relative: String, uid: uid_t, gid: gid_t) throws {
        if let remoteDirectory {
            return try remoteDirectory.setOwner(relative, uid: uid, gid: gid)
        }
        _ = try parent(of: relative)
        throw VPhoneConfinedDirectoryError.unsupported(relative, "Windows has no numeric file owner")
    }

    // MARK: - Removal

    /// Remove `relative` and everything below it without following a reparse
    /// point: one is removed as itself. Absent is not an error. Returns the
    /// allocated bytes of what was removed; a file with a second hard link
    /// frees nothing and counts as nothing.
    @discardableResult
    public func removeItem(_ relative: String) throws -> UInt64 {
        if let remoteDirectory {
            return try remoteDirectory.removeItem(relative)
        }
        let parent: (directory: VPhoneConfinedDirectory, leaf: String)
        do {
            parent = try self.parent(of: relative)
        } catch VPhoneConfinedDirectoryError.missing {
            return 0
        }
        return try Self.removeEntry(in: parent.directory.handle, named: parent.leaf, device: device, path: relative)
    }

    // MARK: - Tree copy

    /// Copy the contents of `source` into a new folder `relative` (its parents
    /// are created as needed; the folder itself must not exist). The source
    /// is walked by handle; reparse points are refused (see the notes above)
    /// and nothing on another volume is entered. Owners do not exist on
    /// Windows, so `requireSourceOwner` and `owner` must be nil; there are no
    /// set-ID bits for `clearSetID` to drop. Read-only files stay read-only.
    public func copyTree(
        from source: VPhoneConfinedDirectory,
        to relative: String,
        requireSourceOwner sourceOwner: uid_t? = nil,
        owner: (uid: uid_t, gid: gid_t)? = nil,
        clearSetID: Bool = true,
    ) throws {
        if remoteDirectory != nil || source.remoteDirectory != nil {
            return try mixedCopyTree(
                from: source, to: relative, requireSourceOwner: sourceOwner, owner: owner, clearSetID: clearSetID,
            )
        }
        if sourceOwner != nil || owner != nil {
            throw VPhoneConfinedDirectoryError.unsupported(relative, "Windows has no numeric file owner")
        }
        let (directory, leaf) = try parent(of: relative, create: true)
        let created = VPhoneWindowsFiles.open(leaf, in: directory.handle, WINFS_CREATE_DIRECTORY)
        guard let destination = created.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, relative)
        }
        try TreeCopy(sourceDevice: source.device).copyContents(of: source.handle, into: destination.raw, path: relative)
    }

    // MARK: - Internals

    /// Split a relative path, refusing anything that could leave the root.
    /// Only "/" separates components; a "\" is refused by the name rules.
    static func components(of relative: String) throws -> [String] {
        guard !relative.isEmpty, !relative.hasPrefix("/"), !relative.contains("\0") else {
            throw VPhoneConfinedDirectoryError.invalidPath(relative)
        }
        let components = relative.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard components.allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." }) else {
            throw VPhoneConfinedDirectoryError.invalidPath(relative)
        }
        return components
    }

    /// The winfs name rules: no "\", ":" streams, DOS device names, trailing
    /// dots or spaces, or unpaired surrogates.
    static func validate(_ name: String, path: String) throws {
        let code = name.withCString(encodedAs: UTF16.self) { winfs_validate_name($0) }
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.invalidPath(path)
        }
    }

    static func isMissing(_ code: DWORD) -> Bool {
        code == DWORD(ERROR_FILE_NOT_FOUND) || code == DWORD(ERROR_PATH_NOT_FOUND)
    }

    private func openChild(
        _ name: String,
        create: Bool,
        sameDevice: Bool,
        path: String,
    ) throws -> VPhoneConfinedDirectory {
        try Self.validate(name, path: path)
        var opened = VPhoneWindowsFiles.open(name, in: handle, create ? WINFS_CREATE_DIRECTORY : WINFS_OPEN_DIRECTORY)
        if create, opened.code == DWORD(ERROR_ALREADY_EXISTS) {
            opened = VPhoneWindowsFiles.open(name, in: handle, WINFS_OPEN_DIRECTORY)
        }
        guard let child = opened.handle, let status = opened.status else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, path)
        }
        let directory = try VPhoneConfinedDirectory(adopting: child, status: status, name: path)
        if sameDevice, directory.device != device {
            throw VPhoneConfinedDirectoryError.crossesDevice(path)
        }
        return directory
    }

    static func entries(of handle: HANDLE, path: String) throws -> [String] {
        let listed = VPhoneWindowsFiles.names(in: handle)
        guard listed.code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32(path, listed.code)
        }
        return listed.names.sorted()
    }

    /// A host file outside any confinement root: its folder is opened as a
    /// root and the file relative to it, so the last component is never a
    /// reparse point.
    static func openHostFile(_ url: URL) throws -> VPhoneWindowsHandle {
        let path = VPhoneWindowsFiles.win32Path(url.path)
        guard let (parent, leaf) = VPhoneWindowsFiles.splitParent(path) else {
            throw VPhoneConfinedDirectoryError.invalidPath(url.path)
        }
        let root = VPhoneWindowsFiles.openRoot(parent)
        guard let directory = root.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(root.code, url.path)
        }
        let opened = VPhoneWindowsFiles.open(leaf, in: directory.raw, WINFS_OPEN_FILE_READ)
        guard let file = opened.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, url.path)
        }
        return file
    }

    private func install(
        _ relative: String,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)?,
        write: (HANDLE) throws -> Void,
    ) throws {
        if owner != nil {
            throw VPhoneConfinedDirectoryError.unsupported(relative, "Windows has no numeric file owner")
        }
        let (directory, leaf) = try parent(of: relative)
        let temporary = ".\(leaf).tmp-\(UUID().uuidString)"
        let created = VPhoneWindowsFiles.open(temporary, in: directory.handle, WINFS_CREATE_FILE)
        guard let file = created.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, relative)
        }
        var installed = false
        defer {
            if !installed {
                _ = VPhoneWindowsFiles.delete(file.raw)
            }
        }
        try write(file.raw)
        var code = VPhoneWindowsFiles.applyReadOnly(file.raw, mode: mode)
        if code == VPhoneWindowsFiles.success {
            code = VPhoneWindowsFiles.flush(file.raw)
        }
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32(relative, code)
        }
        code = VPhoneWindowsFiles.replace(file.raw, in: directory.handle, named: leaf)
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.fromWin32(code, relative)
        }
        installed = true
    }

    private static func removeEntry(in parent: HANDLE, named name: String, device: UInt64, path: String) throws -> UInt64 {
        let opened = VPhoneWindowsFiles.open(name, in: parent, WINFS_OPEN_ENTRY_FOR_DELETE)
        guard let entry = opened.handle, let status = opened.status else {
            if isMissing(opened.code) {
                return 0
            }
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, path)
        }
        var removed: UInt64 = 0
        if status.isDirectory {
            guard status.volume == device else {
                throw VPhoneConfinedDirectoryError.crossesDevice(path)
            }
            let listing = VPhoneWindowsFiles.open(name, in: parent, WINFS_OPEN_DIRECTORY)
            guard let child = listing.handle, let childStatus = listing.status else {
                throw VPhoneConfinedDirectoryError.fromWin32(listing.code, path)
            }
            guard childStatus.isSameFile(as: status) else {
                throw VPhoneConfinedDirectoryError.changedDuringOpen(path)
            }
            removed = status.allocatedSize
            for entry in try entries(of: child.raw, path: path) {
                removed += try removeEntry(in: child.raw, named: entry, device: device, path: "\(path)/\(entry)")
            }
        } else {
            removed = status.linkCount <= 1 ? status.allocatedSize : 0
        }
        let code = VPhoneWindowsFiles.delete(entry.raw)
        guard code == VPhoneWindowsFiles.success || isMissing(code) else {
            throw VPhoneConfinedDirectoryError.fromWin32(code, path)
        }
        return removed
    }
}

// MARK: - Tree copy

private struct TreeCopy {
    let sourceDevice: UInt64

    func copyContents(of source: HANDLE, into destination: HANDLE, path: String) throws {
        for name in try VPhoneConfinedDirectory.entries(of: source, path: path) {
            let entryPath = "\(path)/\(name)"
            try VPhoneConfinedDirectory.validate(name, path: entryPath)
            let described = VPhoneWindowsFiles.open(name, in: source, WINFS_OPEN_ENTRY)
            guard let metadata = described.status else {
                throw VPhoneConfinedDirectoryError.fromWin32(described.code, entryPath)
            }
            switch metadata.kind {
            case .directory:
                try copyDirectory(name, from: source, into: destination, metadata: metadata, path: entryPath)
            case .regular:
                try copyFile(name, from: source, into: destination, metadata: metadata, path: entryPath)
            case .reparsePoint:
                throw VPhoneConfinedDirectoryError.unsupported(entryPath, "reparse points are not copied")
            case .special:
                throw VPhoneConfinedDirectoryError.unsupportedFileType(entryPath)
            }
        }
    }

    private func copyDirectory(
        _ name: String,
        from source: HANDLE,
        into destination: HANDLE,
        metadata: VPhoneWindowsFileStatus,
        path: String,
    ) throws {
        guard metadata.volume == sourceDevice else {
            throw VPhoneConfinedDirectoryError.crossesDevice(path)
        }
        let input = try open(name, in: source, mode: WINFS_OPEN_DIRECTORY, like: metadata, path: path)
        let created = VPhoneWindowsFiles.open(name, in: destination, WINFS_CREATE_DIRECTORY)
        guard let output = created.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, path)
        }
        try copyContents(of: input.raw, into: output.raw, path: path)
    }

    private func copyFile(
        _ name: String,
        from source: HANDLE,
        into destination: HANDLE,
        metadata: VPhoneWindowsFileStatus,
        path: String,
    ) throws {
        let input = try open(name, in: source, mode: WINFS_OPEN_FILE_READ, like: metadata, path: path)
        let created = VPhoneWindowsFiles.open(name, in: destination, WINFS_CREATE_FILE)
        guard let output = created.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, path)
        }
        var code = VPhoneWindowsFiles.copy(from: input.raw, to: output.raw)
        if code == VPhoneWindowsFiles.success, metadata.attributes & DWORD(FILE_ATTRIBUTE_READONLY) != 0 {
            code = VPhoneWindowsFiles.applyReadOnly(output.raw, mode: 0o444)
        }
        guard code == VPhoneWindowsFiles.success else {
            throw VPhoneConfinedDirectoryError.win32(path, code)
        }
    }

    /// Open a source entry with the type-constrained mode and confirm it is
    /// still the file the ENTRY open described.
    private func open(
        _ name: String,
        in source: HANDLE,
        mode: winfs_open_mode,
        like metadata: VPhoneWindowsFileStatus,
        path: String,
    ) throws -> VPhoneWindowsHandle {
        let opened = VPhoneWindowsFiles.open(name, in: source, mode)
        guard let handle = opened.handle, let status = opened.status else {
            throw VPhoneConfinedDirectoryError.fromWin32(opened.code, path)
        }
        guard status.isSameFile(as: metadata) else {
            throw VPhoneConfinedDirectoryError.changedDuringOpen(path)
        }
        return handle
    }
}

#else

// MARK: - VPhoneConfinedFile

/// A regular file opened without following a symbolic link, with the
/// metadata of the descriptor itself rather than of a path.
public final class VPhoneConfinedFile: Sendable {
    public let descriptor: Int32
    public let device: dev_t
    public let inode: ino_t
    public let owner: uid_t
    public let group: gid_t
    public let mode: mode_t
    public let size: off_t

    init(descriptor: Int32, metadata: stat) {
        self.descriptor = descriptor
        device = metadata.st_dev
        inode = metadata.st_ino
        owner = metadata.st_uid
        group = metadata.st_gid
        mode = metadata.st_mode
        size = metadata.st_size
    }

    deinit {
        close(descriptor)
    }
}

// MARK: - VPhoneConfinedDirectory

/// A directory held open by descriptor, for root code that works inside a
/// tree someone else controls: a caller's 0777 VM folder, or a guest volume
/// mounted from an untrusted Disk.img.
///
/// A path check followed by a path-based write is a race, and a path-based
/// write follows every symbolic link on the way. So nothing here goes by
/// path. Every relative path is walked one component at a time with
/// `openat(O_NOFOLLOW)` from the held descriptor, a symbolic link anywhere
/// on the way is refused, and the final operation is an `*at()` call on the
/// parent's descriptor. A symbolic link at the leaf is removed or replaced,
/// never followed. Walks never leave the volume the directory was opened on,
/// so a folder mounted inside the tree cannot redirect them either.
public final class VPhoneConfinedDirectory: Sendable {
    public let descriptor: Int32
    public let device: dev_t

    private init(adopting descriptor: Int32, name: String) throws {
        var metadata = stat()
        guard fstat(descriptor, &metadata) == 0 else {
            let code = errno
            close(descriptor)
            throw VPhoneConfinedDirectoryError.from(code, name)
        }
        guard metadata.st_mode & S_IFMT == S_IFDIR else {
            close(descriptor)
            throw VPhoneConfinedDirectoryError.notDirectory(name)
        }
        self.descriptor = descriptor
        device = metadata.st_dev
    }

    /// Open `path` as the confinement root. Only the last component is
    /// checked for a symbolic link; use `pin` when the whole path matters.
    public convenience init(root path: String) throws {
        let descriptor = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard descriptor >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        try self.init(adopting: descriptor, name: path)
    }

    deinit {
        close(descriptor)
    }

    /// Open an absolute, canonical path from `/` one component at a time,
    /// refusing a symbolic link anywhere in it. Pass a `realpath` result.
    /// Volume changes are allowed on the way down (the Data volume, external
    /// disks), but not below the returned directory.
    public static func pin(absolutePath: String, requireOwner owner: uid_t? = nil) throws -> VPhoneConfinedDirectory {
        guard absolutePath.hasPrefix("/"), !absolutePath.contains("\0") else {
            throw VPhoneConfinedDirectoryError.invalidPath(absolutePath)
        }
        var current = try VPhoneConfinedDirectory(root: "/")
        for component in absolutePath.split(separator: "/").map(String.init) {
            guard component != ".", component != ".." else {
                throw VPhoneConfinedDirectoryError.invalidPath(absolutePath)
            }
            current = try current.openChild(component, create: false, mode: 0, sameDevice: false, path: absolutePath)
        }
        if let owner {
            let metadata = try current.metadata()
            guard metadata.st_uid == owner else {
                throw VPhoneConfinedDirectoryError.foreignOwner(absolutePath, metadata.st_uid)
            }
        }
        return current
    }

    // MARK: - Identity

    /// The directory's current path from `F_GETPATH`, for handing a verified
    /// location to a subprocess. It is only as stable as the tree above it:
    /// use it for directories nobody else can rename.
    public var path: String {
        get throws {
            var buffer = [CChar](repeating: 0, count: Int(MAXPATHLEN))
            // vphone-linux: read the fd's path from procfs directly. The
            // VLDarwin fcntl(F_GETPATH) shim is the same primitive, but sshfs
            // descriptors have returned EINVAL through the overload.
            let n = readlink("/proc/self/fd/\(descriptor)", &buffer, buffer.count - 1)
            guard n >= 0 else {
                throw VPhoneConfinedDirectoryError.system("F_GETPATH", errno)
            }
            buffer[n] = 0
            let bytes = buffer.prefix { $0 != 0 }.map { UInt8(bitPattern: $0) }
            return String(decoding: bytes, as: UTF8.self)
        }
    }

    public func metadata() throws -> stat {
        var metadata = stat()
        guard fstat(descriptor, &metadata) == 0 else {
            throw VPhoneConfinedDirectoryError.system(".", errno)
        }
        return metadata
    }

    public func fileSystemStatus() throws -> statfs {
        var status = statfs()
        guard fstatfs(descriptor, &status) == 0 else {
            throw VPhoneConfinedDirectoryError.system(".", errno)
        }
        return status
    }

    /// The device a mounted volume came from, such as `/dev/disk5s1`.
    public func mountedFrom() throws -> String {
        // vphone-linux: Linux statfs has no f_mntfromname; find the mount whose device
        // matches this directory's in /proc/self/mountinfo (field 3 is "major:minor", the
        // source is the second field after the " - " separator).
        let info = try metadata()
        let major = ((info.st_dev >> 8) & 0xfff) | ((info.st_dev >> 32) & ~0xfff)
        let minor = (info.st_dev & 0xff) | ((info.st_dev >> 12) & ~0xff)
        let wanted = "\(major):\(minor)"
        let table = (try? String(contentsOfFile: "/proc/self/mountinfo", encoding: .utf8)) ?? ""
        for line in table.split(separator: "\n") {
            let fields = line.split(separator: " ")
            guard fields.count > 2, fields[2] == wanted,
                  let dash = fields.firstIndex(of: "-"), fields.count > dash + 2 else { continue }
            return String(fields[dash + 2])
        }
        throw VPhoneConfinedDirectoryError.system("mountinfo", ENOENT)
    }

    // MARK: - Walking

    /// Open a subdirectory, creating missing components when asked.
    public func directory(_ relative: String, create: Bool = false, mode: mode_t = 0o755) throws
        -> VPhoneConfinedDirectory
    {
        var current = self
        for component in try Self.components(of: relative) {
            current = try current.openChild(component, create: create, mode: mode, sameDevice: true, path: relative)
        }
        return current
    }

    /// Open the root of a volume mounted on the direct child `name`. This is
    /// the one walk that expects the device to change; check `mountedFrom()`.
    public func mountedVolume(_ name: String) throws -> VPhoneConfinedDirectory {
        let components = try Self.components(of: name)
        guard components.count == 1 else {
            throw VPhoneConfinedDirectoryError.invalidPath(name)
        }
        let volume = try openChild(name, create: false, mode: 0, sameDevice: false, path: name)
        guard volume.device != device else {
            throw VPhoneConfinedDirectoryError.missing("a volume mounted on \(name)")
        }
        return volume
    }

    /// The directory holding `relative`'s last component, and that component.
    public func parent(of relative: String, create: Bool = false, mode: mode_t = 0o755) throws
        -> (directory: VPhoneConfinedDirectory, leaf: String)
    {
        let components = try Self.components(of: relative)
        var current = self
        for component in components.dropLast() {
            current = try current.openChild(component, create: create, mode: mode, sameDevice: true, path: relative)
        }
        return (current, components[components.count - 1])
    }

    /// The names in this directory, without `.` and `..`, sorted.
    public func entries() throws -> [String] {
        try Self.entries(of: descriptor, path: ".")
    }

    // MARK: - Inspection

    /// `lstat` of `relative`, or nil when it or a folder above it is absent.
    /// A symbolic link above the leaf still throws.
    public func status(_ relative: String) throws -> stat? {
        let parent: (directory: VPhoneConfinedDirectory, leaf: String)
        do {
            parent = try self.parent(of: relative)
        } catch VPhoneConfinedDirectoryError.missing {
            return nil
        }
        var metadata = stat()
        guard fstatat(parent.directory.descriptor, parent.leaf, &metadata, AT_SYMLINK_NOFOLLOW) == 0 else {
            if errno == ENOENT {
                return nil
            }
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        return metadata
    }

    public func exists(_ relative: String) throws -> Bool {
        try status(relative) != nil
    }

    public func isSymlink(_ relative: String) throws -> Bool {
        try status(relative).map { $0.st_mode & S_IFMT == S_IFLNK } ?? false
    }

    public func isDirectory(_ relative: String) throws -> Bool {
        try status(relative).map { $0.st_mode & S_IFMT == S_IFDIR } ?? false
    }

    public func isRegularFile(_ relative: String) throws -> Bool {
        try status(relative).map { $0.st_mode & S_IFMT == S_IFREG } ?? false
    }

    /// The link's target text, or nil when `relative` is absent or not a link.
    public func readLink(_ relative: String) throws -> String? {
        guard try isSymlink(relative) else { return nil }
        let (directory, leaf) = try parent(of: relative)
        var buffer = [CChar](repeating: 0, count: Int(MAXPATHLEN) + 1)
        let count = readlinkat(directory.descriptor, leaf, &buffer, Int(MAXPATHLEN))
        guard count >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        return String(decoding: buffer[0 ..< count].map { UInt8(bitPattern: $0) }, as: UTF8.self)
    }

    // MARK: - Reading

    /// Open a regular file for reading. A symbolic link, device or pipe is
    /// refused, and so is a file with another owner or a second hard link
    /// when asked: a hard link keeps its target's owner, so a link planted in
    /// a caller's folder could otherwise hand root another account's file.
    public func openRegularFile(
        _ relative: String,
        requireOwner owner: uid_t? = nil,
        requireSingleLink: Bool = false,
    ) throws -> VPhoneConfinedFile {
        let (directory, leaf) = try parent(of: relative)
        let file = openat(directory.descriptor, leaf, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard file >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        var metadata = stat()
        guard fstat(file, &metadata) == 0 else {
            let code = errno
            close(file)
            throw VPhoneConfinedDirectoryError.from(code, relative)
        }
        let opened = VPhoneConfinedFile(descriptor: file, metadata: metadata)
        guard metadata.st_mode & S_IFMT == S_IFREG else {
            throw VPhoneConfinedDirectoryError.notRegularFile(relative)
        }
        if let owner, metadata.st_uid != owner {
            throw VPhoneConfinedDirectoryError.foreignOwner(relative, metadata.st_uid)
        }
        if requireSingleLink, metadata.st_nlink != 1 {
            throw VPhoneConfinedDirectoryError.hardLinked(relative)
        }
        // Clear O_NONBLOCK; it was only there so a FIFO could not hang open.
        _ = fcntl(file, F_SETFL, fcntl(file, F_GETFL) & ~O_NONBLOCK)
        return opened
    }

    public func readData(_ relative: String) throws -> Data {
        let file = try openRegularFile(relative)
        var data = Data(capacity: Int(max(file.size, 0)))
        var buffer = [UInt8](repeating: 0, count: 1 << 16)
        while true {
            let count = read(file.descriptor, &buffer, buffer.count)
            if count < 0 {
                if errno == EINTR {
                    continue
                }
                throw VPhoneConfinedDirectoryError.system(relative, errno)
            }
            if count == 0 {
                return data
            }
            data.append(contentsOf: buffer[0 ..< count])
        }
    }

    /// True when `relative` is still the file `file` was opened from. A
    /// caller that must hand a path to a subprocess checks this last.
    public func refersTo(_ relative: String, file: VPhoneConfinedFile) throws -> Bool {
        guard let metadata = try status(relative) else { return false }
        return metadata.st_mode & S_IFMT == S_IFREG
            && metadata.st_dev == file.device && metadata.st_ino == file.inode
    }

    // MARK: - Writing

    /// Atomically install `data` at `relative`: a new file beside it, then
    /// `renameat` over it. rename replaces a symbolic link at the leaf; it
    /// never writes through one.
    public func writeFile(
        _ relative: String,
        contents data: Data,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)? = nil,
    ) throws {
        try install(relative, mode: mode, owner: owner) { file in
            try Self.writeAll(data, to: file, path: relative)
        }
    }

    /// Replace the contents of the regular file at `relative` in place. The
    /// inode, its mode and owner stay, so every hard link to it gets `data`
    /// too: for a file shared on purpose. `writeFile` gives a name its own file.
    public func overwriteFile(_ relative: String, contents data: Data) throws {
        let (directory, leaf) = try parent(of: relative)
        let file = openat(directory.descriptor, leaf, O_WRONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard file >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        defer { close(file) }
        var metadata = stat()
        guard fstat(file, &metadata) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        guard metadata.st_mode & S_IFMT == S_IFREG else {
            throw VPhoneConfinedDirectoryError.notRegularFile(relative)
        }
        guard ftruncate(file, 0) == 0 else {
            throw VPhoneConfinedDirectoryError.system(relative, errno)
        }
        try Self.writeAll(data, to: file, path: relative)
    }

    private static func writeAll(_ data: Data, to file: Int32, path: String) throws {
        try data.withUnsafeBytes { bytes in
            var offset = 0
            while offset < bytes.count {
                let count = write(file, bytes.baseAddress! + offset, bytes.count - offset)
                if count < 0 {
                    if errno == EINTR {
                        continue
                    }
                    throw VPhoneConfinedDirectoryError.system(path, errno)
                }
                offset += count
            }
        }
    }

    /// Atomically install a copy of the regular file at `source`. The source
    /// is a trusted host file (the private work folder or the running
    /// bundle's resources); its last component still must not be a link.
    public func replaceFile(
        _ relative: String,
        fromFileAt source: URL,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)? = nil,
    ) throws {
        let input = open(source.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard input >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, source.path)
        }
        defer { close(input) }
        var metadata = stat()
        guard fstat(input, &metadata) == 0, metadata.st_mode & S_IFMT == S_IFREG else {
            throw VPhoneConfinedDirectoryError.notRegularFile(source.path)
        }
        // A multi-gigabyte restore image published back from the firmware
        // workspace is a clone on the same APFS volume, so it takes no room.
        if try installClone(relative, of: input, mode: mode, owner: owner) {
            return
        }
        try install(relative, mode: mode, owner: owner) { file in
            try Self.copyContents(from: input, to: file, path: relative)
        }
    }

    /// Copy the regular file `source` to `destination`, in this directory or
    /// in `target`, keeping its mode and (when running as root) its owner.
    /// The destination must not exist yet.
    public func copyFile(from source: String, to destination: String, in target: VPhoneConfinedDirectory? = nil) throws {
        let input = try openRegularFile(source)
        let (directory, leaf) = try (target ?? self).parent(of: destination)
        let output = openat(directory.descriptor, leaf, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard output >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, destination)
        }
        defer { close(output) }
        do {
            try Self.copyContents(from: input.descriptor, to: output, path: destination)
            try Self.applyAttributes(
                to: output,
                owner: geteuid() == 0 ? (input.owner, input.group) : nil,
                mode: input.mode & 0o7777,
                path: destination,
            )
        } catch {
            unlinkat(directory.descriptor, leaf, 0)
            throw error
        }
    }

    /// Clone an already verified open file into this directory. Returns false
    /// when the two are on volumes that cannot share blocks.
    public func clone(_ file: VPhoneConfinedFile, to relative: String) throws -> Bool {
        let (directory, leaf) = try parent(of: relative)
        guard fclonefileat(file.descriptor, directory.descriptor, leaf, UInt32(CLONE_NOOWNERCOPY)) == 0 else {
            switch errno {
            case EXDEV, ENOTSUP, ENOTTY:
                return false
            default:
                throw VPhoneConfinedDirectoryError.from(errno, relative)
            }
        }
        return true
    }

    /// Stream an already verified open file into a new file in this directory.
    public func copy(_ file: VPhoneConfinedFile, to relative: String, mode: mode_t = 0o600) throws {
        let (directory, leaf) = try parent(of: relative)
        let output = openat(directory.descriptor, leaf, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, mode)
        guard output >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        defer { close(output) }
        guard lseek(file.descriptor, 0, SEEK_SET) == 0 else {
            throw VPhoneConfinedDirectoryError.system(relative, errno)
        }
        do {
            try Self.copyContents(from: file.descriptor, to: output, path: relative)
        } catch {
            unlinkat(directory.descriptor, leaf, 0)
            throw error
        }
    }

    /// Replace whatever is at `relative` with a symbolic link to `target`.
    public func createSymlink(target: String, at relative: String) throws {
        let (directory, leaf) = try parent(of: relative)
        _ = try Self.removeEntry(in: directory.descriptor, named: leaf, device: directory.device, path: relative)
        guard symlinkat(target, directory.descriptor, leaf) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
    }

    /// `renameat` between two leaves, in this directory or into `target`.
    public func rename(_ source: String, to destination: String, in target: VPhoneConfinedDirectory? = nil) throws {
        let from = try parent(of: source)
        let to = try (target ?? self).parent(of: destination)
        guard renameat(from.directory.descriptor, from.leaf, to.directory.descriptor, to.leaf) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, source)
        }
    }

    public func setMode(_ relative: String, _ mode: mode_t) throws {
        let (directory, leaf) = try parent(of: relative)
        guard fchmodat(directory.descriptor, leaf, mode, AT_SYMLINK_NOFOLLOW) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
    }

    /// Change this pinned directory itself, without resolving its path again.
    /// A writable ancestor may have been renamed since it was opened.
    public func setPermissions(mode: mode_t, owner: (uid: uid_t, gid: gid_t)? = nil) throws {
        try Self.applyAttributes(to: descriptor, owner: owner, mode: mode, path: path)
    }

    public func setOwner(_ relative: String, uid: uid_t, gid: gid_t) throws {
        let (directory, leaf) = try parent(of: relative)
        guard fchownat(directory.descriptor, leaf, uid, gid, AT_SYMLINK_NOFOLLOW) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
    }

    // MARK: - Removal

    /// Remove `relative` and everything below it without following a link:
    /// a symbolic link is removed as a link. Absent is not an error. A folder
    /// on another volume (something still mounted) is refused, not emptied.
    /// Returns the allocated bytes (`st_blocks`) of what was removed; a file
    /// with a second hard link frees nothing and counts as nothing.
    @discardableResult
    public func removeItem(_ relative: String) throws -> UInt64 {
        let parent: (directory: VPhoneConfinedDirectory, leaf: String)
        do {
            parent = try self.parent(of: relative)
        } catch VPhoneConfinedDirectoryError.missing {
            return 0
        }
        return try Self.removeEntry(in: parent.directory.descriptor, named: parent.leaf, device: device, path: relative)
    }

    // MARK: - Tree copy

    /// Copy the contents of `source` into a new folder `relative` (its parents
    /// are created as needed; the folder itself must not exist).
    ///
    /// The source is walked by descriptor too: symbolic links are recreated
    /// as links and never followed, devices, sockets and pipes are refused,
    /// and nothing on another volume is entered. With `requireSourceOwner`,
    /// every entry must belong to that user and no file may have a second
    /// hard link. Files get `owner` (or, as root, the source's owner), and
    /// `clearSetID` drops set-user-ID and set-group-ID bits.
    public func copyTree(
        from source: VPhoneConfinedDirectory,
        to relative: String,
        requireSourceOwner sourceOwner: uid_t? = nil,
        owner: (uid: uid_t, gid: gid_t)? = nil,
        clearSetID: Bool = true,
    ) throws {
        let rootMetadata = try source.metadata()
        if let sourceOwner, rootMetadata.st_uid != sourceOwner {
            throw VPhoneConfinedDirectoryError.foreignOwner(relative, rootMetadata.st_uid)
        }
        let (directory, leaf) = try parent(of: relative, create: true)
        guard mkdirat(directory.descriptor, leaf, 0o700) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        let destination = try directory.openChild(leaf, create: false, mode: 0, sameDevice: true, path: relative)
        let options = TreeCopy(
            sourceDevice: source.device,
            sourceOwner: sourceOwner,
            owner: owner,
            clearSetID: clearSetID,
        )
        try options.copyContents(of: source.descriptor, into: destination.descriptor, path: relative)
        try options.finish(destination.descriptor, like: rootMetadata, path: relative)
    }

    // MARK: - Internals

    /// Split a relative path, refusing anything that could leave the root.
    static func components(of relative: String) throws -> [String] {
        guard !relative.isEmpty, !relative.hasPrefix("/"), !relative.contains("\0") else {
            throw VPhoneConfinedDirectoryError.invalidPath(relative)
        }
        let components = relative.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard components.allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." }) else {
            throw VPhoneConfinedDirectoryError.invalidPath(relative)
        }
        return components
    }

    private func openChild(
        _ name: String,
        create: Bool,
        mode: mode_t,
        sameDevice: Bool,
        path: String,
    ) throws -> VPhoneConfinedDirectory {
        if create, mkdirat(descriptor, name, mode) != 0, errno != EEXIST {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        let child = openat(descriptor, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard child >= 0 else {
            // O_NOFOLLOW|O_DIRECTORY on a link reports ENOTDIR on some
            // releases; say what it really is.
            let code = errno
            var metadata = stat()
            if fstatat(descriptor, name, &metadata, AT_SYMLINK_NOFOLLOW) == 0,
               metadata.st_mode & S_IFMT == S_IFLNK
            {
                throw VPhoneConfinedDirectoryError.symbolicLink(path)
            }
            throw VPhoneConfinedDirectoryError.from(code, path)
        }
        let directory = try VPhoneConfinedDirectory(adopting: child, name: path)
        if sameDevice, directory.device != device {
            throw VPhoneConfinedDirectoryError.crossesDevice(path)
        }
        return directory
    }

    static func entries(of descriptor: Int32, path: String) throws -> [String] {
        let duplicate = dup(descriptor)
        guard duplicate >= 0, let stream = fdopendir(duplicate) else {
            let code = errno
            if duplicate >= 0 {
                close(duplicate)
            }
            throw VPhoneConfinedDirectoryError.system(path, code)
        }
        defer { closedir(stream) }
        rewinddir(stream)
        var names: [String] = []
        while let entry = readdir(stream) {
            var name = entry.pointee.d_name
            let text = withUnsafePointer(to: &name) {
                $0.withMemoryRebound(to: CChar.self, capacity: Int(MAXPATHLEN)) { String(cString: $0) }
            }
            if text != ".", text != ".." {
                names.append(text)
            }
        }
        return names.sorted()
    }

    private func install(
        _ relative: String,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)?,
        write: (Int32) throws -> Void,
    ) throws {
        let (directory, leaf) = try parent(of: relative)
        let temporary = ".\(leaf).tmp-\(UUID().uuidString)"
        let file = openat(directory.descriptor, temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard file >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        var installed = false
        defer {
            close(file)
            if !installed {
                unlinkat(directory.descriptor, temporary, 0)
            }
        }
        try write(file)
        try Self.applyAttributes(to: file, owner: owner, mode: mode, path: relative)
        guard fsync(file) == 0 else {
            throw VPhoneConfinedDirectoryError.system(relative, errno)
        }
        guard renameat(directory.descriptor, temporary, directory.descriptor, leaf) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        installed = true
    }

    /// `install` with an APFS clone of the open file `input` in place of a
    /// copy. Returns false, leaving nothing behind, where the volume cannot
    /// clone it (another volume, or a file system without clones).
    private func installClone(
        _ relative: String,
        of input: Int32,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)?,
    ) throws -> Bool {
        let (directory, leaf) = try parent(of: relative)
        let temporary = ".\(leaf).tmp-\(UUID().uuidString)"
        guard fclonefileat(input, directory.descriptor, temporary, UInt32(CLONE_NOOWNERCOPY)) == 0 else {
            switch errno {
            case EXDEV, ENOTSUP, ENOTTY:
                return false
            default:
                throw VPhoneConfinedDirectoryError.from(errno, relative)
            }
        }
        var installed = false
        defer {
            if !installed {
                unlinkat(directory.descriptor, temporary, 0)
            }
        }
        let file = openat(directory.descriptor, temporary, O_WRONLY | O_NOFOLLOW | O_CLOEXEC)
        guard file >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        defer { close(file) }
        try Self.applyAttributes(to: file, owner: owner, mode: mode, path: relative)
        guard fsync(file) == 0 else {
            throw VPhoneConfinedDirectoryError.system(relative, errno)
        }
        guard renameat(directory.descriptor, temporary, directory.descriptor, leaf) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, relative)
        }
        installed = true
        return true
    }

    /// Owner first: chown clears set-ID bits, so the mode has to come after.
    static func applyAttributes(to file: Int32, owner: (uid: uid_t, gid: gid_t)?, mode: mode_t, path: String) throws {
        if let owner, fchown(file, owner.uid, owner.gid) != 0 {
            throw VPhoneConfinedDirectoryError.system(path, errno)
        }
        guard fchmod(file, mode) == 0 else {
            throw VPhoneConfinedDirectoryError.system(path, errno)
        }
    }

    static func copyContents(from input: Int32, to output: Int32, path: String) throws {
        // fcopyfile works on the two descriptors already verified; it never
        // reopens anything by name.
        guard fcopyfile(input, output, nil, copyfile_flags_t(COPYFILE_DATA)) == 0 else {
            throw VPhoneConfinedDirectoryError.system(path, errno)
        }
    }

    private static func removeEntry(in parent: Int32, named name: String, device: dev_t, path: String) throws -> UInt64 {
        var metadata = stat()
        guard fstatat(parent, name, &metadata, AT_SYMLINK_NOFOLLOW) == 0 else {
            if errno == ENOENT {
                return 0
            }
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        let allocated = metadata.st_nlink <= 1 ? UInt64(max(metadata.st_blocks, 0)) * 512 : 0
        guard metadata.st_mode & S_IFMT == S_IFDIR else {
            guard unlinkat(parent, name, 0) == 0 || errno == ENOENT else {
                throw VPhoneConfinedDirectoryError.from(errno, path)
            }
            return allocated
        }
        guard metadata.st_dev == device else {
            throw VPhoneConfinedDirectoryError.crossesDevice(path)
        }
        let child = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard child >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        defer { close(child) }
        var opened = stat()
        guard fstat(child, &opened) == 0, opened.st_dev == metadata.st_dev, opened.st_ino == metadata.st_ino else {
            throw VPhoneConfinedDirectoryError.changedDuringOpen(path)
        }
        // A read-only folder (IPSW trees carry some) cannot be emptied, even
        // by its owner, until it is writable again. This is its own
        // descriptor, so it cannot be redirected.
        if opened.st_mode & 0o700 != 0o700 {
            _ = fchmod(child, (opened.st_mode & 0o7777) | 0o700)
        }
        // A directory's own blocks; its hard link count is its subfolder count.
        var removed = UInt64(max(opened.st_blocks, 0)) * 512
        for entry in try entries(of: child, path: path) {
            removed += try removeEntry(in: child, named: entry, device: device, path: "\(path)/\(entry)")
        }
        guard unlinkat(parent, name, AT_REMOVEDIR) == 0 || errno == ENOENT else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        return removed
    }
}

// MARK: - Tree copy

private struct TreeCopy {
    let sourceDevice: dev_t
    let sourceOwner: uid_t?
    let owner: (uid: uid_t, gid: gid_t)?
    let clearSetID: Bool

    func copyContents(of source: Int32, into destination: Int32, path: String) throws {
        for name in try VPhoneConfinedDirectory.entries(of: source, path: path) {
            let entryPath = "\(path)/\(name)"
            var metadata = stat()
            guard fstatat(source, name, &metadata, AT_SYMLINK_NOFOLLOW) == 0 else {
                throw VPhoneConfinedDirectoryError.from(errno, entryPath)
            }
            if let sourceOwner, metadata.st_uid != sourceOwner {
                throw VPhoneConfinedDirectoryError.foreignOwner(entryPath, metadata.st_uid)
            }
            switch metadata.st_mode & S_IFMT {
            case S_IFDIR:
                try copyDirectory(name, from: source, into: destination, metadata: metadata, path: entryPath)
            case S_IFREG:
                try copyFile(name, from: source, into: destination, metadata: metadata, path: entryPath)
            case S_IFLNK:
                try copyLink(name, from: source, into: destination, metadata: metadata, path: entryPath)
            default:
                throw VPhoneConfinedDirectoryError.unsupportedFileType(entryPath)
            }
        }
    }

    func finish(_ file: Int32, like metadata: stat, path: String) throws {
        var mode = metadata.st_mode & 0o7777
        if clearSetID {
            mode &= ~(S_ISUID | S_ISGID)
        }
        try VPhoneConfinedDirectory.applyAttributes(
            to: file,
            owner: owner ?? (geteuid() == 0 ? (metadata.st_uid, metadata.st_gid) : nil),
            mode: mode,
            path: path,
        )
    }

    private func copyDirectory(
        _ name: String,
        from source: Int32,
        into destination: Int32,
        metadata: stat,
        path: String,
    ) throws {
        guard metadata.st_dev == sourceDevice else {
            throw VPhoneConfinedDirectoryError.crossesDevice(path)
        }
        let input = try open(name, in: source, flags: O_DIRECTORY, like: metadata, path: path)
        defer { close(input) }
        guard mkdirat(destination, name, 0o700) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        let output = openat(destination, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard output >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        defer { close(output) }
        try copyContents(of: input, into: output, path: path)
        _ = fcopyfile(input, output, nil, copyfile_flags_t(COPYFILE_XATTR))
        try finish(output, like: metadata, path: path)
    }

    private func copyFile(
        _ name: String,
        from source: Int32,
        into destination: Int32,
        metadata: stat,
        path: String,
    ) throws {
        if sourceOwner != nil, metadata.st_nlink != 1 {
            throw VPhoneConfinedDirectoryError.hardLinked(path)
        }
        let input = try open(name, in: source, flags: O_NONBLOCK, like: metadata, path: path)
        defer { close(input) }
        let output = openat(destination, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard output >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        defer { close(output) }
        try VPhoneConfinedDirectory.copyContents(from: input, to: output, path: path)
        // Extended attributes are kept where the host allows it; some names
        // are reserved even for root, and the data is what matters.
        _ = fcopyfile(input, output, nil, copyfile_flags_t(COPYFILE_XATTR))
        try finish(output, like: metadata, path: path)
    }

    private func copyLink(
        _ name: String,
        from source: Int32,
        into destination: Int32,
        metadata: stat,
        path: String,
    ) throws {
        var buffer = [CChar](repeating: 0, count: Int(MAXPATHLEN) + 1)
        let count = readlinkat(source, name, &buffer, Int(MAXPATHLEN))
        guard count >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        buffer[count] = 0
        guard symlinkat(buffer, destination, name) == 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        let linkOwner = owner ?? (geteuid() == 0 ? (metadata.st_uid, metadata.st_gid) : nil)
        if let linkOwner, fchownat(destination, name, linkOwner.uid, linkOwner.gid, AT_SYMLINK_NOFOLLOW) != 0 {
            throw VPhoneConfinedDirectoryError.system(path, errno)
        }
    }

    /// Open a source entry without following a link and confirm it is still
    /// the inode `fstatat` described.
    private func open(_ name: String, in source: Int32, flags: Int32, like metadata: stat, path: String) throws -> Int32 {
        let file = openat(source, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | flags)
        guard file >= 0 else {
            throw VPhoneConfinedDirectoryError.from(errno, path)
        }
        var opened = stat()
        guard fstat(file, &opened) == 0,
              opened.st_dev == metadata.st_dev, opened.st_ino == metadata.st_ino,
              opened.st_mode & S_IFMT == metadata.st_mode & S_IFMT
        else {
            close(file)
            throw VPhoneConfinedDirectoryError.changedDuringOpen(path)
        }
        return file
    }
}
#endif
