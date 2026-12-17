// KernelCollectionBuilder.swift — Link a staged volume into an IMG4 kernelcache.
//
// kmutil only gathers the inputs; the layout comes from the kernel collection
// builder in the host's dyld shared cache. The builder of macOS 26.4 and later
// puts the kernel's `__TEXT_EXEC` after the kexts ("kernel-last"), macOS 15 and
// 26.0–26.3 put it first ("kernel-first"), and a kernel only boots in the layout
// Apple linked it with. Every iOS 26.4+ base is kernel-last, so the host links
// it when it runs macOS 26.4 or later; the iOS 18 bases are kernel-first.
//
// When the host's builder has the other layout, a Mac (or macOS VM) running one
// with the right layout links the volume over ssh (`RemoteKernelCollectionBuilder`):
//
//   VPHONE_KMUTIL_SSH=user@host       the ssh destination (key or password)
//   VPHONE_KMUTIL_SSH_PASSWORD=...    optional: the password for ssh and sudo
//
// kmutil reads only kexts owned by root:wheel. Others it skips without a word
// and takes the host's own from /System/Library/Extensions, so the link runs as
// root on a volume chowned to root, here or on the remote Mac.
//
// vphone-linux: on Linux, a kernel-first base (the iOS 18 ones) is linked by vphone-kcbuild, dyld's open-source
// kernel collection builder (dyld-1286, the builder of macOS 15.4-15.6's kmutil) with a `kmutil create` front end,
// run locally as the user (it reads kexts whoever owns them). It takes the place of the ssh Mac, so the mixer's
// remote path (no root here, the result checked by `finalize`) links it. VPHONE_KCBUILD names the binary; else it
// is looked for beside vphone-cli and on PATH. VPHONE_KMUTIL_SSH, when set, still links on that Mac.

import Foundation
import Img4tool
import VPhonePatchKit

enum KernelCollectionBuilder {
    /// The flags of Apple's boot kernel collections: strip all, IMG4 with split
    /// read-only and executable tags.
    static let createFlags = ["-a", "arm64e", "-n", "boot", "-s", "all", "-z", "-x"]
    static let packageFlags = ["--compress", "--img4-encode", "--split-ro-rx-tags"]

    static let sshEnvironmentVariable = "VPHONE_KMUTIL_SSH"
    static let sshPasswordEnvironmentVariable = "VPHONE_KMUTIL_SSH_PASSWORD"

    /// Where a base is linked.
    enum Location {
        case host
        case remote(RemoteKernelCollectionBuilder)
    }

    static func layout(forMacOS version: OperatingSystemVersion) -> KernelCacheBase.BuilderLayout {
        let atLeast264 = version.majorVersion > 26 || (version.majorVersion == 26 && version.minorVersion >= 4)
        return atLeast264 ? .kernelLast : .kernelFirst
    }

    static func layout(forMacOS version: String) -> KernelCacheBase.BuilderLayout {
        let parts = version.split(separator: ".").compactMap { Int($0) }
        return layout(forMacOS: OperatingSystemVersion(
            majorVersion: parts.first ?? 0,
            minorVersion: parts.count > 1 ? parts[1] : 0,
            patchVersion: parts.count > 2 ? parts[2] : 0,
        ))
    }

    /// The host when its builder has the base's layout, else the ssh builder
    /// `VPHONE_KMUTIL_SSH` names, once its macOS is checked. Refuses before
    /// anything is extracted when neither can link `base`.
    static func location(
        for base: KernelCacheBase,
        environment: [String: String] = ProcessInfo.processInfo.environment,
    ) throws -> Location {
        #if os(Linux)
        if environment[sshEnvironmentVariable]?.isEmpty ?? true {
            guard base.builderLayout == .kernelFirst else {
                throw PatcherError.invalidFormat(
                    "the iOS \(base.productVersion) kernelcache must be linked kernel-last, which vphone-kcbuild (the macOS 15 builder) "
                        + "does not do; link it on a Mac running macOS 26.4 or later: \(sshEnvironmentVariable)=<user>@<host> vphone-cli fw kernelcache <vm>",
                )
            }
            guard let builder = RemoteKernelCollectionBuilder.localBuilder(environment: environment) else {
                throw PatcherError.fileNotFound(
                    "vphone-kcbuild, which links the iOS \(base.productVersion) kernelcache on Linux (VPHONE_KCBUILD=<path>, "
                        + "beside vphone-cli or on PATH; or link on a Mac: \(sshEnvironmentVariable)=<user>@<host>)",
                )
            }
            return .remote(RemoteKernelCollectionBuilder(destination: "localhost", password: nil, local: builder))
        }
        #endif
        let host = ProcessInfo.processInfo.operatingSystemVersion
        let hostLayout = layout(forMacOS: host)
        if hostLayout == base.builderLayout, FileManager.default.isExecutableFile(atPath: "/usr/bin/kmutil") {  // Linux has no kmutil
            return .host
        }
        guard let destination = environment[sshEnvironmentVariable], !destination.isEmpty else {
            let needed = base.builderLayout == .kernelLast ? "macOS 26.4 or later" : "macOS 15, or 26.0 to 26.3"
            throw PatcherError.invalidFormat(
                "the iOS \(base.productVersion) kernelcache must be linked \(base.builderLayout.rawValue), "
                    + "and the kmutil of macOS \(host.majorVersion).\(host.minorVersion) links \(hostLayout.rawValue). "
                    + "Link it on a Mac or macOS VM running \(needed) with Remote Login on: "
                    + "\(sshEnvironmentVariable)=<user>@<host> (and \(sshPasswordEnvironmentVariable)=<password> without ssh keys "
                    + "and passwordless sudo) vphone-cli fw kernelcache <vm>",
            )
        }
        let remote = RemoteKernelCollectionBuilder(destination: destination, password: environment[sshPasswordEnvironmentVariable], local: nil)
        let version = try remote.macOSVersion()
        guard layout(forMacOS: version) == base.builderLayout else {
            throw PatcherError.invalidFormat(
                "\(destination) runs macOS \(version), whose kmutil links \(layout(forMacOS: version).rawValue); "
                    + "the iOS \(base.productVersion) kernelcache must be linked \(base.builderLayout.rawValue)",
            )
        }
        return .remote(remote)
    }

    /// kmutil's arguments for the volume at `volume`, writing `<volume>.kc` beside it.
    static func kmutilArguments(volume: String, kernel: String, identifiers: [String]) -> [String] {
        var arguments = ["create"] + createFlags + ["-R", volume, "-k", kernel, "-r", "\(volume)/System/Library/Extensions"]
        for identifier in identifiers {
            arguments += ["-b", identifier]
        }
        // -B is relative to the volume root.
        let name = (volume as NSString).lastPathComponent
        return arguments + packageFlags + ["-B", "/../\(name).kc"]
    }

    /// Link the volume at `volume` on this Mac and return kmutil's IMG4 kernelcache.
    static func link(volume: URL, kernel: URL, identifiers: [String], log: URL) throws -> Data {
        try KernelCacheMixer.run("/usr/sbin/chown", ["-R", "0:0", volume.path], log: log)
        let output = volume.deletingLastPathComponent().appending(path: "\(volume.lastPathComponent).kc")
        try? FileManager.default.removeItem(at: output)
        try KernelCacheMixer.run(
            "/usr/bin/kmutil", kmutilArguments(volume: volume.path, kernel: kernel.path, identifiers: identifiers), log: log,
        )
        return try Data(contentsOf: output)
    }
}

/// Links a staged volume with the kmutil of another Mac, over the system ssh.
///
/// The volume is uploaded as a tar into a fresh directory in the remote
/// `/private/var/tmp`, renamed so its absolute path has the length the base
/// needs (`KernelCacheMixer.buildRootLength`); there root owns it, takes the
/// write bits kmutil skips a kext for, and links it. The result comes back
/// over the same connection and the directory is removed.
///
/// A password is passed to ssh through `SSH_ASKPASS` and to sudo on its
/// standard input, so nothing but the system's ssh is needed.
struct RemoteKernelCollectionBuilder {
    let destination: String
    let password: String?
    /// vphone-kcbuild, which links on this machine in place of the ssh Mac (Linux)
    let local: String?

    static func localBuilder(environment: [String: String]) -> String? {
        let fm = FileManager.default
        if let path = environment["VPHONE_KCBUILD"], !path.isEmpty {
            return fm.isExecutableFile(atPath: path) ? path : nil
        }
        var candidates: [String] = []
        if let executable = Bundle.main.executableURL?.resolvingSymlinksInPath() {
            candidates.append(executable.deletingLastPathComponent().appending(path: "vphone-kcbuild").path)
        }
        candidates += (environment["PATH"] ?? "").split(separator: ":").map { "\($0)/vphone-kcbuild" }
        return candidates.first { fm.isExecutableFile(atPath: $0) }
    }

    /// vphone-kcbuild links `staged` in place, recording in the codeless kexts' paths a volume path of the length the
    /// base was linked at (what the ssh Mac's copy below /private/var/tmp gets), and the collection goes back as the
    /// IM4P kmutil writes, for `finalize`.
    func linkLocally(builder: String, staged: URL, kernel: String, identifiers: [String], pathLength: Int, work: URL, log: URL) throws -> Data {
        let prefix = "/private/var/tmp/vphone-kc-linux/"
        guard pathLength > prefix.count, pathLength - prefix.count <= 255 else {
            throw PatcherError.invalidFormat("a kernelcache volume path of \(pathLength) characters does not fit below \(prefix)")
        }
        let codelessRoot = prefix + String(repeating: "b", count: pathLength - prefix.count)
        let name = "linked-\(UUID().uuidString.prefix(8).lowercased()).kc"
        var arguments = ["create"] + KernelCollectionBuilder.createFlags
            + ["-R", staged.path, "-k", staged.appending(path: kernel).path, "-r", staged.appending(path: "System/Library/Extensions").path]
        for identifier in identifiers {
            arguments += ["-b", identifier]
        }
        arguments += KernelCollectionBuilder.packageFlags + ["-B", "/../\(name)", "--codeless-root", codelessRoot]
        print("  [kc] linking with \(builder)")
        try KernelCacheMixer.run(builder, arguments, log: log)
        let output = staged.deletingLastPathComponent().appending(path: name)
        defer { try? FileManager.default.removeItem(at: output) }
        let collection = try Data(contentsOf: output)
        // Uncompressed: iBoot (cloudOS 18.6's iBEC) refuses this kernelcache LZFSE-compressed by the reference lzfse
        // encoder ("Kernelcache image not valid"; Apple's compressor writes smaller blocks), and takes it as it is,
        // as it takes the patched kernelcaches `fw patch` writes back uncompressed.
        let im4p = try IM4P(fourcc: "krnl", description: "KernelCacheBuilder_vphone-kcbuild", payload: collection, compression: nil).data
        return try Self.appendingPAYP(Self.splitRORXProperties(of: collection), to: im4p)
    }

    /// kmutil's `--split-ro-rx-tags`: the IM4P's PAYP properties, the file ranges iBoot maps the kernelcache by
    /// (without them it refuses it: "Kernelcache image not valid"). The file is read-only up to __DATA_SPTM, then
    /// __DATA_SPTM, __TEXT_EXEC, __TEXT_BOOT_EXEC, the writable rest and __LINKEDIT; kclo is __TEXT's address, kcep
    /// the entry point. Matches Apple's kernelcache.release.vresearch101 of cloudOS 18.6 (22G86) byte for byte.
    static func splitRORXProperties(of collection: Data) throws -> Data {
        let b = [UInt8](collection)
        func u32(_ o: Int) -> UInt64 { (0 ..< 4).reduce(0) { $0 | UInt64(b[o + $1]) << (8 * $1) } }
        func u64(_ o: Int) -> UInt64 { (0 ..< 8).reduce(0) { $0 | UInt64(b[o + $1]) << (8 * $1) } }
        guard b.count > 32, u32(0) == 0xFEED_FACF else { throw PatcherError.invalidFormat("the linked kernel collection is not a Mach-O") }
        var segments: [String: (vmaddr: UInt64, fileoff: UInt64, filesize: UInt64)] = [:]
        var entry: UInt64?
        var offset = 32
        for _ in 0 ..< Int(u32(16)) {
            guard offset + 8 <= b.count else { break }
            let cmd = u32(offset), size = Int(u32(offset + 4))
            if cmd == 0x19 {
                let name = String(decoding: b[offset + 8 ..< offset + 24].prefix { $0 != 0 }, as: UTF8.self)
                segments[name] = (u64(offset + 24), u64(offset + 40), u64(offset + 48))
            } else if cmd == 0x5, size >= 16 + 33 * 8 {
                entry = u64(offset + 16 + 32 * 8) // LC_UNIXTHREAD, ARM_THREAD_STATE64: pc after x0-x28, fp, lr, sp
            }
            offset += size
        }
        guard let s = segments["__DATA_SPTM"], let x = segments["__TEXT_EXEC"], let boot = segments["__TEXT_BOOT_EXEC"],
              let l = segments["__LINKEDIT"], let text = segments["__TEXT"], let entry,
              s.fileoff + s.filesize == x.fileoff, x.fileoff + x.filesize == boot.fileoff, boot.fileoff + boot.filesize <= l.fileoff
        else {
            throw PatcherError.invalidFormat("the linked kernel collection does not have the layout --split-ro-rx-tags describes")
        }
        let w = boot.fileoff + boot.filesize
        let properties: [(String, UInt64)] = [
            ("kcbf", boot.fileoff), ("kcbz", boot.filesize), ("kcep", entry), ("kclf", l.fileoff), ("kclo", text.vmaddr),
            ("kclz", l.filesize), ("kcrf", 0), ("kcrz", s.fileoff), ("kcsf", s.fileoff), ("kcsz", s.filesize),
            ("kcwf", w), ("kcwz", l.fileoff - w), ("kcxf", x.fileoff), ("kcxz", x.filesize),
        ]
        func length(_ n: Int) -> [UInt8] {
            guard n >= 0x80 else { return [UInt8(n)] }
            let bytes = withUnsafeBytes(of: UInt64(n).bigEndian, Array.init).drop { $0 == 0 }
            return [0x80 | UInt8(bytes.count)] + bytes
        }
        func tlv(_ tag: [UInt8], _ body: [UInt8]) -> [UInt8] { tag + length(body.count) + body }
        func integer(_ v: UInt64) -> [UInt8] {
            let bytes = Array(withUnsafeBytes(of: v.bigEndian, Array.init).drop { $0 == 0 })
            return bytes.isEmpty ? [0] : (bytes[0] & 0x80 != 0 ? [0] + bytes : bytes)
        }
        func privateTag(_ key: String) -> [UInt8] {
            var n = key.utf8.reduce(UInt32(0)) { $0 << 8 | UInt32($1) }
            var digits = [UInt8(n & 0x7F)]
            n >>= 7
            while n != 0 { digits.insert(0x80 | UInt8(n & 0x7F), at: 0); n >>= 7 }
            return [0xFF] + digits
        }
        let items = properties.flatMap { key, value in
            tlv(privateTag(key), tlv([0x30], tlv([0x16], Array(key.utf8)) + tlv([0x02], integer(value))))
        }
        return Data(tlv([0xA0], tlv([0x30], tlv([0x16], Array("PAYP".utf8)) + tlv([0x31], items))))
    }

    /// `im4p` with `payp` appended inside its top-level SEQUENCE.
    static func appendingPAYP(_ payp: Data, to im4p: Data) throws -> Data {
        let b = [UInt8](im4p)
        guard b.count > 2, b[0] == 0x30 else { throw PatcherError.invalidFormat("not an IM4P container") }
        var header = 2, bodyLength = Int(b[1])
        if b[1] & 0x80 != 0 {
            let n = Int(b[1] & 0x7F)
            header = 2 + n
            bodyLength = b[2 ..< 2 + n].reduce(0) { $0 << 8 | Int($1) }
        }
        guard header + bodyLength == b.count else { throw PatcherError.invalidFormat("the IM4P has bytes past its SEQUENCE") }
        let total = bodyLength + payp.count
        let lengthBytes = withUnsafeBytes(of: UInt64(total).bigEndian, Array.init).drop { $0 == 0 }
        var out = Data([0x30])
        out.append(contentsOf: total < 0x80 ? [UInt8(total)] : [0x80 | UInt8(lengthBytes.count)] + lengthBytes)
        out.append(contentsOf: b[header...])
        out.append(payp)
        return out
    }

    func macOSVersion() throws -> String {
        let output = try run(command: "sw_vers -productVersion")
        return String(decoding: output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Links `staged` (a staged volume whose kernel is at `kernel`, relative to
    /// it) and returns kmutil's IMG4 kernelcache. kmutil's output goes to `log`.
    func link(staged: URL, kernel: String, identifiers: [String], pathLength: Int, work: URL, log: URL) throws -> Data {
        if let local {
            return try linkLocally(builder: local, staged: staged, kernel: kernel, identifiers: identifiers, pathLength: pathLength, work: work, log: log)
        }
        let directory = "/private/var/tmp/vphone-kc-\(UUID().uuidString.prefix(8).lowercased())"
        let nameLength = pathLength - directory.count - 1
        guard (1 ... 255).contains(nameLength) else {
            throw PatcherError.invalidFormat("a kernelcache volume path of \(pathLength) characters does not fit below \(directory)")
        }
        let name = String(repeating: "b", count: nameLength)
        let archive = work.appending(path: "volume.tar")
        try? FileManager.default.removeItem(at: archive)
        try KernelCacheMixer.run(
            "/usr/bin/tar",
            // GNU tar renames with --transform (BSD tar's -s is GNU's --same-order)
            ["-C", staged.deletingLastPathComponent().path, "-cf", archive.path, "--transform", "s,^\(staged.lastPathComponent),\(name),", staged.lastPathComponent],
            log: log,
        )
        defer { try? FileManager.default.removeItem(at: archive) }

        print("  [kc] uploading the volume to \(destination):\(directory)")
        try run(command: "mkdir -m 700 \(directory) && tar -C \(directory) -xf -", input: .file(archive))
        defer { _ = try? sudo("rm -rf \(directory)") }

        let volume = "\(directory)/\(name)"
        let kmutil = KernelCollectionBuilder.kmutilArguments(volume: volume, kernel: "\(volume)/\(kernel)", identifiers: identifiers)
            .map(Self.quote).joined(separator: " ")
        print("  [kc] linking with the kmutil of \(destination)")
        try sudo(
            "chown -R root:wheel \(volume) && chmod -R go-w \(volume) && /usr/bin/kmutil \(kmutil) && chown \"$SUDO_UID\" \(volume).kc",
            log: log,
        )
        let output = work.appending(path: "remote.kc")
        try run(command: "cat \(volume).kc", output: output)
        defer { try? FileManager.default.removeItem(at: output) }
        return try Data(contentsOf: output)
    }

    // MARK: - ssh

    enum Input {
        case none
        case file(URL)
        case data(Data)
    }

    /// Runs `command` as root on the remote Mac; with a password, sudo reads it
    /// from its standard input.
    @discardableResult
    func sudo(_ command: String, log: URL? = nil) throws -> Data {
        if let password {
            return try run(command: "sudo -S -p '' sh -c \(Self.quote(command))", input: .data(Data((password + "\n").utf8)), log: log)
        }
        return try run(command: "sudo -n sh -c \(Self.quote(command))", log: log)
    }

    /// Runs `command` on the remote Mac and returns its standard output, or
    /// writes it to `output`. With `log`, both streams go there instead.
    @discardableResult
    func run(command: String, input: Input = .none, output: URL? = nil, log: URL? = nil) throws -> Data {
        var options = ["-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30", "-o", "StrictHostKeyChecking=accept-new"]
        var environment = ProcessInfo.processInfo.environment
        var askpass: URL?
        if let password {
            let script = try Self.askpassScript()
            askpass = script
            environment["SSH_ASKPASS"] = script.appending(path: "askpass").path
            environment["SSH_ASKPASS_REQUIRE"] = "force"
            environment["VPHONE_KMUTIL_SSH_ASKPASS_SECRET"] = password
            options += ["-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "NumberOfPasswordPrompts=1"]
        } else {
            options += ["-o", "BatchMode=yes"]
        }
        defer { askpass.map { try? FileManager.default.removeItem(at: $0) } }

        var executable = "/usr/bin/ssh"
        var arguments = options + [destination, command]
        // Under sudo, connect as the invoking user, with their keys and known hosts.
        if geteuid() == 0, let user = environment["SUDO_USER"], !user.isEmpty, user != "root" {
            if let askpass, let uid = environment["SUDO_UID"].flatMap(UInt32.init) {
                _ = chown(askpass.path, uid, gid_t(0))
                _ = chown(askpass.appending(path: "askpass").path, uid, gid_t(0))
            }
            let kept = "SSH_ASKPASS,SSH_ASKPASS_REQUIRE,VPHONE_KMUTIL_SSH_ASKPASS_SECRET"
            arguments = ["-u", user, "-H", "--preserve-env=\(kept)", executable] + arguments
            executable = "/usr/bin/sudo"
        }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        process.environment = environment
        let (collected, errors) = try Self.capture(process, input: input, output: output, log: log)
        guard process.terminationStatus == 0 else {
            var detail = String(decoding: errors, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            if let log, let text = try? String(contentsOf: log, encoding: .utf8) {
                detail = text.split(separator: "\n", omittingEmptySubsequences: false).suffix(25).joined(separator: "\n")
            }
            throw PatcherError.invalidFormat("ssh \(destination) `\(command.prefix(80))` failed with exit code \(process.terminationStatus): \(detail)")
        }
        return collected
    }

    /// Keep stderr and stdin in private files. Reading two pipes sequentially
    /// can deadlock when ssh fills stderr before it closes stdout; feeding a
    /// large stdin before draining stdout has the same problem.
    static func capture(_ process: Process, input: Input = .none, output: URL? = nil, log: URL? = nil) throws -> (Data, Data) {
        let scratch = try privateDirectory()
        defer { try? FileManager.default.removeItem(at: scratch) }
        let stdout = Pipe()
        var handles: [FileHandle] = []
        defer { for handle in handles { try? handle.close() } }
        let errorFile = scratch.appending(path: "stderr")
        FileManager.default.createFile(atPath: errorFile.path, contents: nil)
        if let log {
            if !FileManager.default.fileExists(atPath: log.path) {
                FileManager.default.createFile(atPath: log.path, contents: nil)
            }
            let handle = try FileHandle(forWritingTo: log)
            try handle.seekToEnd()
            handles.append(handle)
            process.standardOutput = handle
            process.standardError = handle
        } else {
            let errors = try FileHandle(forWritingTo: errorFile)
            handles.append(errors)
            process.standardError = errors
            if let output {
                FileManager.default.createFile(atPath: output.path, contents: nil)
                let handle = try FileHandle(forWritingTo: output)
                handles.append(handle)
                process.standardOutput = handle
            } else {
                process.standardOutput = stdout
            }
        }
        switch input {
        case .none:
            process.standardInput = FileHandle.nullDevice
        case let .file(url):
            let handle = try FileHandle(forReadingFrom: url)
            handles.append(handle)
            process.standardInput = handle
        case let .data(data):
            let url = scratch.appending(path: "stdin")
            try data.write(to: url)
            let handle = try FileHandle(forReadingFrom: url)
            handles.append(handle)
            process.standardInput = handle
            // Keep the data available through the descriptor only.
            try FileManager.default.removeItem(at: url)
        }
        try process.run()
        let collected = output == nil && log == nil ? stdout.fileHandleForReading.readDataToEndOfFile() : Data()
        process.waitUntilExit()
        return (collected, log == nil ? try Data(contentsOf: errorFile) : Data())
    }

    private static func privateDirectory() throws -> URL {
        var template = Array("/var/tmp/vphone-ssh.XXXXXX".utf8CString)  // /private/var/tmp is macOS only
        let path = template.withUnsafeMutableBufferPointer { buffer in
            mkdtemp(buffer.baseAddress!).map { String(cString: $0) }
        }
        guard let path else {
            throw PatcherError.invalidFormat("could not create a private directory for ssh: \(String(cString: strerror(errno)))")
        }
        return URL(fileURLWithPath: path, isDirectory: true)
    }

    /// A private directory holding a script that prints the password from the
    /// environment, so the script and command arguments contain no password.
    static func askpassScript() throws -> URL {
        let directory = try privateDirectory()
        let script = directory.appending(path: "askpass")
        try Data("#!/bin/sh\nprintf '%s\\n' \"$VPHONE_KMUTIL_SSH_ASKPASS_SECRET\"\n".utf8).write(to: script)
        try FileManager.default.setAttributes([.posixPermissions: NSNumber(value: 0o700)], ofItemAtPath: script.path)
        return directory
    }

    static func quote(_ text: String) -> String {
        "'" + text.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }
}
