// vphone-linux (Windows): the restore backend of `vphone-cli restore`.
//
// On Linux and macOS the restore runs in process: the VPhoneRestore module
// over MobileRestoreCore (idevicerestore built as a library). The native
// Windows build has no in-process engine; it runs the standalone
// idevicerestore.exe that linux-create/build-restore-windows.sh builds with
// MSYS2 CLANG64 from the same patched MobileRestoreCore sources. This file is
// the part of VPhoneRestore's API that vphone-cli uses, with each run mapped
// onto that executable's options as `vphone_restore_bridge.c` maps
// `struct vphone_restore_options` onto idevicerestore's flags:
//
//   ecid (0 = any)  --ecid 0x<ECID>        erase       --erase
//   udid            --udid <UDID>          no_restore  --no-restore
//   cache_dir       --cache-path <dir>     shsh_only   --shsh
//   debug_level > 0 --debug                restore_dir trailing PATH
//
// plus --no-input (the bridge never sets FLAG_INTERACTIVE) and
// --logfile=NONE (the bridge's logger_set_logfile("NONE"): log lines go to
// stdout only, never to a restore_*.log beside the bundle).
//
// The offline ticket has no faithful mapping: the bridge installs a saved
// FULL TSS response through the vphone_offline_tss_lookup hook, which the
// standalone build compiles out, and -T/--ticket sends a bare AP ticket
// that loses every per-component signature (see "THE OFFLINE TICKET" in
// vphone_restore_bridge.c). `restore --offline` is refused on Windows.
//
// Environment:
//   VPHONE_IDEVICERESTORE       the idevicerestore.exe to run; default
//                               idevicerestore.exe beside vphone-cli.exe.
//   VPHONE_IDEVICERESTORE_PATH  ';'-separated directories put in front of the
//                               child's PATH for its DLLs (irecovery.dll,
//                               libimobiledevice and the CLANG64 runtime).
//   VPHONE_RESTORE_DRY_RUN=1    print the command line and stop before
//                               running it; nothing is restored or recorded.
// The child inherits everything else, including the restore engine's own
// VPHONE_RESTORE_TIMEOUT_SCALE, VPHONE_RESTORE_BOOT_ARGS_EXTRA,
// VPHONE_USBIP_PORT and USBMUXD_SOCKET_ADDRESS.
#if os(Windows)
import Foundation
import VLCompression
import VPhoneCoreKit

// MARK: - Events

/// idevicerestore's `enum loglevel`, one for one. Lower is more severe.
enum VPhoneRestoreLogLevel: Int32, Sendable, Comparable {
    case error = 0
    case warning = 1
    case notice = 2
    case info = 3
    case verbose = 4
    case debug = 5

    static func < (lhs: VPhoneRestoreLogLevel, rhs: VPhoneRestoreLogLevel) -> Bool {
        lhs.rawValue < rhs.rawValue
    }
}

/// What the backend reports besides the child's own output, which goes
/// straight to the inherited console.
enum VPhoneRestoreEvent: Sendable {
    case log(level: VPhoneRestoreLogLevel, message: String)
}

typealias VPhoneRestoreEventHandler = @Sendable (VPhoneRestoreEvent) -> Void

enum VPhoneRestoreConsole {
    /// One line per message, errors on stderr, everything at or below
    /// `level` on stdout.
    static func handler(level: VPhoneRestoreLogLevel = .info) -> VPhoneRestoreEventHandler {
        let lock = NSLock()
        return { event in
            guard case let .log(messageLevel, message) = event, messageLevel <= level else { return }
            let line = message.trimmingCharacters(in: .newlines)
            guard !line.isEmpty else { return }
            lock.lock()
            defer { lock.unlock() }
            if messageLevel == .error {
                FileHandle.standardError.write(Data("\(line)\n".utf8))
            } else {
                print(line)
            }
        }
    }
}

// MARK: - Errors

enum VPhoneRestoreBackendError: Error, Equatable, LocalizedError, CustomStringConvertible {
    case ecidEmpty
    case ecidInvalid(String)
    case ecidTooLarge(String)
    case noRestoreDirectory(URL)
    case multipleRestoreDirectories([String])
    case restoreFailed(code: Int32, reason: String)
    case shshNotProduced(URL)
    case shshMalformed(URL)
    case shshNotDecompressible(URL)
    case executableMissing(String)

    var description: String {
        switch self {
        case .ecidEmpty:
            "The ECID is empty. Enter up to 16 hexadecimal digits."
        case let .ecidInvalid(value):
            "\(value) is not a valid ECID. Enter up to 16 hexadecimal digits."
        case let .ecidTooLarge(value):
            "ECID is too long: \(value). Enter up to 16 hexadecimal digits."
        case let .noRestoreDirectory(dir):
            "No restore folder was found in \(dir.path). Prepare the firmware, then try again."
        case .multipleRestoreDirectories:
            "More than one restore folder was found. Keep only one, then try again."
        case let .restoreFailed(_, reason):
            "Restore failed. \(reason)"
        case let .shshNotProduced(dir):
            "The SHSH ticket was fetched, but no file was saved in \(dir.path). Try again."
        case let .shshMalformed(path):
            "\(path.path) is not a valid SHSH ticket. Fetch a new ticket and try again."
        case let .shshNotDecompressible(path):
            "The SHSH ticket at \(path.path) is damaged. Fetch a new ticket and try again."
        case let .executableMissing(path):
            "The Windows restore engine \(path) was not found. Build it with "
                + "linux-create/build-restore-windows.sh and set VPHONE_IDEVICERESTORE to its path "
                + "(and VPHONE_IDEVICERESTORE_PATH to the directories holding its DLLs)."
        }
    }

    var errorDescription: String? { description }
}

// MARK: - Identity (VPhoneRestore's VPhoneRestoreIdentity)

enum VPhoneRestoreIdentity {
    /// `nil` and `""` are "no ECID given"; a `0x` prefix is optional.
    static func parseECID(_ value: String?) throws -> UInt64? {
        guard let value, !value.isEmpty else { return nil }
        var raw = Substring(value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
        if raw.hasPrefix("0x") {
            raw = raw.dropFirst(2)
        }
        guard !raw.isEmpty else { throw VPhoneRestoreBackendError.ecidEmpty }
        guard raw.allSatisfy({ $0.isASCII && $0.isHexDigit }) else {
            throw VPhoneRestoreBackendError.ecidInvalid(value)
        }
        guard raw.count <= 16, let parsed = UInt64(raw, radix: 16) else {
            throw VPhoneRestoreBackendError.ecidTooLarge(value)
        }
        return parsed
    }

    static func formatECID(_ ecid: UInt64) -> String {
        String(format: "%016llX", ecid)
    }

    static func normalizeUDID(_ value: String?) -> String? {
        guard let value else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
        return trimmed.isEmpty ? nil : trimmed
    }
}

// MARK: - Layout (VPhoneRestore's VPhoneRestoreLayout)

enum VPhoneRestoreLayout {
    /// The one `iPhone*_Restore` directory in the bundle.
    static func findRestoreDirectory(in vmDir: URL) throws -> URL {
        let names = ((try? FileManager.default.contentsOfDirectory(atPath: vmDir.path)) ?? [])
            .filter { name in
                guard name.hasPrefix("iPhone"), name.hasSuffix("_Restore") else { return false }
                return (try? vmDir.appendingPathComponent(name)
                    .resourceValues(forKeys: [.isDirectoryKey]))?.isDirectory == true
            }
            .sorted()
        guard let first = names.first else {
            throw VPhoneRestoreBackendError.noRestoreDirectory(vmDir)
        }
        guard names.count == 1 else {
            throw VPhoneRestoreBackendError.multipleRestoreDirectories(names)
        }
        return vmDir.appendingPathComponent(first, isDirectory: true)
    }

    /// `<ECID as %016X>.shsh` beside the bundle, or `auto.shsh`.
    static func shshOutput(vmDir: URL, ecid: UInt64?) -> URL {
        let tag = ecid.map(VPhoneRestoreIdentity.formatECID) ?? "auto"
        return vmDir.appendingPathComponent("\(tag).shsh", isDirectory: false)
    }
}

// MARK: - idevicerestore.exe

/// One run of idevicerestore.exe: `struct vphone_restore_options` minus the
/// offline ticket, which the standalone engine cannot honor.
struct VPhoneIdeviceRestoreInvocation: Equatable {
    var restoreDirectory: URL
    var cacheDirectory: URL
    var udid: String?
    var ecid: UInt64
    var erase: Bool
    var noRestore = false
    var shshOnly = false
    var debugLevel: Int32 = 0

    /// The arguments after the executable, in the order the bridge sets them.
    var arguments: [String] {
        var arguments: [String] = []
        if ecid != 0 {
            arguments += ["--ecid", "0x" + VPhoneRestoreIdentity.formatECID(ecid)]
        }
        if let udid {
            arguments += ["--udid", udid]
        }
        if erase {
            arguments.append("--erase")
        }
        if noRestore {
            arguments.append("--no-restore")
        }
        if shshOnly {
            arguments.append("--shsh")
        }
        if debugLevel > 0 {
            arguments.append("--debug")
        }
        arguments += [
            "--no-input",
            "--cache-path", VPhoneWindowsFiles.win32Path(cacheDirectory.path),
            "--logfile=NONE",
            VPhoneWindowsFiles.win32Path(restoreDirectory.path),
        ]
        return arguments
    }
}

enum VPhoneIdeviceRestoreProcess {
    static let executableVariable = "VPHONE_IDEVICERESTORE"
    static let searchPathVariable = "VPHONE_IDEVICERESTORE_PATH"
    static let dryRunVariable = "VPHONE_RESTORE_DRY_RUN"

    static var isDryRun: Bool {
        guard let value = ProcessInfo.processInfo.environment[dryRunVariable] else { return false }
        return !value.isEmpty && value != "0"
    }

    /// `VPHONE_IDEVICERESTORE`, else idevicerestore.exe beside vphone-cli.exe.
    static func executable() -> URL {
        if let configured = ProcessInfo.processInfo.environment[executableVariable], !configured.isEmpty {
            return URL(fileURLWithPath: configured)
        }
        let selfURL = Bundle.main.executableURL
            ?? URL(fileURLWithPath: CommandLine.arguments[0]).absoluteURL
        return selfURL.deletingLastPathComponent().appendingPathComponent("idevicerestore.exe")
    }

    /// The command line as a Windows shell would take it, for display.
    static func commandLine(_ executable: URL, _ arguments: [String]) -> String {
        ([VPhoneWindowsFiles.win32Path(executable.path)] + arguments).map { argument in
            argument.isEmpty || argument.contains(where: { $0 == " " || $0 == "\t" || $0 == "\"" })
                ? "\"" + argument.replacingOccurrences(of: "\"", with: "\\\"") + "\""
                : argument
        }.joined(separator: " ")
    }

    /// Runs the invocation with the console inherited and the bundle as the
    /// working directory (where the Python bridge and the in-process engine
    /// both put the cache). Returns `false` for a dry run.
    @discardableResult
    static func run(_ invocation: VPhoneIdeviceRestoreInvocation, onEvent: VPhoneRestoreEventHandler) throws -> Bool {
        let executable = executable()
        let arguments = invocation.arguments
        let line = commandLine(executable, arguments)
        if isDryRun {
            print("[restore] dry run (\(dryRunVariable)): \(line)")
            return false
        }
        guard FileManager.default.isExecutableFile(atPath: executable.path) else {
            throw VPhoneRestoreBackendError.executableMissing(VPhoneWindowsFiles.win32Path(executable.path))
        }
        onEvent(.log(level: .verbose, message: "[restore] running \(line)"))

        var environment = ProcessInfo.processInfo.environment
        if let extra = environment[searchPathVariable], !extra.isEmpty {
            // Windows environment names are case-insensitive; Foundation keeps
            // whichever spelling the parent had ("Path" or "PATH").
            let key = environment.keys.first { $0.caseInsensitiveCompare("PATH") == .orderedSame } ?? "PATH"
            environment[key] = [extra, environment[key]].compactMap { $0 }.joined(separator: ";")
        }
        let status = try VPhoneProcessRunner.runStreaming(
            executable,
            arguments,
            cwd: invocation.cacheDirectory,
            env: environment,
        )
        guard status == 0 else {
            throw VPhoneRestoreBackendError.restoreFailed(
                code: status,
                reason: "\(executable.lastPathComponent) exited with status \(status). Check the log above for details.",
            )
        }
        return true
    }
}

// MARK: - Service (VPhoneRestore's VPhoneRestoreService)

enum VPhoneRestoreService {
    /// `restore-get-shsh` through idevicerestore.exe --shsh: fetch the TSS
    /// record into a fresh cache and save it, gzip wrapper removed, beside
    /// the VM as `<ECID>.shsh`.
    @discardableResult
    static func fetchSHSH(
        vmDir: URL,
        ecid: UInt64?,
        udid: String?,
        out: URL?,
        debugLevel: Int32 = 0,
        onEvent: @escaping VPhoneRestoreEventHandler = { _ in },
    ) throws -> URL {
        let restoreDirectory = try VPhoneRestoreLayout.findRestoreDirectory(in: vmDir)
        let cacheDirectory = vmDir
            .appendingPathComponent("vphone-shsh-\(UUID().uuidString)", isDirectory: true)
        let invocation = VPhoneIdeviceRestoreInvocation(
            restoreDirectory: restoreDirectory,
            cacheDirectory: cacheDirectory,
            udid: VPhoneRestoreIdentity.normalizeUDID(udid),
            ecid: ecid ?? 0,
            erase: true,
            shshOnly: true,
            debugLevel: debugLevel,
        )
        let fallback = out ?? VPhoneRestoreLayout.shshOutput(vmDir: vmDir, ecid: ecid)
        if VPhoneIdeviceRestoreProcess.isDryRun {
            try VPhoneIdeviceRestoreProcess.run(invocation, onEvent: onEvent)
            return fallback
        }
        try FileManager.default.createDirectory(at: cacheDirectory, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: cacheDirectory) }
        try VPhoneIdeviceRestoreProcess.run(invocation, onEvent: onEvent)

        let shshDirectory = cacheDirectory.appendingPathComponent("shsh", isDirectory: true)
        let candidates = ((try? FileManager.default.contentsOfDirectory(
            at: shshDirectory,
            includingPropertiesForKeys: nil,
        )) ?? [])
            .filter { $0.pathExtension == "shsh" }
            .sorted { $0.lastPathComponent < $1.lastPathComponent }
        guard let first = candidates.first else {
            throw VPhoneRestoreBackendError.shshNotProduced(shshDirectory)
        }
        let written = ecid.flatMap { requested in
            candidates.first { shshECID($0.lastPathComponent) == requested }
        } ?? first
        let contents = try plistData(of: Data(contentsOf: written), at: written)
        let destination = out ?? VPhoneRestoreLayout.shshOutput(
            vmDir: vmDir,
            ecid: shshECID(written.lastPathComponent) ?? ecid,
        )
        try contents.write(to: destination, options: .atomic)
        onEvent(.log(level: .notice, message: "[+] SHSH saved: \(destination.path)"))
        return destination
    }

    /// `restore-update` through idevicerestore.exe. `ticketPath` must be nil:
    /// the standalone engine has no full-TSS offline restore.
    static func restore(
        vmDir: URL,
        ecid: UInt64?,
        udid: String?,
        erase: Bool,
        noRestore: Bool = false,
        ticketPath: URL?,
        debugLevel: Int32 = 0,
        onEvent: @escaping VPhoneRestoreEventHandler = { _ in },
    ) throws {
        if ticketPath != nil {
            throw VPhoneWindowsUnsupported("offline restore", offlineReason)
        }
        try VPhoneIdeviceRestoreProcess.run(
            VPhoneIdeviceRestoreInvocation(
                restoreDirectory: VPhoneRestoreLayout.findRestoreDirectory(in: vmDir),
                cacheDirectory: vmDir,
                udid: VPhoneRestoreIdentity.normalizeUDID(udid),
                ecid: ecid ?? 0,
                erase: erase,
                noRestore: noRestore,
                debugLevel: debugLevel,
            ),
            onEvent: onEvent,
        )
    }

    static let offlineReason =
        "idevicerestore.exe cannot restore from a saved full TSS response (its -T/--ticket sends a bare "
            + "AP ticket, which loses every per-component signature); restore online instead"

    static let recoveryProbeReason =
        "the Windows build has no in-process libirecovery and idevicerestore.exe has no probe mode; "
            + "check the guest's DFU endpoint with the USB/IP exporter (tools/vusb-usbip.py) instead"

    /// The decimal ECID idevicerestore puts at the front of `<ecid>-<product>-<version>.shsh`.
    private static func shshECID(_ name: String) -> UInt64? {
        let digits = name.prefix { $0.isASCII && $0.isNumber }
        return digits.isEmpty ? nil : UInt64(digits)
    }

    /// The plist bytes of a `.shsh`: idevicerestore writes a gzipped binary
    /// plist; a plain plist passes through unchanged.
    private static func plistData(of data: Data, at path: URL) throws -> Data {
        var unwrapped = data
        if data.count >= 2, data[data.startIndex] == 0x1F, data[data.startIndex + 1] == 0x8B {
            guard let inflated = gunzip(data) else {
                throw VPhoneRestoreBackendError.shshNotDecompressible(path)
            }
            unwrapped = inflated
        }
        guard (try? PropertyListSerialization.propertyList(from: unwrapped, format: nil)) is [String: Any] else {
            throw VPhoneRestoreBackendError.shshMalformed(path)
        }
        return unwrapped
    }

    /// RFC 1952: skip the member header, inflate the raw deflate body with
    /// the Compression stand-in, and check the length trailer.
    private static func gunzip(_ data: Data) -> Data? {
        let bytes = [UInt8](data)
        guard bytes.count >= 18, bytes[2] == 8 else { return nil }
        let flags = bytes[3]
        var offset = 10
        if flags & 0x04 != 0 {
            guard offset + 2 <= bytes.count else { return nil }
            offset += 2 + Int(bytes[offset]) + Int(bytes[offset + 1]) << 8
        }
        for bit: UInt8 in [0x08, 0x10] where flags & bit != 0 {
            guard let end = bytes[min(offset, bytes.count)...].firstIndex(of: 0) else { return nil }
            offset = end + 1
        }
        if flags & 0x02 != 0 {
            offset += 2
        }
        guard offset <= bytes.count - 8 else { return nil }
        let trailer = bytes.count - 4
        let size = Int(bytes[trailer]) | Int(bytes[trailer + 1]) << 8 | Int(bytes[trailer + 2]) << 16
            | Int(bytes[trailer + 3]) << 24
        guard size > 0 else { return nil }
        var output = [UInt8](repeating: 0, count: size + 1)
        let produced = bytes[offset ..< bytes.count - 8].withContiguousStorageIfAvailable { body in
            output.withUnsafeMutableBufferPointer { destination in
                compression_decode_buffer(
                    destination.baseAddress!, destination.count,
                    body.baseAddress!, body.count, nil, COMPRESSION_ZLIB,
                )
            }
        }
        guard produced == size else { return nil }
        return Data(output[0 ..< size])
    }
}
#endif
