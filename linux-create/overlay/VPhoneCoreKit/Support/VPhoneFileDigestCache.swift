// vphone-windows overlay: the file stamp from a Win32 handle (see `#if os(Windows)`).
#if os(Windows)
import WinSDK
#endif
import CryptoKit
import Foundation

/// The SHA-256 of one file, hashed again only when the file's identity or
/// metadata changes. The change time is included so an in-place rewrite is
/// noticed even when it keeps the same size and modification timestamp.
///
/// `vphone-vm` compares the bundled vphoned with the guest's on every health
/// probe, every three seconds while connected. Reading and hashing the 9 MB
/// binary each time was most of an idle VM window's CPU in `vphone-vm`,
/// although the file in an installed bundle never changes while it runs.
public struct VPhoneFileDigestCache: Sendable {
    struct Stamp: Equatable {
        var path: String
        var device: UInt64
        var inode: UInt64
        var modifiedSeconds: Int
        var modifiedNanoseconds: Int
        var changedSeconds: Int
        var changedNanoseconds: Int
    }

    private var stamp: Stamp?
    private var digest: String?
    /// How often the file was read and hashed, for tests.
    public private(set) var hashCount = 0

    public init() {}

    /// The lowercase hex SHA-256 of the file at `url`, or nil when it cannot
    /// be read.
    public mutating func sha256(of url: URL) -> String? {
        guard let current = Self.stamp(of: url) else {
            stamp = nil
            digest = nil
            return nil
        }
        if current == stamp, let digest {
            return digest
        }
        guard let data = try? Data(contentsOf: url, options: .mappedIfSafe) else {
            stamp = nil
            digest = nil
            return nil
        }
        hashCount += 1
        let hex = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        stamp = current
        digest = hex
        return hex
    }

    static func stamp(of url: URL) -> Stamp? {
        #if os(Windows)
        // vphone-windows: the file the path names now (followed, as stat(2)
        // does): its volume serial, file ID and last-write/change times.
        // NTFS file IDs fit the low 64 bits; a ReFS ID's high half is folded in.
        let opened = VPhoneWindowsFiles.openPath(url.path, writable: false)
        guard let file = opened.handle,
              let status = VPhoneWindowsFiles.status(of: file.raw).status
        else { return nil }
        var basic = FILE_BASIC_INFO()
        guard GetFileInformationByHandleEx(file.raw, FileBasicInfo, &basic, DWORD(MemoryLayout<FILE_BASIC_INFO>.size)) else {
            return nil
        }
        let id = status.fileID.withUnsafeBytes { ($0.loadUnaligned(as: UInt64.self), $0.loadUnaligned(fromByteOffset: 8, as: UInt64.self)) }
        let modified = VPhoneWindowsFiles.unixTime(fromFileTime: basic.LastWriteTime.QuadPart)
        let changed = VPhoneWindowsFiles.unixTime(fromFileTime: basic.ChangeTime.QuadPart)
        return Stamp(
            path: url.path,
            device: status.volume,
            inode: UInt64(littleEndian: id.0) ^ UInt64(littleEndian: id.1),
            modifiedSeconds: modified.seconds,
            modifiedNanoseconds: modified.nanoseconds,
            changedSeconds: changed.seconds,
            changedNanoseconds: changed.nanoseconds,
        )
        #else
        var info = stat()
        guard stat(url.path, &info) == 0 else { return nil }
        return Stamp(
            path: url.path,
            device: UInt64(bitPattern: Int64(info.st_dev)),
            inode: UInt64(info.st_ino),
            modifiedSeconds: Int(info.st_mtimespec.tv_sec),
            modifiedNanoseconds: Int(info.st_mtimespec.tv_nsec),
            changedSeconds: Int(info.st_ctimespec.tv_sec),
            changedNanoseconds: Int(info.st_ctimespec.tv_nsec),
        )
        #endif
    }
}
