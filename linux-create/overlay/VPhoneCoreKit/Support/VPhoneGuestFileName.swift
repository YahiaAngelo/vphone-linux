// vphone-linux overlay: markQuarantined is a no-op (no Gatekeeper on Linux).
// vphone-windows: the download directory over Win32 handles; quarantine is the Mark of the Web.
#if os(Windows)
import WinSDK
import WinSys
#endif
import Darwin
import Foundation

// MARK: - Guest File Names

/// File names the guest reports (file listings, crash reports) are untrusted.
/// The host only uses a name that is one path component.
public enum VPhoneGuestFileName {
    /// Longest name one path component may have (`NAME_MAX`).
    static let maxLength = 255

    /// True when `name` is a single path component: not empty, not `.` or
    /// `..`, no `/` or NUL, and at most 255 bytes.
    public static func isSafe(_ name: String) -> Bool {
        guard !name.isEmpty,
              name != ".",
              name != "..",
              !name.contains("/"),
              !name.contains("\0"),
              name.utf8.count <= maxLength
        else { return false }
        return name == (name as NSString).lastPathComponent
    }
}

// MARK: - Host Download Directory

#if os(Windows)
/// vphone-windows: the same directory over a Win32 handle (Shims/WinSys). Every
/// entry is created relative to the held handle, exclusively (FILE_CREATE)
/// and never through a reparse point, and takes the folder's inherited ACL:
/// the POSIX modes asked for below have no Windows counterpart. A name
/// Windows cannot store as given (reserved device names, trailing dots or
/// spaces, ':' streams) is refused like an unsafe one, with EINVAL.
public final class VPhoneHostDownloadDirectory: @unchecked Sendable {
    public let url: URL
    private let directory: VPhoneWindowsHandle

    private init(directory: VPhoneWindowsHandle, url: URL) {
        self.directory = directory
        self.url = url
    }

    /// Opens a directory the user chose.
    public convenience init(url: URL) throws {
        let opened = VPhoneWindowsFiles.openRoot(VPhoneWindowsFiles.win32Path(url.path))
        guard let directory = opened.handle else { throw Self.posixError(opened.code) }
        self.init(directory: directory, url: url)
    }

    /// Creates and opens a fresh, private directory under the user's
    /// temporary directory.
    public static func makeTemporary() throws -> VPhoneHostDownloadDirectory {
        let parent = try VPhoneHostDownloadDirectory(url: FileManager.default.temporaryDirectory)
        return try parent.makeSubdirectory(named: UUID().uuidString, reuseExisting: false)
    }

    // MARK: - Files

    /// Creates `name` in this directory and writes `data` to it. Fails with
    /// `EEXIST` when any entry, including a reparse point, already has that name.
    public func writeNewFile(named name: String, data: Data) throws -> URL {
        guard VPhoneGuestFileName.isSafe(name) else { throw POSIXError(.EINVAL) }
        let created = VPhoneWindowsFiles.open(name, in: directory.raw, WINFS_CREATE_FILE)
        guard let file = created.handle else { throw Self.posixError(created.code) }
        let code = data.withUnsafeBytes { VPhoneWindowsFiles.writeAll(file.raw, $0) }
        guard code == VPhoneWindowsFiles.success else {
            _ = VPhoneWindowsFiles.delete(file.raw)
            throw Self.posixError(code)
        }
        return url.appendingPathComponent(name, isDirectory: false)
    }

    /// Writes a new file as `name`, or as `name 2`, `name 3`… (before the
    /// extension) when that name is taken. Never replaces an existing entry.
    public func writeUniqueFile(named name: String, data: Data) throws -> URL {
        do {
            return try writeNewFile(named: name, data: data)
        } catch let error as POSIXError where error.code == .EEXIST {}
        let stem = (name as NSString).deletingPathExtension
        let ext = (name as NSString).pathExtension
        for number in 2 ... 9999 {
            let candidate = ext.isEmpty ? "\(stem) \(number)" : "\(stem) \(number).\(ext)"
            do {
                return try writeNewFile(named: candidate, data: data)
            } catch let error as POSIXError where error.code == .EEXIST {
                continue
            }
        }
        throw POSIXError(.EEXIST)
    }

    // MARK: - Directories

    /// Creates the directory `name`, or opens it when a real directory of that
    /// name already exists. A reparse point of that name is refused (ELOOP).
    public func makeSubdirectory(named name: String) throws -> VPhoneHostDownloadDirectory {
        try makeSubdirectory(named: name, reuseExisting: true)
    }

    private func makeSubdirectory(named name: String, reuseExisting: Bool) throws -> VPhoneHostDownloadDirectory {
        guard VPhoneGuestFileName.isSafe(name) else { throw POSIXError(.EINVAL) }
        var opened = VPhoneWindowsFiles.open(name, in: directory.raw, WINFS_CREATE_DIRECTORY)
        if reuseExisting, VPhoneWindowsFiles.isAlreadyExists(opened.code) {
            opened = VPhoneWindowsFiles.open(name, in: directory.raw, WINFS_OPEN_DIRECTORY)
        }
        guard let child = opened.handle else { throw Self.posixError(opened.code) }
        return VPhoneHostDownloadDirectory(directory: child, url: url.appendingPathComponent(name, isDirectory: true))
    }

    // MARK: - Quarantine

    /// Tags guest data written to the host as a download with the Windows
    /// Mark of the Web (a `Zone.Identifier` stream, Internet zone), which
    /// SmartScreen and Office check before the file is opened or run. Best
    /// effort, as on macOS.
    public static func markQuarantined(_ url: URL, agent: String = "vphone-vm") {
        let stream = VPhoneWindowsFiles.win32Path(url.path) + ":Zone.Identifier"
        let handle = stream.withCString(encodedAs: UTF16.self) {
            CreateFileW($0, DWORD(GENERIC_WRITE), 0, nil, DWORD(CREATE_ALWAYS), DWORD(FILE_ATTRIBUTE_NORMAL), nil)
        }
        guard let handle, handle != INVALID_HANDLE_VALUE else { return }
        defer { CloseHandle(handle) }
        let text = "[ZoneTransfer]\r\nZoneId=3\r\n"
        _ = Array(text.utf8).withUnsafeBytes { VPhoneWindowsFiles.writeAll(handle, $0) }
    }

    // MARK: - Private

    private static func posixError(_ code: DWORD) -> POSIXError {
        POSIXError(VPhoneWindowsFiles.posixCode(for: code))
    }
}
#else
/// A host directory that receives guest data. It holds the directory open
/// and creates every entry relative to that descriptor: files are created
/// exclusively and never through a symbolic link, so a guest name cannot
/// replace an existing file or write outside the directory.
public final class VPhoneHostDownloadDirectory: Sendable {
    public let url: URL
    private let fd: Int32

    private init(fd: Int32, url: URL) {
        self.fd = fd
        self.url = url
    }

    /// Opens a directory the user chose.
    public convenience init(url: URL) throws {
        let fd = url.withUnsafeFileSystemRepresentation { path -> Int32 in
            guard let path else { return -1 }
            return open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC)
        }
        guard fd >= 0 else { throw Self.posixError() }
        self.init(fd: fd, url: url)
    }

    /// Creates and opens a fresh, private directory under the user's
    /// temporary directory.
    public static func makeTemporary() throws -> VPhoneHostDownloadDirectory {
        let parent = try VPhoneHostDownloadDirectory(url: FileManager.default.temporaryDirectory)
        return try parent.makeSubdirectory(named: UUID().uuidString, mode: 0o700, reuseExisting: false)
    }

    deinit {
        close(fd)
    }

    // MARK: - Files

    /// Creates `name` in this directory and writes `data` to it. Fails with
    /// `EEXIST` when any entry, including a symbolic link, already has that name.
    public func writeNewFile(named name: String, data: Data) throws -> URL {
        guard VPhoneGuestFileName.isSafe(name) else { throw POSIXError(.EINVAL) }
        let file = openat(fd, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o644)
        guard file >= 0 else { throw Self.posixError() }
        defer { close(file) }
        do {
            try Self.write(file, data: data)
        } catch {
            unlinkat(fd, name, 0)
            throw error
        }
        return url.appendingPathComponent(name, isDirectory: false)
    }

    /// Writes a new file as `name`, or as `name 2`, `name 3`… (before the
    /// extension) when that name is taken. Never replaces an existing entry.
    public func writeUniqueFile(named name: String, data: Data) throws -> URL {
        do {
            return try writeNewFile(named: name, data: data)
        } catch let error as POSIXError where error.code == .EEXIST {}
        let stem = (name as NSString).deletingPathExtension
        let ext = (name as NSString).pathExtension
        for number in 2 ... 9999 {
            let candidate = ext.isEmpty ? "\(stem) \(number)" : "\(stem) \(number).\(ext)"
            do {
                return try writeNewFile(named: candidate, data: data)
            } catch let error as POSIXError where error.code == .EEXIST {
                continue
            }
        }
        throw POSIXError(.EEXIST)
    }

    // MARK: - Directories

    /// Creates the directory `name`, or opens it when a real directory of that
    /// name already exists. A symbolic link of that name is refused.
    public func makeSubdirectory(named name: String) throws -> VPhoneHostDownloadDirectory {
        try makeSubdirectory(named: name, mode: 0o755, reuseExisting: true)
    }

    private func makeSubdirectory(named name: String, mode: mode_t, reuseExisting: Bool) throws -> VPhoneHostDownloadDirectory {
        guard VPhoneGuestFileName.isSafe(name) else { throw POSIXError(.EINVAL) }
        if mkdirat(fd, name, mode) != 0 {
            let code = errno
            guard code == EEXIST, reuseExisting else { throw Self.posixError(code) }
        }
        // O_NOFOLLOW with O_DIRECTORY refuses a symbolic link in place of the directory.
        let child = openat(fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard child >= 0 else { throw Self.posixError() }
        return VPhoneHostDownloadDirectory(fd: child, url: url.appendingPathComponent(name, isDirectory: true))
    }

    // MARK: - Quarantine

    /// Tags guest data written to the host as a download, so Gatekeeper
    /// checks it before it is opened or run. Best effort.
    public static func markQuarantined(_ url: URL, agent: String = "vphone-vm") {
        // vphone-linux: Gatekeeper quarantine is macOS-only.
    }

    // MARK: - Private

    private static func write(_ file: Int32, data: Data) throws {
        try data.withUnsafeBytes { bytes in
            guard let base = bytes.baseAddress else { return }
            var offset = 0
            while offset < bytes.count {
                let written = Darwin.write(file, base + offset, bytes.count - offset)
                if written < 0, errno == EINTR {
                    continue
                }
                guard written > 0 else { throw posixError() }
                offset += written
            }
        }
    }

    private static func posixError(_ code: Int32 = errno) -> POSIXError {
        POSIXError(POSIXErrorCode(rawValue: code) ?? .EIO)
    }
}
#endif
