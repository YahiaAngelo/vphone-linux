// vphone-windows overlay (new file): the Windows half of `cfw install`
// against a VM booted into the SSH ramdisk.
//
// Linux mounts the ramdisk's /mnt1 (System), /mnt7 (xART) and /mnt6 (Preboot)
// with sshfs and the decrypted cryptex images with the apfs kernel module, then
// runs the shared guest half of the installer on those mounts. Windows has no
// FUSE and no APFS driver, so the same guest half runs on SFTP roots instead
// (VPhoneConfinedDirectory.remote):
// - the guest volumes: an SFTP session to the ramdisk's
//   /usr/libexec/sftp-server (its dropbear has no SFTP subsystem), through
//   Windows OpenSSH and tools/usbmux-connect.py as the ProxyCommand, the
//   invocation tools/ssh-ramdisk-windows-shell.py uses; tree copies into the
//   guest spread over a pool of VPHONE_SFTP_SESSIONS (default 4) such
//   sessions, the extra ones opened on first use (fewer when the guest
//   refuses more connections);
// - each cryptex image: tools/windows-apfs's apfs-sftp-server, a read-only
//   SFTP server for one APFS volume on its standard streams;
// - the dyld shared cache: the `cfw patch-dsc-*` verbs open files by path, so
//   they patch a local mirror of the guest's cache folder, and every change is
//   written back before the guest copy is read again (VPhoneDyldCacheMirror);
// - bundle seals: rcodesign signs a local copy of the bundle, and only the
//   files it changed are written back, with the guest file's mode and owner.
//
// Connection (environment):
// - the usbmux daemon tools/windows_vm.py started for the VM (vusb-muxd.py):
//   VPHONE_WINDOWS_RUN=<run directory> (its state.json names the mux port, the
//   ECID and the VM, all checked against this VM), or the address itself in
//   VPHONE_MUX_ADDRESS or USBMUXD_SOCKET_ADDRESS (HOST:PORT, as
//   usbmux-connect.py reads it). VPHONE_ECID, when set, must be the VM's.
// - VPHONE_SSH (default %SystemRoot%\System32\OpenSSH\ssh.exe), VPHONE_PYTHON
//   (default the workspace's toolchain/python-*/python.exe), VPHONE_SSH_ASKPASS
//   (default a helper printing the ramdisk's password, alpine),
//   VPHONE_GUEST_SFTP_SERVER (default /usr/libexec/sftp-server).
// - VPHONE_GUEST_SYSTEM/XART/PREBOOT as on Linux (/mnt1, /mnt7, /mnt6).
// - VPHONE_APFS_SFTP_SERVER (default .build/windows-apfs/apfs-sftp-server.exe
//   in the checkout) and VPHONE_CLANG64_BIN (default the workspace's
//   toolchain/msys64/clang64/bin, which that server's DLLs need on PATH).
#if os(Windows)
import ArgumentParser
import CryptoKit
import Foundation
import VPhoneCoreKit
import WinSDK

// MARK: - Run state

/// What one Windows `cfw install` reaches over SFTP: the guest volume roots
/// and the cryptex image roots by their work-folder name, the sessions behind
/// them, the dyld cache mirror and its seed. A reference, so the installer (a
/// value) shares it with every copy of itself during the run.
final class VPhoneWindowsGuestState: @unchecked Sendable {
    private let lock = NSLock()
    private var roots: [String: VPhoneConfinedDirectory] = [:]
    /// Sessions that end with their name (a cryptex image's server).
    private var owned: [String: VPhoneSFTPSession] = [:]
    /// Sessions that end with the run (the guest's).
    private var shared: [VPhoneSFTPSession] = []
    private var currentWork: VPhoneCustomFirmwareInstaller.WorkDirectory?
    private var mirror: VPhoneDyldCacheMirror?
    /// An image tree this run copied onto the guest System volume, kept served
    /// until the dyld cache mirror is made (see `keepSeed`).
    private var seed: (destination: String, root: VPhoneConfinedDirectory, session: VPhoneSFTPSession)?

    var work: VPhoneCustomFirmwareInstaller.WorkDirectory? {
        lock.lock()
        defer { lock.unlock() }
        return currentWork
    }

    var dyldCacheMirror: VPhoneDyldCacheMirror? {
        get {
            lock.lock()
            defer { lock.unlock() }
            return mirror
        }
        set {
            lock.lock()
            defer { lock.unlock() }
            mirror = newValue
        }
    }

    func begin(work: VPhoneCustomFirmwareInstaller.WorkDirectory, session: VPhoneSFTPSession) {
        lock.lock()
        defer { lock.unlock() }
        currentWork = work
        shared.append(session)
    }

    /// `root` under `name`; with `session`, that session ends when the name is
    /// released.
    func register(_ name: String, root: VPhoneConfinedDirectory, ending session: VPhoneSFTPSession? = nil) {
        lock.lock()
        defer { lock.unlock() }
        roots[name] = root
        if let session {
            owned[name] = session
        }
    }

    func root(_ name: String) throws -> VPhoneConfinedDirectory {
        lock.lock()
        defer { lock.unlock() }
        guard let root = roots[name] else {
            throw ValidationError("The guest volume or image \(name) is not open in this CFW run.")
        }
        return root
    }

    func release(_ name: String) {
        lock.lock()
        let session = owned.removeValue(forKey: name)
        roots[name] = nil
        lock.unlock()
        session?.shutdown()
    }

    /// Keep the image registered as `name` served when it is released: its
    /// tree at `root` was just copied to `destination` on the guest System
    /// volume, so the dyld cache mirror can read those bytes on this host
    /// rather than back from the guest. Ends with `endSeed` or the run.
    func keepSeed(_ name: String, root: VPhoneConfinedDirectory, copiedTo destination: String) {
        lock.lock()
        guard let session = owned.removeValue(forKey: name) else {
            lock.unlock()
            return
        }
        let previous = seed?.session
        seed = (destination, root, session)
        lock.unlock()
        previous?.shutdown()
    }

    /// The kept tree's folder that became `relative` on the guest System
    /// volume, if one was kept and has it.
    func seed(for relative: String) -> VPhoneConfinedDirectory? {
        lock.lock()
        let seed = seed
        lock.unlock()
        guard let seed, relative.hasPrefix(seed.destination + "/") else { return nil }
        return try? seed.root.directory(String(relative.dropFirst(seed.destination.count + 1)))
    }

    func endSeed() {
        lock.lock()
        let session = seed?.session
        seed = nil
        lock.unlock()
        session?.shutdown()
    }

    func closeAll() {
        lock.lock()
        let sessions = Array(owned.values) + shared + (seed.map { [$0.session] } ?? [])
        owned = [:]
        shared = []
        seed = nil
        roots = [:]
        mirror = nil
        currentWork = nil
        lock.unlock()
        for session in sessions {
            session.shutdown()
        }
    }
}

// MARK: - Guest connection

/// The ssh.exe invocation that runs the ramdisk's sftp-server through the
/// VM's usbmux daemon.
struct VPhoneWindowsGuestTransport {
    let ssh: String
    let proxyCommand: String
    let muxAddress: String
    let sftpServer: String

    init(connection: VPhoneLinuxGuestConnection, bundlePath: String, environment: [String: String]) throws {
        muxAddress = try Self.muxAddress(connection: connection, bundlePath: bundlePath, environment: environment)
        let systemRoot = environment.first { $0.key.uppercased() == "SYSTEMROOT" }?.value ?? "C:\\Windows"
        ssh = try Self.existing(
            environment["VPHONE_SSH"].flatMap { $0.isEmpty ? nil : $0 } ?? "\(systemRoot)\\System32\\OpenSSH\\ssh.exe",
            "ssh.exe (Windows OpenSSH; set VPHONE_SSH)",
        )
        let python = try Self.existing(Self.python(environment), "python.exe (set VPHONE_PYTHON)")
        let connector = try Self.existing(
            URL(fileURLWithPath: vphoneLinuxRoot()).appendingPathComponent("tools/usbmux-connect.py").path,
            "tools/usbmux-connect.py (set VPHONE_LINUX_ROOT to the vphone-linux checkout)",
        )
        // OpenSSH expands %-tokens in ProxyCommand before running it.
        proxyCommand = Self.commandLine([python, "-B", "-u", connector, "proxy", "22"])
            .replacingOccurrences(of: "%", with: "%%")
        let server = environment["VPHONE_GUEST_SFTP_SERVER"] ?? "/usr/libexec/sftp-server"
        guard server.hasPrefix("/"), !server.contains(where: { $0 == "\0" || $0 == " " || $0 == "'" || $0 == "\"" }) else {
            throw ValidationError("VPHONE_GUEST_SFTP_SERVER must be an absolute guest path without spaces or quotes.")
        }
        sftpServer = server
    }

    /// The options tools/ssh-ramdisk-windows-shell.py passes, without a
    /// terminal, plus the keep-alive the Linux sshfs mounts use.
    var arguments: [String] {
        [
            ssh, "-F", "NUL", "-T",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=NUL",
            "-o", "GlobalKnownHostsFile=NUL",
            "-o", "ProxyCommand=\(proxyCommand)",
            "-o", "NumberOfPasswordPrompts=1",
            "-o", "ConnectTimeout=15",
            "-o", "PreferredAuthentications=password,keyboard-interactive",
            "-o", "ServerAliveInterval=15",
            "-o", "LogLevel=ERROR",
            "root@vphone", sftpServer,
        ]
    }

    func environment(
        _ inherited: [String: String],
        connection: VPhoneLinuxGuestConnection,
        askpass: String,
    ) -> [String: String] {
        var result = inherited
        for (key, value) in connection.environment([:], askpass: askpass) {
            Self.set(&result, key, value)
        }
        Self.set(&result, "USBMUXD_SOCKET_ADDRESS", muxAddress)
        return result
    }

    /// Set `key`, replacing any spelling of it: Windows names are
    /// case-insensitive, and a second spelling would be a second variable.
    static func set(_ environment: inout [String: String], _ key: String, _ value: String) {
        for existing in environment.keys where existing.uppercased() == key.uppercased() {
            environment[existing] = nil
        }
        environment[key] = value
    }

    /// Python's subprocess.list2cmdline, the quoting ssh-ramdisk-windows-shell.py uses.
    static func commandLine(_ arguments: [String]) -> String {
        arguments.map { argument -> String in
            guard argument.isEmpty || argument.contains(where: { $0 == " " || $0 == "\t" || $0 == "\"" }) else {
                return argument
            }
            var result = "\""
            var backslashes = 0
            for character in argument {
                if character == "\\" {
                    backslashes += 1
                    continue
                }
                if character == "\"" {
                    result += String(repeating: "\\", count: backslashes * 2 + 1) + "\""
                } else {
                    result += String(repeating: "\\", count: backslashes) + String(character)
                }
                backslashes = 0
            }
            return result + String(repeating: "\\", count: backslashes * 2) + "\""
        }.joined(separator: " ")
    }

    private static func existing(_ path: String, _ what: String) throws -> String {
        let native = VPhoneWindowsFiles.win32Path(path)
        guard FileManager.default.fileExists(atPath: native) else {
            throw ValidationError("\(what) was not found at \(native).")
        }
        return native
    }

    /// The workspace's toolchain Python (the interpreter the harness tools
    /// run under), else the first python.exe on PATH.
    private static func python(_ environment: [String: String]) -> String {
        if let python = environment["VPHONE_PYTHON"], !python.isEmpty {
            return python
        }
        let toolchain = URL(fileURLWithPath: vphoneLinuxRoot()).deletingLastPathComponent()
            .appendingPathComponent("toolchain")
        let versions = ((try? FileManager.default.contentsOfDirectory(atPath: toolchain.path)) ?? [])
            .filter { $0.hasPrefix("python-") && !$0.hasSuffix(".zip") }
            .sorted()
        for version in versions.reversed() {
            let candidate = toolchain.appendingPathComponent(version).appendingPathComponent("python.exe").path
            if FileManager.default.fileExists(atPath: candidate) {
                return candidate
            }
        }
        let path = environment.first { $0.key.uppercased() == "PATH" }?.value ?? ""
        for directory in path.split(separator: ";") {
            let candidate = "\(directory)\\python.exe"
            if FileManager.default.fileExists(atPath: candidate) {
                return candidate
            }
        }
        return "python.exe"
    }

    /// HOST:PORT of the VM's usbmux daemon.
    private static func muxAddress(
        connection: VPhoneLinuxGuestConnection,
        bundlePath: String,
        environment: [String: String],
    ) throws -> String {
        for key in ["VPHONE_MUX_ADDRESS", "USBMUXD_SOCKET_ADDRESS"] {
            if let value = environment[key], !value.isEmpty {
                return try validated(value, key)
            }
        }
        guard let run = environment["VPHONE_WINDOWS_RUN"], !run.isEmpty else {
            throw ValidationError("""
                No usbmux daemon is named for the SSH ramdisk. Set VPHONE_WINDOWS_RUN to the run \
                directory tools/windows_vm.py booted this VM in (its state.json names the mux port), \
                or VPHONE_MUX_ADDRESS (or USBMUXD_SOCKET_ADDRESS) to 127.0.0.1:<mux port>.
                """)
        }
        let statePath = URL(fileURLWithPath: run).appendingPathComponent("state.json").path
        guard let data = FileManager.default.contents(atPath: statePath),
              let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else {
            throw ValidationError("VPHONE_WINDOWS_RUN: no running VM state in \(statePath). Boot the VM with tools/windows_vm.py first.")
        }
        guard let ports = state["ports"] as? [String: Any], let port = (ports["mux"] as? NSNumber)?.intValue,
              (1 ... 65535).contains(port)
        else {
            throw ValidationError("VPHONE_WINDOWS_RUN: \(statePath) has no mux port; the VM was started without a mux daemon.")
        }
        let selected = UInt64(connection.ecid, radix: 16)
        guard let ecid = state["ecid"] as? String,
              let value = UInt64(ecid.lowercased().hasPrefix("0x") ? String(ecid.dropFirst(2)) : ecid, radix: 16),
              value == selected
        else {
            throw ValidationError("VPHONE_WINDOWS_RUN: \(statePath) is for ECID \((state["ecid"] as? String) ?? "?"), not this VM's \(connection.ecid).")
        }
        if let vm = state["vm"] as? String, normalized(vm) != normalized(bundlePath) {
            throw ValidationError("VPHONE_WINDOWS_RUN: \(statePath) is running \(vm), not \(bundlePath).")
        }
        return "127.0.0.1:\(port)"
    }

    private static func validated(_ value: String, _ key: String) throws -> String {
        guard let colon = value.lastIndex(of: ":"), colon != value.startIndex,
              let port = Int(value[value.index(after: colon)...]), (1 ... 65535).contains(port)
        else {
            throw ValidationError("\(key) must be HOST:PORT.")
        }
        return value
    }

    private static func normalized(_ path: String) -> String {
        var result = path.replacingOccurrences(of: "\\", with: "/").lowercased()
        for prefix in ["//?/unc/", "//?/"] where result.hasPrefix(prefix) {
            result = (prefix == "//?/unc/" ? "//" : "") + result.dropFirst(prefix.count)
        }
        while result.count > 3, result.hasSuffix("/") {
            result.removeLast()
        }
        return result
    }
}

// MARK: - Installer steps

extension VPhoneCustomFirmwareInstaller {
    /// Open the guest's System, xART and Preboot (mounted by the ramdisk's
    /// mount_filesystems) as SFTP roots named system, xart and preboot.
    func openWindowsGuestVolumes(
        connection: VPhoneLinuxGuestConnection,
        bundlePath: String,
        work: WorkDirectory,
        environment: [String: String],
    ) throws {
        let transport = try VPhoneWindowsGuestTransport(connection: connection, bundlePath: bundlePath, environment: environment)
        let askpass: String
        if let custom = environment["VPHONE_SSH_ASKPASS"], !custom.isEmpty {
            askpass = VPhoneWindowsFiles.win32Path(custom)
        } else {
            try work.directory.writeFile(
                "ssh-askpass.cmd", contents: Data("@echo off\r\necho alpine\r\n".utf8), mode: 0o700)
            askpass = VPhoneWindowsFiles.win32Path(work.file("ssh-askpass.cmd").path)
        }
        print("[*] SFTP to the SSH ramdisk (ECID \(connection.ecid)) through usbmux at \(transport.muxAddress)")
        let arguments = transport.arguments
        let sessionEnvironment = transport.environment(environment, connection: connection, askpass: askpass)
        let session: VPhoneSFTPSession
        do {
            session = try VPhoneSFTPSession(arguments: arguments, environment: sessionEnvironment)
        } catch {
            throw ValidationError("""
                Could not open an SFTP session on the SSH ramdisk (\(transport.sftpServer) over ssh, usbmux \
                \(transport.muxAddress)): \(error). Boot the VM into the SSH ramdisk with its mux daemon, check \
                `python tools/ssh-ramdisk-windows-shell.py <run> id`, then install CFW again.
                """)
        }
        // Tree copies spread over more ssh connections, each its own dropbear
        // and sftp-server in the guest, opened when a copy first needs them.
        session.enablePool(size: VPhoneSFTPSession.configuredPoolSize, report: { print("  \($0)") }) {
            try VPhoneSFTPSession(arguments: arguments, environment: sessionEnvironment)
        }
        windowsGuest.begin(work: work, session: session)
        for (name, path) in [("system", connection.system), ("xart", connection.xart), ("preboot", connection.preboot)] {
            let root = try Self.mountedGuestRoot(session: session, path: path)
            windowsGuest.register(name, root: root)
            print("[+] guest \(path) open as \(name)")
        }
    }

    /// The volume mounted at `path` in the ramdisk. Its file system ID must
    /// differ from its parent's (Linux's st_dev test on the sshfs mount); an
    /// unmounted /mntN is an empty ramdisk folder and is refused.
    private static func mountedGuestRoot(session: VPhoneSFTPSession, path: String) throws -> VPhoneConfinedDirectory {
        let trimmed = path.count > 1 && path.hasSuffix("/") ? String(path.dropLast()) : path
        guard let slash = trimmed.lastIndex(of: "/"), trimmed.index(after: slash) != trimmed.endIndex else {
            throw ValidationError("The guest path \(path) does not name a mount point.")
        }
        let parent = slash == trimmed.startIndex ? "/" : String(trimmed[..<slash])
        let leaf = String(trimmed[trimmed.index(after: slash)...])
        do {
            return try VPhoneConfinedDirectory.remote(session: session, path: parent).mountedVolume(leaf)
        } catch VPhoneConfinedDirectoryError.unsupported {
            print("[!] the ramdisk's sftp-server has no statvfs@openssh.com; \(trimmed) is used without a mount check")
            return try VPhoneConfinedDirectory.remote(session: session, path: trimmed)
        } catch VPhoneConfinedDirectoryError.missing {
            throw ValidationError("""
                Nothing is mounted at \(trimmed) in the SSH ramdisk. Run \
                `python tools/ssh-ramdisk-windows-shell.py <run> '/bin/bash /usr/bin/mount_filesystems'`, or point \
                VPHONE_GUEST_SYSTEM, VPHONE_GUEST_XART and VPHONE_GUEST_PREBOOT at the volumes, then install CFW again.
                """)
        }
    }

    /// Serve a decrypted cryptex image read-only with apfs-sftp-server and
    /// register its volume root under the mount point's name.
    func attachWindowsCryptex(_ image: URL, at mountPoint: URL) throws -> String {
        let environment = ProcessInfo.processInfo.environment
        let workspace = URL(fileURLWithPath: vphoneLinuxRoot()).deletingLastPathComponent()
        let server = VPhoneWindowsFiles.win32Path(
            environment["VPHONE_APFS_SFTP_SERVER"].flatMap { $0.isEmpty ? nil : $0 }
                ?? URL(fileURLWithPath: vphoneLinuxRoot()).appendingPathComponent(".build/windows-apfs/apfs-sftp-server.exe").path,
        )
        guard FileManager.default.fileExists(atPath: server) else {
            throw ValidationError("apfs-sftp-server was not found at \(server). Build it with tools/windows-apfs/build.sh, or set VPHONE_APFS_SFTP_SERVER.")
        }
        var serverEnvironment = environment
        let clang64 = VPhoneWindowsFiles.win32Path(
            environment["VPHONE_CLANG64_BIN"].flatMap { $0.isEmpty ? nil : $0 }
                ?? workspace.appendingPathComponent("toolchain/msys64/clang64/bin").path,
        )
        if FileManager.default.fileExists(atPath: clang64) {
            let path = environment.first { $0.key.uppercased() == "PATH" }?.value ?? ""
            VPhoneWindowsGuestTransport.set(&serverEnvironment, "Path", path.isEmpty ? clang64 : "\(clang64);\(path)")
        }
        let commands = [server, "--", VPhoneWindowsFiles.win32Path(image.path)]
        let session: VPhoneSFTPSession
        do {
            session = try VPhoneSFTPSession(arguments: commands, environment: serverEnvironment)
        } catch {
            throw ValidationError("apfs-sftp-server could not serve \(image.lastPathComponent): \(error)")
        }
        // APFS decoding and the pipe are served by one thread per process.
        // The staged image is read-only and each server pins it with a
        // deny-write/deny-delete handle; all sessions see the same volume.
        if let value = environment["WARWIN_SETUP_APFS_LANES"], let lanes = Int(value), lanes > 1 {
            let childEnvironment = serverEnvironment
            session.enablePool(size: min(lanes, 8), report: { print("  [cryptex APFS] \($0)") }) {
                try VPhoneSFTPSession(arguments: commands, environment: childEnvironment)
            }
        }
        do {
            let root = try VPhoneConfinedDirectory.remote(session: session, path: "/")
            windowsGuest.register(mountPoint.lastPathComponent, root: root, ending: session)
        } catch {
            session.shutdown()
            throw error
        }
        print("[+] \(image.lastPathComponent): served read-only by apfs-sftp-server")
        return "apfs-sftp-server"
    }

    func detachWindowsImage(at mount: URL) {
        windowsGuest.release(mount.lastPathComponent)
    }

    /// The local mirror of the guest's dyld cache folder (see
    /// VPhoneDyldCacheMirror), made once per run in the work folder from the
    /// folder at `relative` on the System volume. When this run copied that
    /// folder from a cryptex image (`keepSeed`), the image's copy seeds it.
    func windowsDyldCacheMirror(of directory: VPhoneConfinedDirectory, relative: String) throws -> String {
        if let mirror = windowsGuest.dyldCacheMirror {
            return mirror.localPath
        }
        defer { windowsGuest.endSeed() }
        guard let work = windowsGuest.work else {
            throw ValidationError("The dyld cache mirror needs the CFW work folder.")
        }
        let name = "dsc-mirror"
        _ = try work.directory.removeItem(name)
        _ = try work.directory.directory(name, create: true, mode: 0o700)
        let mirror = try VPhoneDyldCacheMirror(remote: directory, local: work.file(name), seed: windowsGuest.seed(for: relative))
        windowsGuest.dyldCacheMirror = mirror
        return mirror.localPath
    }

    /// Seal a bundle on a remote System volume: copy it into the work folder,
    /// run the same `rcodesign sign --shallow` Linux runs on its sshfs mount,
    /// and write back only the files rcodesign changed or added (the seal and
    /// the executable), each as a new file with the guest file's mode and
    /// owner (root:wheel, 0644 for a new one). A file rcodesign removed is
    /// removed. A symbolic link in the bundle cannot be reproduced in a
    /// Windows copy and is refused.
    func sealRemoteGuestBundle(system: VPhoneConfinedDirectory, bundle: String) throws {
        guard let work = windowsGuest.work else {
            throw ValidationError("Sealing \(bundle) needs the CFW work folder.")
        }
        let scratch = "seal-\(UUID().uuidString)"
        _ = try work.directory.directory(scratch, create: true, mode: 0o700)
        defer { _ = try? work.directory.removeItem(scratch) }
        let leaf = bundle.split(separator: "/").last.map(String.init) ?? bundle
        let local = work.file(scratch).appendingPathComponent(leaf, isDirectory: true)
        try FileManager.default.createDirectory(at: local, withIntermediateDirectories: false)
        var before: [String: (digest: SHA256.Digest, mode: mode_t, owner: (uid: uid_t, gid: gid_t))] = [:]
        var directories = Set<String>()
        try Self.copyBundle(system.directory(bundle), to: local, prefix: "", bundle: bundle, files: &before, directories: &directories)

        _ = try tool(rcodesignPath(), [
            "sign", "--shallow", "--timestamp-url", "none",
            VPhoneWindowsFiles.win32Path(local.path),
        ])

        var after: [String: SHA256.Digest] = [:]
        var afterDirectories = Set<String>()
        try Self.scanLocal(local, prefix: "", files: &after, directories: &afterDirectories)
        for directory in afterDirectories.subtracting(directories).sorted() {
            _ = try system.directory("\(bundle)/\(directory)", create: true, mode: 0o755)
        }
        var written: [String] = []
        for (relative, digest) in after.sorted(by: { $0.key < $1.key }) where before[relative]?.digest != digest {
            let prior = before[relative]
            try system.replaceFile(
                "\(bundle)/\(relative)",
                fromFileAt: local.appendingPathComponent(relative),
                mode: prior?.mode ?? 0o644,
                owner: prior?.owner ?? Self.guestOwner,
            )
            written.append(relative)
        }
        for relative in before.keys.sorted() where after[relative] == nil {
            _ = try system.removeItem("\(bundle)/\(relative)")
            written.append("-\(relative)")
        }
        print("  [·] \(bundle): rcodesign sealed a local copy; wrote back \(written.isEmpty ? "nothing" : written.joined(separator: ", "))")
    }

    private static func copyBundle(
        _ source: VPhoneConfinedDirectory,
        to local: URL,
        prefix: String,
        bundle: String,
        files: inout [String: (digest: SHA256.Digest, mode: mode_t, owner: (uid: uid_t, gid: gid_t))],
        directories: inout Set<String>,
    ) throws {
        for name in try source.entries() {
            let relative = prefix.isEmpty ? name : "\(prefix)/\(name)"
            guard let status = try source.status(name) else { continue }
            switch status.kind {
            case .directory:
                directories.insert(relative)
                let child = local.appendingPathComponent(name, isDirectory: true)
                try FileManager.default.createDirectory(at: child, withIntermediateDirectories: false)
                try copyBundle(source.directory(name), to: child, prefix: relative, bundle: bundle, files: &files, directories: &directories)
            case .regular:
                let data = try source.readData(name)
                try data.write(to: local.appendingPathComponent(name))
                files[relative] = (SHA256.hash(data: data), status.st_mode & 0o7777, (status.st_uid, status.st_gid))
            default:
                throw ValidationError("""
                    \(bundle)/\(relative) is not a plain file or folder: a Windows copy of the bundle cannot \
                    reproduce it for rcodesign, so the bundle cannot be sealed on Windows.
                    """)
            }
        }
    }

    private static func scanLocal(
        _ local: URL,
        prefix: String,
        files: inout [String: SHA256.Digest],
        directories: inout Set<String>,
    ) throws {
        for name in try FileManager.default.contentsOfDirectory(atPath: local.path) {
            let relative = prefix.isEmpty ? name : "\(prefix)/\(name)"
            let url = local.appendingPathComponent(name)
            var isDirectory: ObjCBool = false
            guard FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory) else { continue }
            if isDirectory.boolValue {
                directories.insert(relative)
                try scanLocal(url, prefix: relative, files: &files, directories: &directories)
            } else {
                files[relative] = try SHA256.hash(data: Data(contentsOf: url))
            }
        }
    }
}

// MARK: - Dyld cache mirror

/// A local copy of the guest's dyld shared cache folder for the
/// `cfw patch-dsc-*` verbs, which open the cache files by path.
///
/// Every regular file is pulled once, with a digest per 64 KiB block, over the
/// guest session's pool. Given a `seed` (the image folder this run copied the
/// guest's folder from), a file is read from the seed instead when the seed's
/// file has its name and size and sampled blocks read the same on both sides
/// (VPhoneConfinedDirectory+Seed.swift; a same-size difference only between
/// the samples goes unseen). The baseline keeps the guest file's size, time,
/// mode and owner either way. `sync` then writes back what changed locally:
/// the changed blocks of a file whose size is the same, the whole file (with
/// the guest file's mode and owner, or root:wheel 0644 for a new one)
/// otherwise; a file removed locally is removed on the guest. After that it
/// pulls again every guest file that changed under it (by size or
/// modification time, or named in `refreshing`): the undo record the
/// installer writes through the System root. A failed write-back leaves the
/// two copies apart, so every later `sync` refuses.
final class VPhoneDyldCacheMirror: @unchecked Sendable {
    static let blockSize = 64 << 10
    static let transferSize = 8 << 20

    /// The folder the verbs are given (a work-folder URL path, like every
    /// staged file they get).
    let localPath: String
    private let local: URL
    private let remote: VPhoneConfinedDirectory
    private let session: VPhoneSFTPSession
    private let remotePath: String

    private struct Baseline {
        /// 16 bytes of SHA-256 per block of the local copy.
        var digests: [UInt8]
        var size: UInt64
        var remoteSize: UInt64
        var remoteTime: UInt32?
        var mode: mode_t
        var owner: (uid: uid_t, gid: gid_t)
    }

    private var files: [String: Baseline] = [:]
    /// Guards `files` while the first pull fills it from several lanes.
    private let filesLock = NSLock()
    private var failure: Error?

    init(remote: VPhoneConfinedDirectory, local: URL, seed: VPhoneConfinedDirectory? = nil) throws {
        guard let session = remote.remoteSession else {
            throw ValidationError("The dyld cache mirror needs a remote cache folder.")
        }
        self.remote = remote
        self.session = session
        self.local = local
        localPath = local.path
        remotePath = try remote.path
        var entries: [(name: String, status: VPhoneWindowsFileStatus)] = []
        for name in try remote.entries() {
            if let status = try remote.status(name), status.isRegularFile {
                entries.append((name, status))
            }
        }
        let total = entries.reduce(UInt64(0)) { $0 + $1.status.size }
        let available = (try? local.resourceValues(forKeys: [.volumeAvailableCapacityKey]).volumeAvailableCapacity)
            .flatMap { $0 }.map(UInt64.init) ?? .max
        guard available > total + (1 << 30) else {
            throw ValidationError("""
                Mirroring the guest's dyld cache needs \(total >> 20) MiB in \(local.path) and 1 GiB to spare, \
                but \(available >> 20) MiB are free. Pass a --work-parent with more space.
                """)
        }
        let source = seed.map { (try? $0.path).map { " (seeded from the OS cryptex image's \($0) where its files sample the same)" } ?? "" } ?? ""
        print("[*] mirroring the guest's dyld cache (\(entries.count) files, \(total >> 20) MiB) for the cache patches\(source)")
        let start = Date()
        let report = try remote.fetchRegularFiles(entries, seed: seed, lanes: VPhoneSFTPSession.configuredPoolSize) { [self] name, status, file in
            let base = try download(file, as: name, like: status)
            filesLock.lock()
            files[name] = base
            filesLock.unlock()
            return base.size
        }
        for refusal in report.refused {
            print("  [·] dyld cache mirror: \(refusal.name) pulled from the guest: \(refusal.reason)")
        }
        let seconds = { (value: Double) in String(format: "%.0fs", value) }
        let pulled = "\(report.remoteFiles) pulled from the guest (\(report.remoteBytes >> 20) MiB, \(seconds(report.remoteSeconds)))"
        if seed == nil {
            print("[+] dyld cache mirror ready after \(seconds(Date().timeIntervalSince(start))): \(pulled)")
        } else {
            print("""
                [+] dyld cache mirror ready after \(seconds(Date().timeIntervalSince(start))): \(report.seededFiles) from the \
                OS cryptex image (\(report.seededBytes >> 20) MiB, \(seconds(report.seededSeconds))), sampled with \
                \(report.sampledBytes >> 10) KiB read from the guest (\(seconds(report.sampledSeconds))); \(pulled); \
                times summed over the lanes
                """)
        }
    }

    /// Write local changes back to the guest, then take guest-side changes.
    func sync(refreshing names: Set<String> = []) throws {
        if let failure {
            throw ValidationError("The guest's dyld cache and its local mirror are out of step after an earlier write-back failure: \(failure)")
        }
        do {
            try push()
            try refresh(names)
        } catch {
            failure = error
            throw error
        }
    }

    // MARK: Pull

    private func pull(_ name: String, _ status: VPhoneWindowsFileStatus) throws {
        files[name] = try download(remote.openRegularFile(name), as: name, like: status)
    }

    /// Copy `file` (the guest's `name`, or the seed's) to the local `name`,
    /// with the guest file's `status` as the baseline's remote side.
    private func download(_ file: VPhoneConfinedFile, as name: String, like status: VPhoneWindowsFileStatus) throws -> Baseline {
        let url = local.appendingPathComponent(name)
        guard FileManager.default.createFile(atPath: url.path, contents: nil) else {
            throw ValidationError("Unable to create \(url.path) for the dyld cache mirror.")
        }
        let output = try FileHandle(forWritingTo: url)
        defer { try? output.close() }
        let hasher = try BlockHasher()
        let buffer = UnsafeMutableRawBufferPointer.allocate(byteCount: Self.transferSize, alignment: 16)
        defer { buffer.deallocate() }
        var digests: [UInt8] = []
        digests.reserveCapacity(Int(status.size / UInt64(Self.blockSize) + 1) * 16)
        var offset: Int64 = 0
        while true {
            // Fills the buffer except at the end, so blocks stay aligned.
            let count = try file.read(into: buffer, at: offset)
            if count == 0 { break }
            let chunk = UnsafeRawBufferPointer(rebasing: buffer[0 ..< count])
            try output.write(contentsOf: Data(bytesNoCopy: UnsafeMutableRawPointer(mutating: chunk.baseAddress!), count: count, deallocator: .none))
            try hasher.appendDigests(of: chunk, to: &digests)
            offset += Int64(count)
        }
        return Baseline(
            digests: digests,
            size: UInt64(offset),
            remoteSize: status.size,
            remoteTime: status.posix?.modificationTime,
            mode: status.st_mode & 0o7777,
            owner: (status.st_uid, status.st_gid),
        )
    }

    private func refresh(_ names: Set<String>) throws {
        for name in try remote.entries() {
            guard let status = try remote.status(name), status.isRegularFile else { continue }
            if let base = files[name], !names.contains(name), base.remoteSize == status.size,
               base.remoteTime == status.posix?.modificationTime {
                continue
            }
            try pull(name, status)
        }
    }

    // MARK: Push

    private func push() throws {
        let manager = FileManager.default
        var present = Set<String>()
        for name in try manager.contentsOfDirectory(atPath: local.path).sorted() {
            let url = local.appendingPathComponent(name)
            var isDirectory: ObjCBool = false
            guard manager.fileExists(atPath: url.path, isDirectory: &isDirectory), !isDirectory.boolValue else { continue }
            present.insert(name)
            let size = (try manager.attributesOfItem(atPath: url.path)[.size] as? NSNumber)?.uint64Value ?? 0
            let digests = try Self.digests(of: url)
            if var base = files[name], base.size == size {
                let runs = Self.changedRuns(base.digests, digests, size: size)
                guard !runs.isEmpty else { continue }
                try write(runs, of: url, to: name)
                base.digests = digests
                try record(name, &base)
                let bytes = runs.reduce(0) { $0 + $1.length }
                print("  [·] dyld cache mirror: \(bytes >> 10) KiB of \(name) written back to the guest")
            } else {
                let prior = files[name]
                try remote.replaceFile(
                    name, fromFileAt: url,
                    mode: prior?.mode ?? 0o644,
                    owner: prior?.owner ?? VPhoneCustomFirmwareInstaller.guestOwner,
                )
                var base = Baseline(
                    digests: digests, size: size, remoteSize: 0, remoteTime: nil,
                    mode: prior?.mode ?? 0o644, owner: prior?.owner ?? VPhoneCustomFirmwareInstaller.guestOwner,
                )
                try record(name, &base)
                print("  [·] dyld cache mirror: \(name) (\(size >> 10) KiB) written back to the guest")
            }
        }
        for name in files.keys.sorted() where !present.contains(name) {
            _ = try remote.removeItem(name)
            files[name] = nil
            print("  [·] dyld cache mirror: \(name) removed on the guest")
        }
    }

    /// Note the guest file's size and time after this mirror wrote it.
    private func record(_ name: String, _ base: inout Baseline) throws {
        guard let status = try remote.status(name), status.isRegularFile else {
            throw ValidationError("The guest's \(remotePath)/\(name) is gone after the dyld cache write-back.")
        }
        base.remoteSize = status.size
        base.remoteTime = status.posix?.modificationTime
        files[name] = base
    }

    /// Write `runs` of the local file into the existing guest file, in place.
    private func write(_ runs: [(offset: UInt64, length: Int)], of url: URL, to name: String) throws {
        guard let status = try remote.status(name), status.isRegularFile else {
            throw ValidationError("The guest's \(remotePath)/\(name) is no longer a regular file.")
        }
        let input = try FileHandle(forReadingFrom: url)
        defer { try? input.close() }
        let handle = try session.open("\(remotePath)/\(name)", flags: [.write])
        do {
            for run in runs {
                try input.seek(toOffset: run.offset)
                let data = try input.read(upToCount: run.length) ?? Data()
                guard data.count == run.length else {
                    throw ValidationError("\(url.path) changed while it was written back.")
                }
                try session.write(handle, at: run.offset, data)
            }
        } catch {
            try? session.close(handle)
            throw error
        }
        try session.close(handle)
    }

    // MARK: Digests

    /// One reusable CNG context per file, including when initial pulls run on
    /// several lanes. Keep the same SHA-256 prefixes as the old Swift hash path.
    private final class BlockHasher {
        private let algorithm: BCRYPT_ALG_HANDLE
        private let hash: BCRYPT_HASH_HANDLE

        init() throws {
            var algorithm: BCRYPT_ALG_HANDLE?
            let opened = "SHA256".withCString(encodedAs: UTF16.self) {
                BCryptOpenAlgorithmProvider(&algorithm, $0, nil, 0)
            }
            guard opened == 0, let algorithm else { throw Self.failure("open", opened) }
            var hash: BCRYPT_HASH_HANDLE?
            let created = BCryptCreateHash(algorithm, &hash, nil, 0, nil, 0, ULONG(BCRYPT_HASH_REUSABLE_FLAG))
            guard created == 0, let hash else {
                _ = BCryptCloseAlgorithmProvider(algorithm, 0)
                throw Self.failure("create", created)
            }
            self.algorithm = algorithm
            self.hash = hash
        }

        deinit {
            _ = BCryptDestroyHash(hash)
            _ = BCryptCloseAlgorithmProvider(algorithm, 0)
        }

        private static func failure(_ operation: String, _ status: NTSTATUS) -> ValidationError {
            ValidationError("Cannot \(operation) the dyld mirror SHA-256 digest (CNG status \(status)).")
        }

        func appendDigests(of bytes: UnsafeRawBufferPointer, to digests: inout [UInt8]) throws {
            guard let base = bytes.baseAddress else { return }
            try withUnsafeTemporaryAllocation(of: UInt8.self, capacity: 32) { output in
                var start = 0
                while start < bytes.count {
                    let end = min(start + blockSize, bytes.count)
                    let input = UnsafeMutableRawPointer(mutating: base.advanced(by: start)).assumingMemoryBound(to: UInt8.self)
                    let updated = BCryptHashData(hash, input, ULONG(end - start), 0)
                    guard updated == 0 else { throw Self.failure("update", updated) }
                    // Finishing a reusable hash resets it for the next independent block.
                    let finished = BCryptFinishHash(hash, output.baseAddress!, 32, 0)
                    guard finished == 0 else { throw Self.failure("finish", finished) }
                    digests.append(contentsOf: output.prefix(16))
                    start = end
                }
            }
        }
    }

    private static func digests(of url: URL) throws -> [UInt8] {
        let input = try FileHandle(forReadingFrom: url)
        defer { try? input.close() }
        let hasher = try BlockHasher()
        var digests: [UInt8] = []
        while let data = try input.read(upToCount: transferSize), !data.isEmpty {
            try data.withUnsafeBytes { try hasher.appendDigests(of: $0, to: &digests) }
        }
        return digests
    }

    /// The changed blocks, merged into runs of at most `transferSize` bytes.
    private static func changedRuns(_ old: [UInt8], _ new: [UInt8], size: UInt64) -> [(offset: UInt64, length: Int)] {
        var runs: [(offset: UInt64, length: Int)] = []
        let blocks = new.count / 16
        for block in 0 ..< blocks where old.count < (block + 1) * 16 || old[block * 16 ..< (block + 1) * 16] != new[block * 16 ..< (block + 1) * 16] {
            let offset = UInt64(block) * UInt64(blockSize)
            let length = Int(min(UInt64(blockSize), size - offset))
            if let last = runs.last, last.offset + UInt64(last.length) == offset, last.length + length <= transferSize {
                runs[runs.count - 1].length += length
            } else {
                runs.append((offset, length))
            }
        }
        return runs
    }
}
#endif
