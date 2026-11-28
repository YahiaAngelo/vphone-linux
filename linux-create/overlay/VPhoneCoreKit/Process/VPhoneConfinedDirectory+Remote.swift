// vphone-windows overlay (new file, Windows only): VPhoneConfinedDirectory on
// a remote POSIX file system reached over SFTP (VPhoneSFTPSession).
//
// Linux mounts the SSH ramdisk's guest volumes with sshfs and opens them as
// local confined directories. Windows has no FUSE, so a confined directory
// can instead name an absolute path on the ramdisk's sftp-server:
// VPhoneConfinedDirectory.remote(session:path:). Every public method then
// keeps the POSIX section's contract, with these differences forced by SFTP
// version 3, which is path-based and has no descriptors:
// - Confinement is by lookup, not by descriptor. Every relative path is
//   checked one component at a time with LSTAT (pipelined, one round trip),
//   a symbolic link anywhere on the way is refused, and the final request
//   names the verified path. A symbolic link at the leaf is removed or
//   replaced as itself and never opened (the O_NOFOLLOW counterpart: files
//   are opened only after LSTAT found a regular file, and FSTAT of the open
//   handle must agree). Nothing pins the path between requests; the guest
//   volumes are only changed by this installer while the ramdisk runs.
// - Volumes: the device of a directory is the file system ID statvfs@openssh.com
//   reports. Walks refuse to leave it and `mountedVolume` expects it to
//   change. Without that extension every remote directory of a session has
//   the session's identity as its device, and `mountedVolume` is refused.
// - SFTP v3 reports no inode numbers, hard link counts or block counts:
//   `refersTo` between two remote entries and `requireSingleLink` are refused,
//   and `removeItem` counts the logical size of regular files removed.
// - Owners and modes are the guest's own: uid, gid and every mode bit are sent
//   as given. Operations on a leaf that must not follow a link (setMode,
//   setOwner) use lsetstat@openssh.com, or refuse a link at the leaf where
//   the server lacks it. "Running as root" (the POSIX geteuid() == 0 test for
//   keeping a copied file's owner) is the server's own uid, read from a
//   directory or file it has just created.
// - Replacing renames use posix-rename@openssh.com (rename(2)); without it
//   an existing non-directory destination is removed first.
// - Clones do not exist: `clone` reports false and callers copy.
// Mixing a local and a remote directory works wherever the POSIX contract is a
// copy (copyFile, copy, copyTree, refersTo answers false); rename and link
// between them, or between two sessions, fail as crossing devices.
#if os(Windows)
import Foundation
import WinSDK
import WinSys

// MARK: - Remote directory

/// The remote half of a VPhoneConfinedDirectory: an absolute path on an SFTP
/// server, verified component by component when it was opened.
struct VPhoneRemoteDirectory: @unchecked Sendable {
    let session: VPhoneSFTPSession
    /// Absolute, without a trailing "/" (except the root itself).
    let path: String
    let device: UInt64
    let attributes: VPhoneSFTPAttributes

    var status: VPhoneWindowsFileStatus {
        VPhoneWindowsFileStatus(remote: attributes, device: device)
    }

    func child(_ name: String) -> String {
        path == "/" ? "/" + name : path + "/" + name
    }

    func wrapped() -> VPhoneConfinedDirectory {
        VPhoneConfinedDirectory(remote: self)
    }

    // MARK: Opening

    static func pin(session: VPhoneSFTPSession, path: String, requireOwner owner: uid_t?) throws -> VPhoneRemoteDirectory {
        guard path.hasPrefix("/"), !path.contains("\0") else {
            throw VPhoneConfinedDirectoryError.invalidPath(path)
        }
        let components = path.split(separator: "/").map(String.init)
        guard components.allSatisfy({ $0 != "." && $0 != ".." }) else {
            throw VPhoneConfinedDirectoryError.invalidPath(path)
        }
        let described = try mapped(path) { try session.describe(["/"], fileSystems: true) }[0]
        let rootAttributes = try described.attributes.get(or: path)
        guard rootAttributes.isDirectory else {
            throw VPhoneConfinedDirectoryError.notDirectory(path)
        }
        let root = try VPhoneRemoteDirectory(
            session: session, path: "/",
            device: device(of: session, described.fileSystem, path: path),
            attributes: rootAttributes,
        )
        let directory = try root.walk(components[...], create: false, mode: 0, sameDevice: false, path: path)
        if let owner, directory.attributes.uid != owner {
            throw VPhoneConfinedDirectoryError.foreignOwner(path, directory.attributes.uid ?? 0)
        }
        return directory
    }

    /// Walk `components` below this directory with one pipelined LSTAT (and
    /// statvfs) round trip, creating missing ones in order when asked.
    func walk(_ components: ArraySlice<String>, create: Bool, mode: mode_t, sameDevice: Bool, path report: String) throws
        -> VPhoneRemoteDirectory
    {
        guard !components.isEmpty else { return self }
        var paths: [String] = []
        var prefix = self
        for component in components {
            let next = prefix.child(component)
            paths.append(next)
            prefix = VPhoneRemoteDirectory(session: session, path: next, device: device, attributes: attributes)
        }
        let described = try Self.mapped(report) { try session.describe(paths, fileSystems: true) }
        var current = self
        for index in paths.indices {
            switch described[index].attributes {
            case let .success(attributes):
                current = try current.adopt(paths[index], attributes, described[index].fileSystem, sameDevice: sameDevice, path: report)
            case let .failure(error) where create && error.statusCode == VPhoneSFTPError.noSuchFile:
                for path in paths[index...] {
                    current = try current.makeDirectory(path, mode: mode, exclusive: false, sameDevice: sameDevice, report: report)
                }
                return current
            case let .failure(error):
                throw Self.failure(error, report)
            }
        }
        return current
    }

    /// `child` (a path one component below this directory) as a directory,
    /// after its LSTAT: refused when it is a link or not a folder.
    private func adopt(
        _ child: String,
        _ attributes: VPhoneSFTPAttributes,
        _ fileSystem: Result<VPhoneSFTPFileSystemStatus, VPhoneSFTPError>?,
        sameDevice: Bool,
        path report: String,
    ) throws -> VPhoneRemoteDirectory {
        switch try Self.fileType(attributes, report) {
        case VPhoneSFTPAttributes.directoryType:
            break
        case VPhoneSFTPAttributes.symbolicLinkType:
            throw VPhoneConfinedDirectoryError.symbolicLink(report)
        default:
            throw VPhoneConfinedDirectoryError.notDirectory(report)
        }
        let childDevice = try Self.device(of: session, fileSystem, path: report)
        if sameDevice, childDevice != device {
            throw VPhoneConfinedDirectoryError.crossesDevice(report)
        }
        return VPhoneRemoteDirectory(session: session, path: child, device: childDevice, attributes: attributes)
    }

    /// mkdir `child` with `mode`, then adopt it. Without `exclusive` an
    /// existing folder is fine (mkdirat's EEXIST is ignored, as in POSIX).
    /// The LSTAT (and statvfs) that adopts it is sent with the mkdir: the
    /// server answers them in order, in one round trip.
    func makeDirectory(_ child: String, mode: mode_t, exclusive: Bool, sameDevice: Bool, report: String) throws
        -> VPhoneRemoteDirectory
    {
        let (made, described, fileSystem) = try Self.mapped(report) {
            try (session.startMkdir(child, attributes: VPhoneSFTPAttributes(permissions: mode & 0o7777)),
                 session.startLstat(child),
                 session.supports("statvfs@openssh.com") ? session.startStatvfs(child) : nil)
        }
        let refusal = try Self.mapped(report) { try Self.outcome { try session.wait(made) } }
        let attributes = try Self.mapped(report) { try Self.outcome { try session.wait(described) } }
        let system = try Self.mapped(report) { try fileSystem.map { pending in try Self.outcome { try session.wait(pending) } } }
        if exclusive, case let .failure(error) = refusal {
            throw Self.failure(error, report)
        }
        switch attributes {
        case let .success(attributes):
            return try adopt(child, attributes, system, sameDevice: sameDevice, path: report)
        case let .failure(error):
            if case let .failure(refused) = refusal {
                throw Self.failure(refused, report)
            }
            throw Self.failure(error, report)
        }
    }

    func directory(_ relative: String, create: Bool, mode: mode_t) throws -> VPhoneRemoteDirectory {
        try walk(VPhoneConfinedDirectory.components(of: relative)[...], create: create, mode: mode, sameDevice: true, path: relative)
    }

    func mountedVolume(_ name: String) throws -> VPhoneRemoteDirectory {
        let components = try VPhoneConfinedDirectory.components(of: name)
        guard components.count == 1 else {
            throw VPhoneConfinedDirectoryError.invalidPath(name)
        }
        guard session.supports("statvfs@openssh.com") else {
            throw VPhoneConfinedDirectoryError.unsupported(
                name, "the SFTP server does not offer statvfs@openssh.com, so a mounted volume cannot be told apart",
            )
        }
        let volume = try walk(components[...], create: false, mode: 0, sameDevice: false, path: name)
        guard volume.device != device else {
            throw VPhoneConfinedDirectoryError.missing("a volume mounted on \(name)")
        }
        return volume
    }

    func parent(of relative: String, create: Bool = false, mode: mode_t = 0o755) throws
        -> (directory: VPhoneRemoteDirectory, leaf: String)
    {
        let components = try VPhoneConfinedDirectory.components(of: relative)
        let directory = try walk(components.dropLast(), create: create, mode: mode, sameDevice: true, path: relative)
        return (directory, components[components.count - 1])
    }

    func entries() throws -> [String] {
        try Self.mapped(path) { try session.listDirectory(path) }
            .map(\.name).filter { $0 != "." && $0 != ".." }.sorted()
    }

    /// The status of each of `names` here, from one pipelined batch of
    /// LSTATs: nil for an entry that is gone. Every entry is given this
    /// directory's device (`status` reads a folder's own with statvfs).
    func entryStatuses(_ names: [String]) throws -> [Result<VPhoneWindowsFileStatus?, Error>] {
        let described = try Self.mapped(path) { try session.lstat(names.map(child)) }
        return zip(names, described).map { name, result in
            Result {
                switch result {
                case let .success(attributes):
                    _ = try Self.fileType(attributes, name)
                    return VPhoneWindowsFileStatus(remote: attributes, device: device)
                case let .failure(error) where error.statusCode == VPhoneSFTPError.noSuchFile:
                    return nil
                case let .failure(error):
                    throw Self.failure(error, name)
                }
            }
        }
    }

    // MARK: Inspection

    func metadata() throws -> VPhoneWindowsFileStatus {
        let described = try Self.mapped(path) { try session.describe([path], fileSystems: true) }[0]
        let attributes = try described.attributes.get(or: path)
        return try Self.status(attributes, described.fileSystem, fallback: device, session: session, path: path)
    }

    func status(_ relative: String) throws -> VPhoneWindowsFileStatus? {
        let parent: (directory: VPhoneRemoteDirectory, leaf: String)
        do {
            parent = try self.parent(of: relative)
        } catch VPhoneConfinedDirectoryError.missing {
            return nil
        }
        let full = parent.directory.child(parent.leaf)
        let described = try Self.mapped(relative) { try session.describe([full], fileSystems: true) }[0]
        switch described.attributes {
        case let .success(attributes):
            return try Self.status(attributes, described.fileSystem, fallback: parent.directory.device, session: session, path: relative)
        case let .failure(error) where error.statusCode == VPhoneSFTPError.noSuchFile:
            return nil
        case let .failure(error):
            throw Self.failure(error, relative)
        }
    }

    func readLink(_ relative: String) throws -> String? {
        guard try status(relative)?.isReparsePoint == true else { return nil }
        let (directory, leaf) = try parent(of: relative)
        return try Self.mapped(relative) { try session.readlink(directory.child(leaf)) }
    }

    // MARK: Reading

    func openRegularFile(_ relative: String, requireOwner owner: uid_t?, requireSingleLink: Bool) throws -> VPhoneConfinedFile {
        let (directory, leaf) = try parent(of: relative)
        let full = directory.child(leaf)
        let attributes = try Self.mapped(relative) { try session.lstat(full) }
        try Self.requireRegularFile(attributes, relative)
        if let owner, attributes.uid != owner {
            throw VPhoneConfinedDirectoryError.foreignOwner(relative, attributes.uid ?? 0)
        }
        if requireSingleLink {
            throw VPhoneConfinedDirectoryError.unsupported(relative, "SFTP v3 reports no hard link count")
        }
        let (file, opened) = try openVerified(full, flags: .read, like: attributes, path: relative)
        return VPhoneConfinedFile(remote: file, status: VPhoneWindowsFileStatus(remote: opened, device: directory.device))
    }

    /// Open the regular file LSTAT described as `attributes`, and confirm
    /// with FSTAT that the open handle is still that file. Returns the FSTAT.
    private func openVerified(_ full: String, flags: VPhoneSFTPOpenFlags, like attributes: VPhoneSFTPAttributes, path report: String) throws
        -> (file: VPhoneRemoteFile, status: VPhoneSFTPAttributes)
    {
        let handle = try Self.mapped(report) { try session.open(full, flags: flags) }
        let file = VPhoneRemoteFile(session: session, handle: handle, path: full)
        let opened = try Self.mapped(report) { try session.fstat(handle) }
        guard Self.sameFile(opened, attributes) else {
            throw VPhoneConfinedDirectoryError.changedDuringOpen(report)
        }
        return (file, opened)
    }

    func readData(_ relative: String) throws -> Data {
        try openRegularFile(relative, requireOwner: nil, requireSingleLink: false).readToEnd()
    }

    // MARK: Writing

    func writeFile(_ relative: String, contents data: Data, mode: mode_t, owner: (uid: uid_t, gid: gid_t)?) throws {
        try install(relative, mode: mode, owner: owner) { file in
            try Self.mapped(relative) { try session.write(file.handle, at: 0, data) }
        }
    }

    func overwriteFile(_ relative: String, contents data: Data) throws {
        let (directory, leaf) = try parent(of: relative)
        let full = directory.child(leaf)
        let attributes = try Self.mapped(relative) { try session.lstat(full) }
        try Self.requireRegularFile(attributes, relative)
        let (file, _) = try openVerified(full, flags: .write, like: attributes, path: relative)
        try Self.mapped(relative) {
            try session.fsetstat(file.handle, VPhoneSFTPAttributes(size: 0))
            try session.write(file.handle, at: 0, data)
        }
        try Self.mapped(relative) { try file.close() }
    }

    func replaceFile(_ relative: String, fromFileAt source: URL, mode: mode_t, owner: (uid: uid_t, gid: gid_t)?) throws {
        let input = try VPhoneConfinedDirectory.openHostFile(source)
        try install(relative, mode: mode, owner: owner) { file in
            try VPhoneConfinedDirectory.copyBlocks { buffer, _ in
                let (code, count) = VPhoneWindowsFiles.read(input.raw, into: buffer)
                guard code == VPhoneWindowsFiles.success else {
                    throw VPhoneConfinedDirectoryError.win32(source.path, code)
                }
                return count
            } write: { bytes, offset in
                try Self.mapped(relative) { try session.write(file.handle, at: UInt64(offset), bytes) }
            }
        }
    }

    /// Stream an open file (local or remote) into a new file here.
    func copy(_ file: VPhoneConfinedFile, to relative: String, mode: mode_t) throws {
        let (directory, leaf) = try parent(of: relative)
        try directory.create(leaf, mode: mode, path: relative) { output in
            try VPhoneConfinedDirectory.copyContents(of: file) { bytes, offset in
                try Self.mapped(relative) { try session.write(output.handle, at: UInt64(offset), bytes) }
            }
        }
    }

    /// A new regular file `leaf` here (O_CREAT|O_EXCL), filled by `fill`;
    /// removed again when `fill` throws.
    func create(_ leaf: String, mode: mode_t, path report: String, _ fill: (VPhoneRemoteFile) throws -> Void) throws {
        let full = child(leaf)
        let handle = try Self.mapped(report) {
            try session.open(full, flags: [.write, .create, .exclusive], attributes: VPhoneSFTPAttributes(permissions: mode & 0o7777))
        }
        let file = VPhoneRemoteFile(session: session, handle: handle, path: full)
        do {
            try fill(file)
            try Self.mapped(report) { try file.close() }
        } catch {
            try? file.close()
            try? session.remove(full)
            throw error
        }
    }

    /// The owner and mode `applyAttributes` and `setPermissions` request: the
    /// owner first, because a chown can clear set-ID bits. OpenSSH's server
    /// applies one request's mode before its owner, so the two share one
    /// request only when the mode has no set-ID bit for the chown to clear.
    static func ownerAndMode(_ owner: (uid: uid_t, gid: gid_t)?, _ mode: mode_t) -> [VPhoneSFTPAttributes] {
        guard let owner else { return [VPhoneSFTPAttributes(permissions: mode & 0o7777)] }
        if mode & 0o6000 == 0 {
            return [VPhoneSFTPAttributes(uid: owner.uid, gid: owner.gid, permissions: mode & 0o7777)]
        }
        return [VPhoneSFTPAttributes(uid: owner.uid, gid: owner.gid), VPhoneSFTPAttributes(permissions: mode & 0o7777)]
    }

    /// Owner, then mode (see `ownerAndMode`), pipelined on the open handle.
    func applyAttributes(to file: VPhoneRemoteFile, owner: (uid: uid_t, gid: gid_t)?, mode: mode_t, path report: String) throws {
        try Self.mapped(report) {
            try Self.waitAll(session, Self.ownerAndMode(owner, mode).map { try session.startFsetstat(file.handle, $0) })
        }
    }

    /// True when the server runs as root: the owner of a file it created.
    func createdByRoot(_ file: VPhoneRemoteFile, path report: String) throws -> Bool {
        try Self.mapped(report) { try session.fstat(file.handle) }.uid == 0
    }

    func createSymlink(target: String, at relative: String) throws {
        let (directory, leaf) = try parent(of: relative)
        _ = try directory.removeEntry(leaf, device: directory.device, path: relative)
        try Self.mapped(relative) { try session.symlink(target: target, at: directory.child(leaf)) }
    }

    /// rename(2) from `source` to `destination` (both absolute, same session).
    func replace(_ source: String, with destination: String, path report: String) throws {
        if session.supports("posix-rename@openssh.com") {
            try Self.mapped(report) { try session.posixRename(source, to: destination) }
            return
        }
        // The draft's RENAME never replaces: remove a non-directory first.
        do {
            if try !session.lstat(destination).isDirectory {
                try session.remove(destination)
            }
        } catch let error as VPhoneSFTPError where error.statusCode == VPhoneSFTPError.noSuchFile {
        } catch let error as VPhoneSFTPError {
            throw Self.failure(error, report)
        }
        try Self.mapped(report) { try session.rename(source, to: destination) }
    }

    func setMode(_ relative: String, _ mode: mode_t) throws {
        let (directory, leaf) = try parent(of: relative)
        try setAttributesWithoutFollowing(directory.child(leaf), VPhoneSFTPAttributes(permissions: mode & 0o7777), path: relative)
    }

    func setOwner(_ relative: String, uid: uid_t, gid: gid_t) throws {
        let (directory, leaf) = try parent(of: relative)
        try setAttributesWithoutFollowing(directory.child(leaf), VPhoneSFTPAttributes(uid: uid, gid: gid), path: relative)
    }

    func setPermissions(mode: mode_t, owner: (uid: uid_t, gid: gid_t)?) throws {
        let requests = Self.ownerAndMode(owner, mode)
        guard session.supports("lsetstat@openssh.com") else {
            for attributes in requests {
                try setAttributesWithoutFollowing(path, attributes, path: path)
            }
            return
        }
        try Self.mapped(path) { try Self.waitAll(session, requests.map { try session.startLsetstat(path, $0) }) }
    }

    /// The AT_SYMLINK_NOFOLLOW counterpart: lsetstat@openssh.com, or, on a
    /// server without it, SETSTAT after LSTAT found no link at `full`.
    func setAttributesWithoutFollowing(_ full: String, _ attributes: VPhoneSFTPAttributes, path report: String) throws {
        if session.supports("lsetstat@openssh.com") {
            try Self.mapped(report) { try session.lsetstat(full, attributes) }
            return
        }
        let current = try Self.mapped(report) { try session.lstat(full) }
        if current.isSymbolicLink {
            throw VPhoneConfinedDirectoryError.symbolicLink(report)
        }
        try Self.mapped(report) { try session.setstat(full, attributes) }
    }

    // MARK: Removal

    func removeItem(_ relative: String) throws -> UInt64 {
        let parent: (directory: VPhoneRemoteDirectory, leaf: String)
        do {
            parent = try self.parent(of: relative)
        } catch VPhoneConfinedDirectoryError.missing {
            return 0
        }
        return try parent.directory.removeEntry(parent.leaf, device: device, path: relative)
    }

    /// Remove `name` and everything below it without following a link.
    /// Returns the logical size of the regular files removed (SFTP v3 has no
    /// block or link counts).
    func removeEntry(_ name: String, device: UInt64, path report: String) throws -> UInt64 {
        let full = child(name)
        let described = try Self.mapped(report) { try session.describe([full], fileSystems: true) }[0]
        let attributes: VPhoneSFTPAttributes
        switch described.attributes {
        case let .success(value):
            attributes = value
        case let .failure(error) where error.statusCode == VPhoneSFTPError.noSuchFile:
            return 0
        case let .failure(error):
            throw Self.failure(error, report)
        }
        guard try Self.fileType(attributes, report) == VPhoneSFTPAttributes.directoryType else {
            do {
                try session.remove(full)
            } catch let error as VPhoneSFTPError where error.statusCode == VPhoneSFTPError.noSuchFile {
            } catch let error as VPhoneSFTPError {
                throw Self.failure(error, report)
            }
            return attributes.isRegularFile ? attributes.size ?? 0 : 0
        }
        let childDevice = try Self.device(of: session, described.fileSystem, path: report)
        guard childDevice == device else {
            throw VPhoneConfinedDirectoryError.crossesDevice(report)
        }
        let directory = VPhoneRemoteDirectory(session: session, path: full, device: childDevice, attributes: attributes)
        // A read-only folder cannot be emptied until it is writable again.
        if let permissions = attributes.permissions, permissions & 0o700 != 0o700 {
            try? session.setstat(full, VPhoneSFTPAttributes(permissions: (permissions & 0o7777) | 0o700))
        }
        var removed: UInt64 = 0
        for entry in try directory.entries() {
            removed += try directory.removeEntry(entry, device: device, path: "\(report)/\(entry)")
        }
        do {
            try session.rmdir(full)
        } catch let error as VPhoneSFTPError where error.statusCode == VPhoneSFTPError.noSuchFile {
        } catch let error as VPhoneSFTPError {
            throw Self.failure(error, report)
        }
        return removed
    }

    // MARK: Helpers

    static func failure(_ error: VPhoneSFTPError, _ path: String) -> VPhoneConfinedDirectoryError {
        error.statusCode == VPhoneSFTPError.noSuchFile ? .missing(path) : .remote(path, error)
    }

    /// Run a session request, reporting a server error against `path`.
    static func mapped<T>(_ path: String, _ body: () throws -> T) throws -> T {
        do {
            return try body()
        } catch let error as VPhoneSFTPError {
            throw failure(error, path)
        }
    }

    /// The server's answer to one pipelined request: its status as a
    /// failure. A broken session still throws.
    static func outcome<T>(_ body: () throws -> T) throws -> Result<T, VPhoneSFTPError> {
        do {
            return try .success(body())
        } catch let error as VPhoneSFTPError where error.statusCode != nil {
            return .failure(error)
        }
    }

    /// Wait for every request; the first failure is thrown.
    static func waitAll(_ session: VPhoneSFTPSession, _ pending: [VPhoneSFTPPending<Void>]) throws {
        var first: Error?
        for request in pending {
            do {
                try session.wait(request)
            } catch {
                first = first ?? error
            }
        }
        if let first { throw first }
    }

    /// A new regular file `leaf` here (O_CREAT|O_EXCL, mode 0600) with its
    /// requests pipelined: `fill` writes through `writer`, which keeps the
    /// session's window of WRITEs outstanding; then `attributes` (FSETSTAT on
    /// the handle, in order) and CLOSE go out behind the last WRITEs, all
    /// answered in one round trip. Removed again when anything fails.
    func createPipelined(
        _ leaf: String,
        attributes: [VPhoneSFTPAttributes],
        path report: String,
        _ fill: (inout VPhoneRemoteFileWriter) throws -> Void,
    ) throws {
        let full = child(leaf)
        let handle = try Self.mapped(report) {
            try session.open(full, flags: [.write, .create, .exclusive], attributes: VPhoneSFTPAttributes(permissions: 0o600))
        }
        var writer = VPhoneRemoteFileWriter(session: session, handle: handle)
        do {
            try fill(&writer)
            try writer.finish(attributes)
        } catch {
            writer.abandon()
            try? session.remove(full)
            if let error = error as? VPhoneSFTPError {
                throw Self.failure(error, report)
            }
            throw error
        }
    }

    static func fileType(_ attributes: VPhoneSFTPAttributes, _ path: String) throws -> UInt32 {
        guard let type = attributes.fileType else {
            throw VPhoneConfinedDirectoryError.remote(path, .protocolViolation("the server reported no file type"))
        }
        return type
    }

    static func requireRegularFile(_ attributes: VPhoneSFTPAttributes, _ path: String) throws {
        switch try fileType(attributes, path) {
        case VPhoneSFTPAttributes.regularType:
            return
        case VPhoneSFTPAttributes.symbolicLinkType:
            throw VPhoneConfinedDirectoryError.symbolicLink(path)
        default:
            throw VPhoneConfinedDirectoryError.notRegularFile(path)
        }
    }

    /// The device of a directory: its file system ID, or the session's
    /// identity on a server without statvfs@openssh.com.
    static func device(
        of session: VPhoneSFTPSession,
        _ fileSystem: Result<VPhoneSFTPFileSystemStatus, VPhoneSFTPError>?,
        path: String,
    ) throws -> UInt64 {
        guard let fileSystem else { return session.identity }
        return try fileSystem.get(or: path).fileSystemID
    }

    /// A remote entry's status. statvfs follows links, so only a directory's
    /// own file system ID is used; any other entry is on its parent's.
    static func status(
        _ attributes: VPhoneSFTPAttributes,
        _ fileSystem: Result<VPhoneSFTPFileSystemStatus, VPhoneSFTPError>?,
        fallback: UInt64,
        session: VPhoneSFTPSession,
        path: String,
    ) throws -> VPhoneWindowsFileStatus {
        let type = try fileType(attributes, path)
        let entryDevice = type == VPhoneSFTPAttributes.directoryType
            ? try device(of: session, fileSystem, path: path) : fallback
        return VPhoneWindowsFileStatus(remote: attributes, device: entryDevice)
    }

    /// No inode numbers: the same type, owner, mode, size and modification
    /// time is the closest SFTP v3 comes to "still the same file".
    static func sameFile(_ left: VPhoneSFTPAttributes, _ right: VPhoneSFTPAttributes) -> Bool {
        left.fileType == right.fileType && left.uid == right.uid && left.gid == right.gid
            && left.permissions == right.permissions && left.size == right.size
            && left.modificationTime == right.modificationTime
    }

    private func install(
        _ relative: String,
        mode: mode_t,
        owner: (uid: uid_t, gid: gid_t)?,
        write: (VPhoneRemoteFile) throws -> Void,
    ) throws {
        let (directory, leaf) = try parent(of: relative)
        let temporary = ".\(leaf).tmp-\(UUID().uuidString)"
        try directory.create(temporary, mode: 0o600, path: relative) { file in
            try write(file)
            try directory.applyAttributes(to: file, owner: owner, mode: mode, path: relative)
            if session.supports("fsync@openssh.com") {
                try Self.mapped(relative) { try session.fsync(file.handle) }
            }
        }
        do {
            try directory.replace(directory.child(temporary), with: directory.child(leaf), path: relative)
        } catch {
            try? session.remove(directory.child(temporary))
            throw error
        }
    }
}

// MARK: - Remote file

/// An open remote regular file; closed when the last reference goes away.
final class VPhoneRemoteFile: @unchecked Sendable {
    let session: VPhoneSFTPSession
    let handle: VPhoneSFTPHandle
    let path: String
    private var isOpen = true

    init(session: VPhoneSFTPSession, handle: VPhoneSFTPHandle, path: String) {
        self.session = session
        self.handle = handle
        self.path = path
    }

    /// CLOSE, reporting the server's answer (a write error can surface here).
    func close() throws {
        guard isOpen else { return }
        isOpen = false
        try session.close(handle)
    }

    deinit {
        try? close()
    }
}

/// Pipelined WRITEs on one open remote file (see `createPipelined`).
struct VPhoneRemoteFileWriter {
    let session: VPhoneSFTPSession
    let handle: VPhoneSFTPHandle
    private var outstanding: [VPhoneSFTPPending<Void>] = []
    private var failure: Error?
    private var closed = false

    init(session: VPhoneSFTPSession, handle: VPhoneSFTPHandle) {
        self.session = session
        self.handle = handle
    }

    /// Send `bytes` at `offset`, waiting only for the oldest WRITEs when
    /// the window is full. A failed WRITE is thrown here or by `finish`.
    mutating func write(_ bytes: UnsafeRawBufferPointer, at offset: Int64) throws {
        var position = 0
        while position < bytes.count {
            if outstanding.count >= session.window {
                try settleOldest()
            }
            if let failure { throw failure }
            let length = min(session.writeLength, bytes.count - position)
            outstanding.append(try session.startWrite(
                handle, at: UInt64(offset) + UInt64(position),
                UnsafeRawBufferPointer(rebasing: bytes[position ..< position + length]),
            ))
            position += length
        }
    }

    /// FSETSTAT `attributes` in order, then CLOSE, and wait for everything.
    mutating func finish(_ attributes: [VPhoneSFTPAttributes]) throws {
        if failure == nil {
            for value in attributes {
                outstanding.append(try session.startFsetstat(handle, value))
            }
        }
        closed = true
        outstanding.append(try session.startClose(handle))
        while !outstanding.isEmpty {
            try settleOldest()
        }
        if let failure { throw failure }
    }

    /// After a failure: collect every answer and close the handle.
    mutating func abandon() {
        while !outstanding.isEmpty {
            try? settleOldest()
        }
        if !closed {
            closed = true
            try? session.close(handle)
        }
    }

    private mutating func settleOldest() throws {
        let request = outstanding.removeFirst()
        do {
            try session.wait(request)
        } catch let error as VPhoneSFTPError where error.statusCode != nil {
            failure = failure ?? error
        }
    }
}

// MARK: - Public entry and mixed operations

extension VPhoneConfinedDirectory {
    /// The directory at the absolute, canonical `path` on the SFTP server of
    /// `session`, reached one component at a time from "/" with LSTAT and
    /// refusing a symbolic link anywhere in it (the remote `pin`). Volume
    /// changes are allowed on the way down, but not below the result. See the
    /// notes at the top of this file for what SFTP v3 changes.
    public static func remote(session: VPhoneSFTPSession, path: String, requireOwner owner: uid_t? = nil) throws
        -> VPhoneConfinedDirectory
    {
        try VPhoneRemoteDirectory.pin(session: session, path: path, requireOwner: owner).wrapped()
    }

    /// The SFTP session of a remote directory; nil for a local one.
    public var remoteSession: VPhoneSFTPSession? { remoteDirectory?.session }

    /// This directory as work lane `lane` reaches it: a remote one through
    /// the lane's session of its session's pool (the same path, already
    /// verified; see VPhoneSFTPSession.enablePool), anything else as itself.
    public func onPoolLane(_ lane: Int) -> VPhoneConfinedDirectory {
        guard let remote = remoteDirectory else { return self }
        let session = remote.session.poolMember(lane)
        guard session !== remote.session else { return self }
        return VPhoneRemoteDirectory(session: session, path: remote.path, device: remote.device, attributes: remote.attributes).wrapped()
    }

    /// Copy an open file, local or remote, block by block from its start.
    static func copyContents(of file: VPhoneConfinedFile, write: (UnsafeRawBufferPointer, Int64) throws -> Void) throws {
        try copyBlocks({ buffer, offset in try file.read(into: buffer, at: offset) }, write: write)
    }

    /// Read blocks of up to `blockSize` bytes with `read` (0 at the end) and
    /// hand each to `write` with its offset.
    static func copyBlocks(
        _ read: (UnsafeMutableRawBufferPointer, Int64) throws -> Int,
        blockSize: Int = 8 << 20,
        write: (UnsafeRawBufferPointer, Int64) throws -> Void,
    ) throws {
        let block = UnsafeMutableRawBufferPointer.allocate(byteCount: blockSize, alignment: 16)
        defer { block.deallocate() }
        var offset: Int64 = 0
        while true {
            let count = try read(block, offset)
            if count == 0 { return }
            try write(UnsafeRawBufferPointer(rebasing: block[0 ..< count]), offset)
            offset += Int64(count)
        }
    }

    /// A local destination for a remote file: a new file, filled from
    /// `file`, read-only when `mode` has no write bit (see the Windows notes).
    func copyRemote(_ file: VPhoneConfinedFile, toLocal relative: String, mode: mode_t) throws {
        try copyRemote(reading: { buffer, offset in try file.read(into: buffer, at: offset) }, toLocal: relative, mode: mode)
    }

    /// `copyRemote` from whatever `read` returns (0 at the end).
    func copyRemote(
        reading read: (UnsafeMutableRawBufferPointer, Int64) throws -> Int,
        blockSize: Int = 8 << 20,
        toLocal relative: String,
        mode: mode_t,
    ) throws {
        let (directory, leaf) = try parent(of: relative)
        let created = VPhoneWindowsFiles.open(leaf, in: directory.handle, WINFS_CREATE_FILE)
        guard let output = created.handle else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, relative)
        }
        do {
            try Self.copyBlocks(read, blockSize: blockSize) { bytes, _ in
                let code = VPhoneWindowsFiles.writeAll(output.raw, bytes)
                guard code == VPhoneWindowsFiles.success else {
                    throw VPhoneConfinedDirectoryError.win32(relative, code)
                }
            }
            let code = VPhoneWindowsFiles.applyReadOnly(output.raw, mode: mode)
            guard code == VPhoneWindowsFiles.success else {
                throw VPhoneConfinedDirectoryError.win32(relative, code)
            }
        } catch {
            _ = VPhoneWindowsFiles.delete(output.raw)
            throw error
        }
    }

    /// `copy(_:to:mode:)` when this directory or `file` is remote.
    func mixedCopy(_ file: VPhoneConfinedFile, to relative: String, mode: mode_t) throws {
        if let remote = remoteDirectory {
            try remote.copy(file, to: relative, mode: mode)
        } else {
            try copyRemote(file, toLocal: relative, mode: mode)
        }
    }

    /// `copyFile(from:to:in:)` when either side is remote. The copy keeps
    /// the source's mode (a local source: 0644, or 0444 when read-only) and,
    /// when the destination server runs as root, a remote source's owner.
    func mixedCopyFile(from source: String, to destination: String, in target: VPhoneConfinedDirectory) throws {
        let input = try openRegularFile(source)
        let mode = Self.mode(of: input.status)
        guard let remote = target.remoteDirectory else {
            try target.copyRemote(input, toLocal: destination, mode: mode)
            return
        }
        let (directory, leaf) = try remote.parent(of: destination)
        try directory.create(leaf, mode: 0o600, path: destination) { output in
            try Self.copyContents(of: input) { bytes, offset in
                try VPhoneRemoteDirectory.mapped(destination) {
                    try remote.session.write(output.handle, at: UInt64(offset), bytes)
                }
            }
            var owner: (uid: uid_t, gid: gid_t)?
            if let uid = input.status.posix?.uid, let gid = input.status.posix?.gid,
               try directory.createdByRoot(output, path: destination)
            {
                owner = (uid, gid)
            }
            try directory.applyAttributes(to: output, owner: owner, mode: mode, path: destination)
        }
    }

    /// `rename` when either side is remote: only within one session.
    func mixedRename(_ source: String, to destination: String, in target: VPhoneConfinedDirectory) throws {
        guard let from = remoteDirectory, let to = target.remoteDirectory, from.session === to.session else {
            throw VPhoneConfinedDirectoryError.crossesDevice(source)
        }
        let origin = try from.parent(of: source)
        let goal = try to.parent(of: destination)
        try from.replace(origin.directory.child(origin.leaf), with: goal.directory.child(goal.leaf), path: source)
    }

    /// `link` when either side is remote: hardlink@openssh.com within one
    /// session, for a regular file, never replacing an entry.
    func mixedLink(_ source: String, to destination: String, in target: VPhoneConfinedDirectory) throws {
        guard let from = remoteDirectory, let to = target.remoteDirectory, from.session === to.session else {
            throw VPhoneConfinedDirectoryError.crossesDevice(source)
        }
        let origin = try from.parent(of: source)
        let goal = try to.parent(of: destination)
        let full = origin.directory.child(origin.leaf)
        try VPhoneRemoteDirectory.requireRegularFile(VPhoneRemoteDirectory.mapped(source) { try from.session.lstat(full) }, source)
        guard from.session.supports("hardlink@openssh.com") else {
            throw VPhoneConfinedDirectoryError.unsupported(source, "the SFTP server does not offer hardlink@openssh.com")
        }
        try VPhoneRemoteDirectory.mapped(destination) {
            try from.session.hardlink(full, to: goal.directory.child(goal.leaf))
        }
    }

    /// `refersTo` when either side is remote.
    func mixedRefersTo(_ relative: String, file: VPhoneConfinedFile) throws -> Bool {
        guard try status(relative) != nil else { return false }
        guard (remoteDirectory == nil) != (file.remoteFile == nil) else {
            throw VPhoneConfinedDirectoryError.unsupported(
                relative, "SFTP v3 reports no inode numbers, so remote file identity cannot be compared",
            )
        }
        return false
    }

    /// `copyTree` when either side is remote.
    func mixedCopyTree(
        from source: VPhoneConfinedDirectory,
        to relative: String,
        requireSourceOwner sourceOwner: uid_t?,
        owner: (uid: uid_t, gid: gid_t)?,
        clearSetID: Bool,
    ) throws {
        if sourceOwner != nil {
            throw VPhoneConfinedDirectoryError.unsupported(
                relative, source.remoteDirectory == nil
                    ? "Windows has no numeric file owner"
                    : "SFTP v3 reports no hard link count, so single-link sources cannot be verified",
            )
        }
        if owner != nil, remoteDirectory == nil {
            throw VPhoneConfinedDirectoryError.unsupported(relative, "Windows has no numeric file owner")
        }
        let rootStatus = try source.metadata()
        let (directory, leaf) = try parent(of: relative, create: true)
        let destination: VPhoneConfinedDirectory
        var serverIsRoot = false
        if let remote = directory.remoteDirectory {
            let created = try remote.makeDirectory(remote.child(leaf), mode: 0o700, exclusive: true, sameDevice: true, report: relative)
            serverIsRoot = created.attributes.uid == 0
            destination = created.wrapped()
        } else {
            let created = VPhoneWindowsFiles.open(leaf, in: directory.handle, WINFS_CREATE_DIRECTORY)
            guard created.handle != nil else {
                throw VPhoneConfinedDirectoryError.fromWin32(created.code, relative)
            }
            destination = try directory.directory(leaf)
        }
        let label: String? = if ProcessInfo.processInfo.environment["WARWIN_SETUP_PROGRESS"] == "1",
            source.remoteDirectory != nil, remoteDirectory != nil
        {
            switch relative {
            case "System/Cryptexes/OS": "Copying the SystemOS cryptex"
            case "System/Cryptexes/App": "Copying the AppOS cryptex"
            default: nil
            }
        } else {
            nil
        }
        let copier = MixedTreeCopy(owner: owner, clearSetID: clearSetID, serverIsRoot: serverIsRoot, progressLabel: label)
        try copier.run(from: source, into: destination, like: rootStatus, path: relative, copies: Self.remoteTreeCopies)
    }

    /// Entries a tree copy with a remote side works on at once:
    /// VPHONE_SFTP_TREE_COPIES, or 32.
    static var remoteTreeCopies: Int {
        ProcessInfo.processInfo.environment["VPHONE_SFTP_TREE_COPIES"].flatMap { Int($0) }.map { max(1, min($0, 256)) } ?? 32
    }

    /// The POSIX mode a copy gets: a remote entry's own, or for a local one
    /// 0755 for a folder, 0444 for a read-only file and 0644 otherwise.
    static func mode(of status: VPhoneWindowsFileStatus) -> mode_t {
        if let permissions = status.posix?.permissions {
            return permissions & 0o7777
        }
        if status.isDirectory {
            return 0o755
        }
        return status.attributes & DWORD(FILE_ATTRIBUTE_READONLY) != 0 ? 0o444 : 0o644
    }
}

// MARK: - Mixed tree copy

/// A tree copy with a remote source, a remote destination or both, through
/// the confined-directory API on each side. Every SFTP request costs a round
/// trip, so `copies` threads copy entries at once (their requests share each
/// session, pipelined), and a file's own requests are pipelined too: the
/// source's FSTAT check travels with its READs, the copy's FSETSTATs and
/// CLOSE with its last WRITEs.
///
/// The threads are numbered lanes, and a remote side whose session leads a
/// pool (VPhoneSFTPSession.enablePool) is reached by each lane through its
/// pool session: every entry's requests go to one server process, and the
/// entries are spread over them all. The server processes share one file
/// system, and every step that depends on another (a folder made and checked
/// before anything is put in it, a folder's mode and owner after all of its
/// contents are answered for) waits for the earlier step's reply, whichever
/// session it went through.
///
/// The result is that of copying one entry at a time in name order, each
/// folder's mode and owner set after its contents. When something fails, no
/// new entry is started, those under way finish, and the error thrown is the
/// one that comes first in that order.
private final class MixedTreeCopy: @unchecked Sendable {
    let owner: (uid: uid_t, gid: gid_t)?
    let clearSetID: Bool
    /// The destination server runs as root (POSIX: geteuid() == 0).
    let serverIsRoot: Bool
    private let progressLabel: String?
    private var copied: UInt64 = 0
    private var copyStart = 0.0
    private var nextReport = 0.0

    init(owner: (uid: uid_t, gid: gid_t)?, clearSetID: Bool, serverIsRoot: Bool, progressLabel: String?) {
        self.owner = owner
        self.clearSetID = clearSetID
        self.serverIsRoot = serverIsRoot
        self.progressLabel = progressLabel
    }

    /// A folder being copied; finished once every entry in it is.
    private final class Folder {
        let source: VPhoneConfinedDirectory
        let destination: VPhoneConfinedDirectory
        let status: VPhoneWindowsFileStatus
        let path: String
        let parent: Folder?
        /// Indices of the folder and its ancestors among their siblings:
        /// the order of the sequential copy.
        let position: [Int]
        /// Entries not yet copied (under the copier's condition).
        var remaining = 0

        init(source: VPhoneConfinedDirectory, destination: VPhoneConfinedDirectory, status: VPhoneWindowsFileStatus,
             path: String, parent: Folder?, position: [Int])
        {
            self.source = source
            self.destination = destination
            self.status = status
            self.path = path
            self.parent = parent
            self.position = position
        }
    }

    private enum Work {
        case entry(Folder, name: String, status: Result<VPhoneWindowsFileStatus?, Error>, position: [Int])
        case finish(Folder)

        var position: [Int] {
            switch self {
            case let .entry(_, _, _, position): position
            case let .finish(folder): folder.position + [Int.max]
            }
        }
    }

    /// What a piece of work leaves to schedule.
    private enum Outcome {
        /// A folder was made and listed: these are its entries.
        case listed(Folder, [Work])
        /// An entry of this folder is done.
        case completed(Folder, bytes: UInt64 = 0)
        case finishedRoot
    }

    private let condition = NSCondition()
    private var queue: [Work] = []
    private var busy = 0
    private var serving = 0
    private var failure: (position: [Int], error: Error)?
    private var finishedRoot = false

    func run(
        from source: VPhoneConfinedDirectory,
        into destination: VPhoneConfinedDirectory,
        like status: VPhoneWindowsFileStatus,
        path: String,
        copies: Int,
    ) throws {
        let root = Folder(source: source, destination: destination, status: status, path: path, parent: nil, position: [])
        if let progressLabel {
            copyStart = ProcessInfo.processInfo.systemUptime
            nextReport = copyStart + 2
            print("setup-progress: \(progressLabel)")
        }
        record(.listed(root, try list(root)))
        condition.lock()
        serving = copies
        condition.unlock()
        for lane in 1 ..< copies {
            let thread = Thread { [self] in serve(lane: lane) }
            thread.name = "SFTP tree copy"
            thread.start()
        }
        serve(lane: 0)
        condition.lock()
        while serving > 0 {
            condition.wait()
        }
        let failure = failure
        let finished = finishedRoot
        condition.unlock()
        if let failure { throw failure.error }
        guard finished else {
            throw VPhoneConfinedDirectoryError.missing(path)
        }
        if progressLabel != nil {
            reportCopy(force: true)
        }
    }

    /// Workers update this under the copy condition; the final report runs
    /// after all workers exit. Bytes count fully closed destination files.
    private func reportCopy(force: Bool = false) {
        guard let progressLabel else { return }
        let now = ProcessInfo.processInfo.systemUptime
        guard force || now >= nextReport else { return }
        nextReport = now + 2
        let mb = Double(copied) / 1_000_000
        let count = String(format: "%.0f MB", mb)
        let rate = String(format: "%.1f MB/s", mb / max(0.001, now - copyStart))
        print("setup-progress: \(count) copied | \(rate) | \(progressLabel)")
    }

    /// Take work until there is none left anywhere.
    private func serve(lane: Int) {
        condition.lock()
        while true {
            if failure != nil {
                queue.removeAll()
            }
            if let work = queue.popLast() {
                busy += 1
                condition.unlock()
                let outcome = Result { try perform(work, lane: lane) }
                condition.lock()
                busy -= 1
                switch outcome {
                case let .success(outcome):
                    schedule(outcome)
                case let .failure(error):
                    if failure.map({ work.position.lexicographicallyPrecedes($0.position) }) ?? true {
                        failure = (work.position, error)
                    }
                }
                condition.broadcast()
                continue
            }
            if busy == 0 { break }
            condition.wait()
        }
        serving -= 1
        condition.broadcast()
        condition.unlock()
    }

    private func record(_ outcome: Outcome) {
        condition.lock()
        schedule(outcome)
        condition.unlock()
    }

    /// With the condition held. Entries are queued last first, so that work
    /// is taken roughly in name order, depth first.
    private func schedule(_ outcome: Outcome) {
        switch outcome {
        case let .listed(folder, entries):
            folder.remaining = entries.count
            if entries.isEmpty {
                queue.append(.finish(folder))
            } else {
                queue.append(contentsOf: entries.reversed())
            }
        case let .completed(folder, bytes):
            if bytes != 0 && progressLabel != nil {
                copied += bytes
                reportCopy()
            }
            folder.remaining -= 1
            if folder.remaining == 0 {
                queue.append(.finish(folder))
            }
        case .finishedRoot:
            finishedRoot = true
        }
    }

    /// `directory` as work lane `lane` reaches it (see `onPoolLane`).
    private func onLane(_ directory: VPhoneConfinedDirectory, _ lane: Int) -> VPhoneConfinedDirectory {
        directory.onPoolLane(lane)
    }

    private func perform(_ work: Work, lane: Int) throws -> Outcome {
        switch work {
        case let .finish(folder):
            try finish(onLane(folder.destination, lane), like: folder.status, path: folder.path)
            return folder.parent.map { .completed($0) } ?? .finishedRoot
        case let .entry(folder, name, status, position):
            let entryPath = "\(folder.path)/\(name)"
            guard let status = try status.get() else {
                throw VPhoneConfinedDirectoryError.missing(entryPath)
            }
            switch status.kind {
            case .directory:
                let input = try onLane(folder.source, lane).directory(name)
                let output = try makeDirectory(name, in: onLane(folder.destination, lane), path: entryPath)
                let child = Folder(source: input, destination: output, status: status, path: entryPath, parent: folder, position: position)
                return .listed(child, try list(child))
            case .regular:
                try copyFile(name, from: onLane(folder.source, lane), into: onLane(folder.destination, lane), like: status, path: entryPath)
                return .completed(folder, bytes: status.size)
            case .reparsePoint:
                guard folder.source.remoteDirectory != nil else {
                    throw VPhoneConfinedDirectoryError.unsupported(entryPath, "reparse points are not copied")
                }
                try copyLink(name, from: onLane(folder.source, lane), into: onLane(folder.destination, lane), like: status, path: entryPath)
            case .special:
                throw VPhoneConfinedDirectoryError.unsupportedFileType(entryPath)
            }
            return .completed(folder)
        }
    }

    /// The folder's entries in name order, with their status (one pipelined
    /// batch of LSTATs for a remote folder).
    private func list(_ folder: Folder) throws -> [Work] {
        let names = try folder.source.entries()
        let statuses: [Result<VPhoneWindowsFileStatus?, Error>] = if let remote = folder.source.remoteDirectory {
            try remote.entryStatuses(names)
        } else {
            names.map { name in Result { try folder.source.status(name) } }
        }
        return names.indices.map { .entry(folder, name: names[$0], status: statuses[$0], position: folder.position + [$0]) }
    }

    private func finish(_ directory: VPhoneConfinedDirectory, like status: VPhoneWindowsFileStatus, path: String) throws {
        guard let remote = directory.remoteDirectory else { return }
        try remote.setPermissions(mode: mode(of: status), owner: owner(of: status))
    }

    private func mode(of status: VPhoneWindowsFileStatus) -> mode_t {
        var mode = VPhoneConfinedDirectory.mode(of: status)
        if clearSetID {
            mode &= ~mode_t(0o6000)
        }
        return mode
    }

    private func owner(of status: VPhoneWindowsFileStatus) -> (uid: uid_t, gid: gid_t)? {
        if let owner { return owner }
        guard serverIsRoot, let uid = status.posix?.uid, let gid = status.posix?.gid else { return nil }
        return (uid, gid)
    }

    private func makeDirectory(_ name: String, in destination: VPhoneConfinedDirectory, path: String) throws
        -> VPhoneConfinedDirectory
    {
        if let remote = destination.remoteDirectory {
            return try remote.makeDirectory(remote.child(name), mode: 0o700, exclusive: true, sameDevice: true, report: path).wrapped()
        }
        let created = VPhoneWindowsFiles.open(name, in: destination.handle, WINFS_CREATE_DIRECTORY)
        guard created.handle != nil else {
            throw VPhoneConfinedDirectoryError.fromWin32(created.code, path)
        }
        return try destination.directory(name)
    }

    private func copyFile(
        _ name: String,
        from source: VPhoneConfinedDirectory,
        into destination: VPhoneConfinedDirectory,
        like status: VPhoneWindowsFileStatus,
        path: String,
    ) throws {
        let input: TreeCopySource
        if let remote = source.remoteDirectory {
            guard let attributes = status.posix else {
                throw VPhoneConfinedDirectoryError.remote(path, .protocolViolation("the server reported no attributes"))
            }
            input = try RemoteTreeCopySource(remote, name, like: attributes, path: path)
        } else {
            let file = try source.openRegularFile(name)
            guard file.status.isSameFile(as: status) else {
                throw VPhoneConfinedDirectoryError.changedDuringOpen(path)
            }
            input = LocalTreeCopySource(file)
        }
        defer { input.end() }
        // Small files need a small block; large ones stream through 8 MiB.
        let blockSize = Int(min(UInt64(8 << 20), max(UInt64(64 << 10), status.size + 1)))
        guard let remote = destination.remoteDirectory else {
            try destination.copyRemote(reading: input.read, blockSize: blockSize, toLocal: name, mode: mode(of: status))
            return
        }
        let attributes = VPhoneRemoteDirectory.ownerAndMode(owner(of: status), mode(of: status))
        try remote.createPipelined(name, attributes: attributes, path: path) { writer in
            try VPhoneConfinedDirectory.copyBlocks(input.read, blockSize: blockSize) { bytes, offset in
                try writer.write(bytes, at: offset)
            }
            // The source's CLOSE goes out now, answered while the copy finishes.
            input.release()
        }
    }

    private func copyLink(
        _ name: String,
        from source: VPhoneConfinedDirectory,
        into destination: VPhoneConfinedDirectory,
        like status: VPhoneWindowsFileStatus,
        path: String,
    ) throws {
        guard let remote = destination.remoteDirectory else {
            throw VPhoneConfinedDirectoryError.unsupported(
                path, "symbolic links need SeCreateSymbolicLinkPrivilege or Developer Mode",
            )
        }
        guard let target = try source.readLink(name) else {
            throw VPhoneConfinedDirectoryError.changedDuringOpen(path)
        }
        let full = remote.child(name)
        try VPhoneRemoteDirectory.mapped(path) { try remote.session.symlink(target: target, at: full) }
        // Like the POSIX copy, only the owner is set (there is no lchmod;
        // iOS ignores a link's mode). A link made by the server's user
        // already has that uid and (BSD) its folder's gid: only a different
        // owner needs lsetstat@openssh.com.
        if let linkOwner = owner(of: status) {
            guard remote.session.supports("lsetstat@openssh.com") else {
                let made = try VPhoneRemoteDirectory.mapped(path) { try remote.session.lstat(full) }
                guard made.isSymbolicLink else {
                    throw VPhoneConfinedDirectoryError.changedDuringOpen(path)
                }
                guard made.uid == linkOwner.uid, made.gid == linkOwner.gid else {
                    throw VPhoneConfinedDirectoryError.unsupported(
                        path, "the SFTP server does not offer lsetstat@openssh.com to change a link's owner "
                            + "(\(made.uid.map(String.init) ?? "?"):\(made.gid.map(String.init) ?? "?") "
                            + "-> \(linkOwner.uid):\(linkOwner.gid))",
                    )
                }
                return
            }
            try VPhoneRemoteDirectory.mapped(path) {
                try remote.session.lsetstat(full, VPhoneSFTPAttributes(uid: linkOwner.uid, gid: linkOwner.gid))
            }
        }
    }
}

/// A tree copy's source file: read from its start, then released.
private class TreeCopySource {
    func read(into buffer: UnsafeMutableRawBufferPointer, at offset: Int64) throws -> Int { 0 }
    /// Done reading: let go of the file (a remote one's CLOSE is sent).
    func release() {}
    /// Released, and any answer collected.
    func end() {}
}

private final class LocalTreeCopySource: TreeCopySource {
    private let file: VPhoneConfinedFile

    init(_ file: VPhoneConfinedFile) {
        self.file = file
    }

    override func read(into buffer: UnsafeMutableRawBufferPointer, at offset: Int64) throws -> Int {
        try file.read(into: buffer, at: offset)
    }
}

/// A remote regular file opened for a tree copy without its own LSTAT: the
/// listing's LSTAT (`like`) is what the FSTAT of the open handle must match,
/// and that FSTAT is sent with the first READs and checked before any byte
/// read is handed on. READs never cross the size LSTAT reported, and one
/// more starts there, so a file is read in one round trip when it fits the
/// block (its end is known without asking again).
private final class RemoteTreeCopySource: TreeCopySource {
    private let session: VPhoneSFTPSession
    private let handle: VPhoneSFTPHandle
    private let like: VPhoneSFTPAttributes
    private let expected: UInt64
    private let report: String
    private var check: VPhoneSFTPPending<VPhoneSFTPAttributes>?
    private var closing: VPhoneSFTPPending<Void>?
    private var isOpen = true
    private var atEnd = false

    init(_ directory: VPhoneRemoteDirectory, _ name: String, like: VPhoneSFTPAttributes, path report: String) throws {
        let session = directory.session
        self.session = session
        self.like = like
        expected = like.size ?? 0
        self.report = report
        handle = try VPhoneRemoteDirectory.mapped(report) { try session.open(directory.child(name), flags: .read) }
        super.init()
        do {
            check = try session.startFstat(handle)
        } catch let error as VPhoneSFTPError {
            end()
            throw VPhoneRemoteDirectory.failure(error, report)
        }
    }

    deinit {
        end()
    }

    override func read(into buffer: UnsafeMutableRawBufferPointer, at offset: Int64) throws -> Int {
        if atEnd { return 0 }
        let start = UInt64(offset)
        let wanted = start <= expected ? Int(min(UInt64(buffer.count), expected - start + 1)) : buffer.count
        let count = try VPhoneRemoteDirectory.mapped(report) {
            try session.read(handle, at: start, into: UnsafeMutableRawBufferPointer(rebasing: buffer[0 ..< wanted]), expectedSize: expected)
        }
        if let check {
            self.check = nil
            let opened = try VPhoneRemoteDirectory.mapped(report) { try session.wait(check) }
            guard VPhoneRemoteDirectory.sameFile(opened, like) else {
                throw VPhoneConfinedDirectoryError.changedDuringOpen(report)
            }
        }
        if count < wanted {
            atEnd = true
        }
        return count
    }

    override func release() {
        guard isOpen else { return }
        isOpen = false
        if let check {
            self.check = nil
            _ = try? session.wait(check)
        }
        closing = try? session.startClose(handle)
    }

    /// The source was only read: as before, a failed CLOSE is not an error.
    override func end() {
        release()
        if let closing {
            self.closing = nil
            _ = try? session.wait(closing)
        }
    }
}

private extension Result where Failure == VPhoneSFTPError {
    /// The value, or the server's error reported against `path`.
    func get(or path: String) throws -> Success {
        switch self {
        case let .success(value): value
        case let .failure(error): throw VPhoneRemoteDirectory.failure(error, path)
        }
    }
}
#endif
