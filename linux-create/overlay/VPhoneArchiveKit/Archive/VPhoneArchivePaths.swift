// vphone-windows overlay: realpath through GetFinalPathNameByHandleW (see `#if os(Windows)`).
#if os(Windows)
import WinSDK
#endif
import Foundation

/// Path handling that has to agree between the reader, the writer and the
/// extractor.
enum VPhoneArchivePaths {
    /// A directory with every symlink in it resolved, as realpath(3) sees it.
    ///
    /// Not `URL.resolvingSymlinksInPath()` or `.standardizedFileURL`. Both of
    /// those go the *other* way on macOS: given `/private/tmp/x` they hand
    /// back `/tmp/x`, stripping the `/private` prefix rather than resolving
    /// the symlink. That silently broke two things before this helper existed
    /// — extraction, where libarchive then refused to write "through symlink
    /// /var/...", and packing, where the archive-relative path never matched
    /// its root and every member was stored under an absolute path.
    ///
    /// Throws if the path does not exist, which is the right moment to find
    /// that out.
    static func resolved(_ url: URL) throws -> URL {
        #if os(Windows)
        // vphone-windows: realpath(3) is the final path of a handle opened
        // through every link and junction (GetFinalPathNameByHandleW), without
        // its "\\?\" prefix.
        let native = url.withUnsafeFileSystemRepresentation { $0.map { String(cString: $0) } } ?? url.path
        let handle = native.withCString(encodedAs: UTF16.self) {
            CreateFileW($0, DWORD(FILE_READ_ATTRIBUTES), DWORD(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE),
                        nil, DWORD(OPEN_EXISTING), DWORD(FILE_FLAG_BACKUP_SEMANTICS), nil)
        }
        guard let handle, handle != INVALID_HANDLE_VALUE else {
            throw VPhoneArchiveError.cannotOpen(path: url.path, reason: "Win32 error \(GetLastError())")
        }
        defer { CloseHandle(handle) }
        var buffer = [WCHAR](repeating: 0, count: 32768)
        let length = Int(GetFinalPathNameByHandleW(handle, &buffer, DWORD(buffer.count), DWORD(FILE_NAME_NORMALIZED)))
        guard length > 0, length < buffer.count else {
            throw VPhoneArchiveError.cannotOpen(path: url.path, reason: "Win32 error \(GetLastError())")
        }
        var path = String(decoding: buffer[..<length], as: UTF16.self)
        if path.hasPrefix(#"\\?\UNC\"#) {
            path = #"\\"# + path.dropFirst(8)
        } else if path.hasPrefix(#"\\?\"#) {
            path = String(path.dropFirst(4))
        }
        return URL(fileURLWithPath: path)
        #else
        guard let resolved = realpath(url.path, nil) else {
            throw VPhoneArchiveError.cannotOpen(
                path: url.path,
                reason: String(cString: strerror(errno)),
            )
        }
        defer { free(resolved) }
        return URL(fileURLWithPath: String(cString: resolved))
        #endif
    }

    /// `absolute` expressed relative to `root`, for storing in an archive.
    ///
    /// Empty when it *is* the root, which the caller skips: an archive should
    /// not carry an entry for the directory it was made from.
    static func relative(_ absolute: String, under root: String) -> String {
        if absolute == root {
            return ""
        }
        if absolute.hasPrefix(root + "/") {
            return String(absolute.dropFirst(root.count + 1))
        }
        return absolute
    }
}
