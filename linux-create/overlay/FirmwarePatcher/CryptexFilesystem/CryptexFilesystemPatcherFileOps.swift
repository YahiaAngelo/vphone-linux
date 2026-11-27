// CryptexFilesystemPatcherFileOps.swift — the file operations that used to be subprocesses.
//
// chmod, chown, ln and find were spawned a dozen times between them to do work this
// process can do directly. What is here is not a set of convenience wrappers: each one
// names the tool and the flag it replaces, because the defaults are not obvious and
// getting one wrong writes a guest volume that only fails at boot.
//
//   /bin/chmod 0755 <path>              -> setMode(0o755, at:)
//   /usr/sbin/chown -R 0:0 <path>       -> chownRecursively(uid:gid:at:)
//   /bin/ln -sf <dest> <link>           -> createSymlink(at:to:)
//   /usr/bin/find <dir> -name ._* -del  -> deleteAppleDoubleFiles(under:)
//
// vphone-windows: these operations shape a guest APFS volume that only macOS
// (diskutil) attaches, so on Windows the ones that need POSIX metadata refuse:
// setMode and createSymlink throw VPhoneWindowsUnsupported, and chownRecursively
// fails on its first entry with lchown's ENOSYS (Support/WindowsPrivilege.swift).
// deleteAppleDoubleFiles works on any folder: the walk is handle-anchored
// (VPhoneConfinedDirectory), never following a reparse point.

import Foundation
#if os(Windows)
import VPhoneCoreKit
import WinSDK
#endif

enum CryptexFileOperationError: Error, CustomStringConvertible {
    case chown(path: String, code: Int32)
    case unlink(path: String, code: Int32)
    case symlinkOntoDirectory(path: String)

    var description: String {
        switch self {
        case let .chown(path, code):
            "Unable to change the owner of \(path): \(String(cString: strerror(code)))"
        case let .unlink(path, code):
            "Unable to remove \(path): \(String(cString: strerror(code)))"
        case let .symlinkOntoDirectory(path):
            "Unable to create a symlink at \(path) because a directory already exists there."
        }
    }
}

extension CryptexFilesystemPatcher {
    /// `chmod <mode> <path>`.
    ///
    /// Follows symlinks, which is what chmod(1) does without `-h`.
    func setMode(_ mode: Int, at url: URL) throws {
        #if os(Windows)
        // vphone-windows: the execute and group/other bits this sets for the
        // guest have no Windows counterpart; dropping them would ship a guest
        // binary that cannot run, so refuse instead.
        throw VPhoneWindowsUnsupported(
            "chmod \(String(mode, radix: 8)) \(url.path)",
            "POSIX modes do not exist on Windows; the guest volume needs them",
        )
        #else
        try FileManager.default.setAttributes(
            [.posixPermissions: mode],
            ofItemAtPath: url.path,
        )
        #endif
    }

    /// `chown -R <uid>:<gid> <path>`, numerically.
    ///
    /// `lchown`, not `chown`: BSD `chown -R` defaults to `-P`, where a
    /// symlink's own ownership changes and its target's does not. FileManager's
    /// `.ownerAccountID` attribute would follow the link instead, so it is not
    /// used here.
    func chownRecursively(uid: uid_t, gid: gid_t, at url: URL) throws {
        for entry in [url] + entriesBelow(url).map(\.url) {
            guard lchown(entry.path, uid, gid) == 0 else {
                throw CryptexFileOperationError.chown(path: entry.path, code: errno)
            }
        }
    }

    /// `ln -sf <destination> <link>`.
    ///
    /// `-f` means whatever is at `link` goes first, and `destination` is stored
    /// verbatim — these links are relative and must stay relative, because they
    /// are resolved inside the guest, not here.
    ///
    /// The one case this deliberately does not reproduce is a real directory at
    /// `link`: ln(1) would quietly create the symlink *inside* it. That has
    /// never happened on a volume this installer produced — the dyld paths
    /// arrive as symlinks already — and if it ever does, an error at patch time
    /// beats a guest that cannot find its dyld cache.
    func createSymlink(at link: URL, to destination: String) throws {
        #if os(Windows)
        // vphone-windows: the link is resolved inside the guest, so it must be
        // a POSIX symlink on its APFS volume; an NTFS symbolic link (which also
        // needs SeCreateSymbolicLinkPrivilege) is not one.
        throw VPhoneWindowsUnsupported(
            "ln -sf \(destination) \(link.path)",
            "guest symbolic links need the guest's APFS volume, which Windows cannot attach",
        )
        #else
        var info = stat()
        if lstat(link.path, &info) == 0 {
            guard info.st_mode & mode_t(S_IFMT) != mode_t(S_IFDIR) else {
                throw CryptexFileOperationError.symlinkOntoDirectory(path: link.path)
            }
            try FileManager.default.removeItem(at: link)
        }
        try FileManager.default.createSymbolicLink(
            atPath: link.path,
            withDestinationPath: destination,
        )
        #endif
    }

    /// `find <directory> -name '._*' -delete`.
    ///
    /// AppleDouble members land as ordinary files when an archive carrying them
    /// is unpacked onto the guest volume, and a `._CodeResources` beside a real
    /// one is how a bundle comes out unloadable. Returns how many were removed;
    /// zero is the normal answer for an archive that has none.
    ///
    /// Unlike the `try? runProcess(…)` this replaces, a failure to remove one
    /// is reported rather than swallowed.
    @discardableResult
    func deleteAppleDoubleFiles(under directory: URL) throws -> Int {
        var removed = 0
        for entry in entriesBelow(directory)
            where entry.url.lastPathComponent.hasPrefix("._")
        {
            // unlink(2), not FileManager.removeItem: Foundation reads a `._name`
            // as the partner file's metadata rather than as a file of its own,
            // which is the same confusion that hides these from its directory
            // listings. unlink removes the directory entry, which is the job.
            #if os(Windows)
            // vphone-windows: DeleteFileW and RemoveDirectoryW are unlink(2)
            // and rmdir(2): a reparse point goes as itself, never its target,
            // and a folder that still has entries is not removed.
            let path = VPhoneWindowsFiles.win32Path(entry.url.path)
            let gone = path.withCString(encodedAs: UTF16.self) {
                entry.isDirectory ? RemoveDirectoryW($0) : DeleteFileW($0)
            }
            guard gone else {
                throw CryptexFileOperationError.unlink(
                    path: entry.url.path, code: VPhoneWindowsFiles.posixCode(for: GetLastError()).rawValue,
                )
            }
            #else
            let gone = entry.isDirectory ? rmdir(entry.url.path) : unlink(entry.url.path)
            guard gone == 0 else {
                throw CryptexFileOperationError.unlink(path: entry.url.path, code: errno)
            }
            #endif
            removed += 1
        }
        return removed
    }

    /// Every entry below `directory`, children before their parent, as `find`
    /// sees them.
    ///
    /// `opendir`/`readdir`, and it has to be. On a volume with native extended
    /// attributes Foundation treats a `._name` as the partner file's metadata,
    /// not as a file: `contentsOfDirectory` and `enumerator(at:)` both leave
    /// those entries out of the listing entirely, so an enumerator-based sweep
    /// for them finds nothing and reports success. `readdir` returns the
    /// directory as it is.
    ///
    /// Symlinks are returned but never descended into, which is what both
    /// `find` and `chown -R` do by default.
    private func entriesBelow(_ directory: URL) -> [(url: URL, isDirectory: Bool)] {
        #if os(Windows)
        // vphone-windows: the UCRT has no opendir. The folder is held by handle
        // and listed with winfs_read_directory, which returns every name as it
        // is (Windows Foundation hides no `._` entries either). A reparse
        // point is returned as a non-directory and never entered, as `find`
        // treats a symlink.
        guard let root = try? VPhoneConfinedDirectory(root: directory.path) else { return [] }
        return entriesBelow(directory, in: root)
        #else
        guard let handle = opendir(directory.path) else { return [] }
        defer { closedir(handle) }

        var entries: [(url: URL, isDirectory: Bool)] = []
        while let entry = readdir(handle) {
            var storage = entry.pointee.d_name
            let name = withUnsafePointer(to: &storage) {
                $0.withMemoryRebound(to: CChar.self, capacity: Int(entry.pointee.d_namlen) + 1) {
                    String(cString: $0)
                }
            }
            if name == "." || name == ".." {
                continue
            }

            let child = directory.appendingPathComponent(name)
            var isDirectory = entry.pointee.d_type == UInt8(DT_DIR)
            if entry.pointee.d_type == UInt8(DT_UNKNOWN) {
                var info = stat()
                isDirectory = lstat(child.path, &info) == 0
                    && info.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR)
            }
            if isDirectory {
                entries.append(contentsOf: entriesBelow(child))
            }
            entries.append((child, isDirectory))
        }
        return entries
        #endif
    }

    #if os(Windows)
    private func entriesBelow(
        _ url: URL,
        in directory: VPhoneConfinedDirectory,
    ) -> [(url: URL, isDirectory: Bool)] {
        guard let names = try? directory.entries() else { return [] }
        var entries: [(url: URL, isDirectory: Bool)] = []
        for name in names {
            let child = url.appendingPathComponent(name)
            let isDirectory = (try? directory.status(name))?.isDirectory ?? false
            if isDirectory, let opened = try? directory.directory(name) {
                entries.append(contentsOf: entriesBelow(child, in: opened))
            }
            entries.append((child, isDirectory))
        }
        return entries
    }
    #endif
}
