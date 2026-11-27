#if os(Windows)
import Foundation
import WinSDK
import WinSys

// vphone-windows: `VPhoneSigner.sign(fileAt:)` on Windows.
//
// The POSIX version reads the file, writes a temporary beside it and
// rename(2)s that over the original. Here the same three steps go through one
// handle on the file's folder (WinSys), so the file read, the temporary and the
// name replaced are all in the folder that was opened, and none of them is
// reached through a reparse point:
// - The file is read through a handle rather than mapped: a mapped view would
//   keep Windows from renaming anything over the file.
// - rename(2) is FileRenameInformationEx with POSIX semantics, which, like
//   rename, needs no write access to the file being replaced: a read-only
//   original (the attribute Windows tools give a mode-444 file) is replaced
//   and its read-only attribute carried over, as the POSIX version carries the
//   mode. It is NtSetInformationFile relative to the folder handle, as in
//   winfs_publish_at: SetFileInformationByHandle refuses a RootDirectory.
enum VPhoneSignWindowsFile {
    // minwinbase.h / WinBase.h / ntifs.h values, spelled out because the SDK
    // gates them behind NTDDI/_WIN32_WINNT versions the importer need not
    // define, or leaves them to the DDK.
    private static let fileDispositionInfoEx = FILE_INFO_BY_HANDLE_CLASS(rawValue: 21)
    private static let fileRenameInformation: Int32 = 10
    private static let fileRenameInformationEx: Int32 = 65
    private static let renameReplaceIfExists: DWORD = 0x1
    private static let renamePosixSemantics: DWORD = 0x2
    private static let renameIgnoreReadOnly: DWORD = 0x40
    private static let dispositionDelete: DWORD = 0x1
    private static let dispositionPosixSemantics: DWORD = 0x2
    private static let dispositionIgnoreReadOnly: DWORD = 0x10

    /// Replaces the file at `url` with `transform` of its contents.
    static func replace(fileAt url: URL, with transform: (Data) throws -> Data) throws -> Data {
        let (folder, name) = try split(url)
        let temporaryName = ".\(name).vphonesign"

        var directory: HANDLE?
        try check(folder.withCString(encodedAs: UTF16.self) { winfs_open_root($0, &directory, nil) },
                  "cannot open the folder of \(url.path)")
        defer { CloseHandle(directory) }

        var original: HANDLE?
        var info = winfs_info()
        try check(name.withCString(encodedAs: UTF16.self) {
            winfs_open_at(directory, $0, WINFS_OPEN_FILE_READ, &original, &info)
        }, "cannot open \(url.path)")
        let data: Data
        do {
            defer { CloseHandle(original) }
            data = try readAll(original, path: url.path)
        }
        let signed = try transform(data)

        // A temporary an interrupted run left behind is removed first, as
        // the POSIX version removes it.
        var temporary: HANDLE?
        var error = temporaryName.withCString(encodedAs: UTF16.self) {
            winfs_open_at(directory, $0, WINFS_CREATE_FILE, &temporary, nil)
        }
        if error == DWORD(ERROR_ALREADY_EXISTS) {
            try removeLeftover(temporaryName, in: directory, folder: folder)
            error = temporaryName.withCString(encodedAs: UTF16.self) {
                winfs_open_at(directory, $0, WINFS_CREATE_FILE, &temporary, nil)
            }
        }
        try check(error, "cannot create \(temporaryName) in \(folder)")
        defer { CloseHandle(temporary) }

        do {
            try writeAll(signed, to: temporary, path: temporaryName)
            if info.attributes & DWORD(FILE_ATTRIBUTE_READONLY) != 0 {
                var basic = FILE_BASIC_INFO()
                basic.FileAttributes = DWORD(FILE_ATTRIBUTE_READONLY)
                guard SetFileInformationByHandle(temporary, FileBasicInfo, &basic,
                                                 DWORD(MemoryLayout<FILE_BASIC_INFO>.size))
                else {
                    throw failure(GetLastError(), "cannot mark \(temporaryName) read-only")
                }
            }
            try rename(temporary, over: name, in: directory, path: url.path)
        } catch {
            _ = delete(temporary)
            throw error
        }
        return signed
    }

    // MARK: Pieces

    /// The folder and the final name of `url`, in the Win32 spelling
    /// `winfs_open_root` takes.
    private static func split(_ url: URL) throws -> (folder: String, name: String) {
        let raw = url.absoluteURL.withUnsafeFileSystemRepresentation { $0.map { String(cString: $0) } }
        guard var path = raw, !path.unicodeScalars.contains("\0") else {
            throw VPhoneSignError.signingFailed("\(url.path) has no file system path")
        }
        // `\\?\X:\...` and `\\?\UNC\...` are the drive and UNC paths winfs takes.
        if path.hasPrefix(#"\\?\UNC\"#) {
            path = #"\\"# + path.dropFirst(8)
        } else if path.hasPrefix(#"\\?\"#) {
            path = String(path.dropFirst(4))
        }
        guard let separator = path.lastIndex(where: { $0 == "\\" || $0 == "/" }),
              path.index(after: separator) < path.endIndex
        else {
            throw VPhoneSignError.signingFailed("\(url.path) does not name a file in a folder")
        }
        // The folder keeps its separator: "C:\" is the drive root, "C:" is not.
        return (String(path[...separator]), String(path[path.index(after: separator)...]))
    }

    private static func readAll(_ handle: HANDLE?, path: String) throws -> Data {
        var data = Data()
        var chunk = [UInt8](repeating: 0, count: 1 << 20)
        while true {
            var read: DWORD = 0
            let ok = chunk.withUnsafeMutableBytes {
                ReadFile(handle, $0.baseAddress, DWORD($0.count), &read, nil)
            }
            guard ok else { throw failure(GetLastError(), "cannot read \(path)") }
            if read == 0 { return data }
            data.append(contentsOf: chunk[..<Int(read)])
        }
    }

    private static func writeAll(_ data: Data, to handle: HANDLE?, path: String) throws {
        try data.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) in
            var offset = 0
            while offset < bytes.count {
                let count = DWORD(min(bytes.count - offset, 1 << 30))
                var written: DWORD = 0
                guard WriteFile(handle, bytes.baseAddress! + offset, count, &written, nil), written > 0 else {
                    throw failure(GetLastError(), "cannot write \(path)")
                }
                offset += Int(written)
            }
        }
    }

    private typealias NtSetInformationFile = @convention(c) (
        HANDLE?, UnsafeMutableRawPointer, UnsafeMutableRawPointer, ULONG, Int32
    ) -> Int32
    private typealias RtlNtStatusToDosError = @convention(c) (Int32) -> ULONG

    /// An ntdll export, which every process has loaded.
    private static func ntdll<T>(_ symbol: String, as type: T.Type) throws -> T {
        let module = "ntdll.dll".withCString(encodedAs: UTF16.self) { GetModuleHandleW($0) }
        guard let module, let address = GetProcAddress(module, symbol) else {
            throw failure(GetLastError(), "cannot find ntdll's \(symbol)")
        }
        return unsafeBitCast(address, to: type)
    }

    /// Renames the open `source` over `name` in `directory`, replacing it.
    private static func rename(_ source: HANDLE?, over name: String, in directory: HANDLE?, path: String) throws {
        let setInformation = try ntdll("NtSetInformationFile", as: NtSetInformationFile.self)
        let toDosError = try ntdll("RtlNtStatusToDosError", as: RtlNtStatusToDosError.self)
        // FILE_RENAME_INFORMATION has FILE_RENAME_INFO's layout.
        let units = Array(name.utf16)
        let nameOffset = MemoryLayout<FILE_RENAME_INFO>.offset(of: \.FileName)!
        let size = max(MemoryLayout<FILE_RENAME_INFO>.size, nameOffset + (units.count + 1) * 2)
        let buffer = UnsafeMutableRawPointer.allocate(byteCount: size, alignment: MemoryLayout<FILE_RENAME_INFO>.alignment)
        defer { buffer.deallocate() }
        var status = (UInt64(0), UInt64(0)) // IO_STATUS_BLOCK

        func attempt(_ kind: Int32, flags: DWORD) -> DWORD {
            buffer.initializeMemory(as: UInt8.self, repeating: 0, count: size)
            // Flags shares its offset with ReplaceIfExists (a union at 0).
            buffer.storeBytes(of: flags, as: DWORD.self)
            buffer.storeBytes(of: directory, toByteOffset: MemoryLayout<FILE_RENAME_INFO>.offset(of: \.RootDirectory)!,
                              as: HANDLE?.self)
            buffer.storeBytes(of: DWORD(units.count * 2),
                              toByteOffset: MemoryLayout<FILE_RENAME_INFO>.offset(of: \.FileNameLength)!, as: DWORD.self)
            units.withUnsafeBytes { (buffer + nameOffset).copyMemory(from: $0.baseAddress!, byteCount: $0.count) }
            let result = withUnsafeMutableBytes(of: &status) {
                setInformation(source, $0.baseAddress!, buffer, ULONG(size), kind)
            }
            return result >= 0 ? 0 : toDosError(result)
        }

        var error = attempt(fileRenameInformationEx,
                            flags: renameReplaceIfExists | renamePosixSemantics | renameIgnoreReadOnly)
        if isUnsupported(error) {
            // A file system without FileRenameInformationEx (FAT, exFAT): the
            // plain replacing rename, which Windows refuses over a read-only file.
            error = attempt(fileRenameInformation, flags: 1)
        }
        guard error == 0 else { throw failure(error, "cannot replace \(path)") }
    }

    /// Deletes the open `handle`'s entry, read-only or not.
    private static func delete(_ handle: HANDLE?) -> DWORD {
        var flags = dispositionDelete | dispositionPosixSemantics | dispositionIgnoreReadOnly
        if SetFileInformationByHandle(handle, fileDispositionInfoEx, &flags, DWORD(MemoryLayout<DWORD>.size)) {
            return 0
        }
        let error = GetLastError()
        guard isUnsupported(error) else { return error }
        // FILE_DISPOSITION_INFO is one BOOLEAN, DeleteFile, whose field name
        // the DeleteFile -> DeleteFileA macro mangles on import.
        var legacy: BOOLEAN = 1
        return SetFileInformationByHandle(handle, FileDispositionInfo, &legacy,
                                          DWORD(MemoryLayout<BOOLEAN>.size)) ? 0 : GetLastError()
    }

    /// Removes the regular file `name` from `directory`. A reparse point or a
    /// folder of that name is refused, not followed or removed.
    private static func removeLeftover(_ name: String, in directory: HANDLE?, folder: String) throws {
        var leftover: HANDLE?
        try check(name.withCString(encodedAs: UTF16.self) {
            winfs_open_at(directory, $0, WINFS_OPEN_FILE_READ, &leftover, nil)
        }, "cannot open the leftover \(name) in \(folder)")
        defer { CloseHandle(leftover) }
        // The same file again, now with the DELETE access a winfs read lacks.
        let deletable = ReOpenFile(leftover, DWORD(DELETE),
                                   DWORD(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE),
                                   DWORD(FILE_FLAG_OPEN_REPARSE_POINT))
        guard let deletable, deletable != INVALID_HANDLE_VALUE else {
            throw failure(GetLastError(), "cannot remove the leftover \(name) in \(folder)")
        }
        defer { CloseHandle(deletable) }
        try check(delete(deletable), "cannot remove the leftover \(name) in \(folder)")
    }

    private static func isUnsupported(_ error: DWORD) -> Bool {
        error == DWORD(ERROR_INVALID_PARAMETER) || error == DWORD(ERROR_NOT_SUPPORTED)
            || error == DWORD(ERROR_INVALID_FUNCTION)
    }

    private static func check(_ error: DWORD, _ what: @autoclosure () -> String) throws {
        guard error == DWORD(ERROR_SUCCESS) else { throw failure(error, what()) }
    }

    private static func failure(_ error: DWORD, _ what: String) -> VPhoneSignError {
        .signingFailed("\(what): Win32 error \(error)")
    }
}
#endif
