// windows-sftp-probe bench: remote copyTree throughput over a slow link.
//
// Usage: windows-sftp-probe bench <sftp-server.exe> <msys usr/bin> <scratch parent> <python.exe>
//          <latency relay .py> <delay ms> <apfs-sftp-server.exe> <clang64 bin> <apfs image> <apfs folder> <output folder>
//
// The destination is MSYS2's sftp-server behind tests/windows-sftp-latency-relay.py,
// which holds every byte for <delay ms> in each direction (a slow guest
// link). Two trees are copied into it with copyTree and an explicit owner (as
// the installer's root server does for every entry): <apfs folder> of
// <apfs image> served by apfs-sftp-server (remote -> remote, no delay on
// that side), and a generated local tree of 3,000 small files and two large
// ones (local -> remote). Each copy is timed, then verified:
// - contents, types and link texts against the source, read back without delay;
// - the owner and mode every entry ends with, replayed from the relay's log
//   of SETSTAT/FSETSTAT/lsetstat/MKDIR/OPEN requests (a chown clears set-ID
//   bits, as on the guest), against the source's mode and the given owner.
// <output folder>/<tree>.state lists the resulting state, for comparing two builds.
// After the apfs copy, the copied folder's top-level files are fetched back as
// the installer's dyld cache mirror first pulls them (fetchRegularFiles): all
// over the slow link, then seeded from the image with sampled blocks read
// over the slow link; both are timed and checked against the source.
// VPHONE_SFTP_BENCH_IGNORE lists (comma-separated) destination extensions to
// treat as absent, e.g. lsetstat@openssh.com, which the ramdisk's server lacks.
// VPHONE_SFTP_TREE_COPIES sets copyTree's concurrency (see the remote backend).
// VPHONE_SFTP_SESSIONS sets the destination's session pool (default 4): each
// pool session is one more relay and sftp-server, with its own request log;
// the logs are replayed merged by the time each request reached its relay.
// VPHONE_SFTP_BENCH_RELAY adds (space-separated) relay options, e.g.
// "--busy-ms 2 --rate-mib 4" to make each relay a server that handles one
// request at a time, as the guest's dropbear and sftp-server do.
import Crypto
import Foundation
import VPhoneCoreKit

private struct BenchEntry: Equatable {
    var kind: String
    var mode: UInt32?
    var size: UInt64
    var digest: String
    var link: String
    /// "uid:gid" as LSTAT reports it.
    var owner = ""
}

private func benchKind(_ status: VPhoneWindowsFileStatus) -> String {
    switch status.kind {
    case .directory: "dir"
    case .regular: "file"
    case .reparsePoint: "link"
    case .special: "special"
    }
}

/// Every entry below `directory`, by path relative to it ("" is the root).
private func benchManifest(_ directory: VPhoneConfinedDirectory) throws -> [String: BenchEntry] {
    var result: [String: BenchEntry] = [:]
    let root = try directory.metadata()
    result[""] = BenchEntry(kind: "dir", mode: root.posix?.permissions, size: 0, digest: "", link: "")
    func walk(_ directory: VPhoneConfinedDirectory, _ prefix: String) throws {
        for name in try directory.entries() {
            let path = prefix.isEmpty ? name : "\(prefix)/\(name)"
            guard let status = try directory.status(name) else { throw VPhoneConfinedDirectoryError.missing(path) }
            var entry = BenchEntry(kind: benchKind(status), mode: status.posix?.permissions, size: 0, digest: "", link: "")
            if let posix = status.posix, let uid = posix.uid, let gid = posix.gid {
                entry.owner = "\(uid):\(gid)"
            }
            switch status.kind {
            case .directory:
                try walk(try directory.directory(name), path)
            case .regular:
                let data = try directory.readData(name)
                entry.size = UInt64(data.count)
                entry.digest = sha256(data)
                if status.posix == nil {
                    entry.mode = status.attributes & 0x1 != 0 ? 0o100444 : 0o100644
                }
            case .reparsePoint:
                entry.link = try directory.readLink(name) ?? "?"
            case .special:
                break
            }
            result[path] = entry
        }
    }
    try walk(directory, "")
    return result
}

/// The request logs of the destination's relays: requests-1.log, -2, ...
private final class BenchLogs: @unchecked Sendable {
    private let folder: URL
    private let lock = NSLock()
    private var count = 0

    init(_ folder: URL) {
        self.folder = folder
    }

    func next() -> URL {
        lock.lock()
        defer { lock.unlock() }
        count += 1
        return folder.appendingPathComponent("requests-\(count).log")
    }

    /// Those that exist (a relay that failed to start may not have made one).
    var all: [URL] {
        lock.lock()
        defer { lock.unlock() }
        return (1 ... max(count, 1)).map { folder.appendingPathComponent("requests-\($0).log") }
            .filter { FileManager.default.fileExists(atPath: $0.path) }
    }
}

/// The owner and permission bits each path under `root` ends with, from the
/// relays' request logs, merged by the time each request was logged.
private func benchReplay(logs: [URL], root: String) throws -> [String: (uid: UInt32?, gid: UInt32?, mode: UInt32?)] {
    var state: [String: (uid: UInt32?, gid: UInt32?, mode: UInt32?)] = [:]
    var lines: [(at: UInt64, fields: [String])] = []
    for log in logs {
        for line in try String(contentsOf: log, encoding: .utf8).split(separator: "\n") {
            var fields = line.split(separator: "\t", omittingEmptySubsequences: false).map(String.init)
            guard let stamp = fields.last, stamp.hasPrefix("at="), let at = UInt64(stamp.dropFirst(3)) else {
                throw VPhoneConfinedDirectoryError.missing("a time in the relay log line \(line)")
            }
            fields.removeLast()
            lines.append((at, fields))
        }
    }
    // Stable: one relay's lines keep their order.
    let ordered = lines.enumerated().sorted { ($0.element.at, $0.offset) < ($1.element.at, $1.offset) }.map(\.element.fields)
    for fields in ordered {
        guard fields.count >= 2, fields[1] == root || fields[1].hasPrefix(root + "/") else { continue }
        let path = fields[1] == root ? "" : String(fields[1].dropFirst(root.count + 1))
        var current = state[path] ?? (nil, nil, nil)
        var values: [String: UInt32] = [:]
        for field in fields.dropFirst(2) {
            let parts = field.split(separator: "=", maxSplits: 1).map(String.init)
            guard parts.count == 2 else { continue }
            if parts[1].hasPrefix("0o") {
                values[parts[0]] = UInt32(parts[1].dropFirst(2), radix: 8)
            } else {
                values[parts[0]] = UInt32(parts[1])
            }
        }
        switch fields[0] {
        case "create", "mkdir", "symlink":
            current = (nil, nil, values["perm"].map { $0 & 0o7777 })
        case "fsetstat", "setstat", "lsetstat":
            // OpenSSH's sftp-server applies the mode before the owner, and a
            // chown clears set-ID bits.
            if let perm = values["perm"] { current.mode = perm & 0o7777 }
            if let uid = values["uid"], let gid = values["gid"] {
                current.uid = uid
                current.gid = gid
                current.mode = current.mode.map { $0 & ~0o6000 }
            }
        default:
            continue
        }
        state[path] = current
    }
    return state
}

/// Fetch the regular files of `guest` (behind the relay) back twice, all from
/// `guest` and then seeded from `seed`, and check each against `expected`.
/// Returns the problems found.
private func benchMirror(guest: VPhoneConfinedDirectory, seed: VPhoneConfinedDirectory, expected: [String: BenchEntry]) throws -> Int {
    var entries: [(name: String, status: VPhoneWindowsFileStatus)] = []
    for name in try guest.entries() {
        if let status = try guest.status(name), status.isRegularFile {
            entries.append((name, status))
        }
    }
    let bytes = entries.reduce(UInt64(0)) { $0 + $1.status.size }
    var problems = 0
    for (label, source) in [("all from the guest", nil), ("seeded", seed)] as [(String, VPhoneConfinedDirectory?)] {
        let fetched = SeedFetched()
        let start = Date()
        let report = try guest.fetchRegularFiles(entries, seed: source, lanes: VPhoneSFTPSession.configuredPoolSize) { name, _, file in
            let data = try seedReadAll(file)
            _ = fetched.record(name, data)
            return UInt64(data.count)
        }
        let seconds = Date().timeIntervalSince(start)
        print(String(format: "mirror %@: %d files, %.1f MiB in %.2f s; ", label, entries.count, Double(bytes) / 1_048_576, seconds)
            + "\(report.seededFiles) seeded (\(report.seededBytes >> 10) KiB), \(report.remoteFiles) from the guest "
            + "(\(report.remoteBytes >> 10) KiB), \(report.sampledBytes >> 10) KiB sampled on the guest, \(report.refused.count) refused")
        for (name, data) in fetched.all where expected[name]?.digest != sha256(data) {
            print("FAIL mirror \(label): \(name) does not match the source")
            problems += 1
        }
        if fetched.all.count != entries.count || source != nil && report.seededFiles != entries.count {
            print("FAIL mirror \(label): \(fetched.all.count) of \(entries.count) files, \(report.seededFiles) seeded")
            problems += 1
        }
    }
    return problems
}

private func benchMSYSPath(_ url: URL) -> String {
    let path = url.path.replacingOccurrences(of: "\\", with: "/")
    let trimmed = path.hasPrefix("/") && path.dropFirst().dropFirst().first == ":" ? String(path.dropFirst()) : path
    guard let drive = trimmed.first, trimmed.dropFirst().first == ":" else { return trimmed }
    return "/" + drive.lowercased() + trimmed.dropFirst(2)
}

/// 100 folders of 30 small files (every seventh read-only), an empty folder
/// and two large files: the same bytes on every run.
private func benchLocalTree(at url: URL) throws {
    let fileManager = FileManager.default
    if fileManager.fileExists(atPath: url.appendingPathComponent(".complete").path) { return }
    try? fileManager.removeItem(at: url)
    var seed: UInt64 = 0x9E37_79B9_7F4A_7C15
    for folder in 0 ..< 100 {
        let directory = url.appendingPathComponent(String(format: "d%03d", folder))
        try fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        for file in 0 ..< 30 {
            seed = seed &* 6_364_136_223_846_793_005 &+ 1_442_695_040_888_963_407
            let size = Int(seed >> 51) // 0 ..< 8 KiB
            let path = directory.appendingPathComponent(String(format: "f%03d.bin", file))
            try noise(count: size, seed: seed | 1).write(to: path)
            if file % 7 == 3 {
                try fileManager.setAttributes([.posixPermissions: 0o444], ofItemAtPath: path.path)
            }
        }
    }
    try fileManager.createDirectory(at: url.appendingPathComponent("empty"), withIntermediateDirectories: true)
    try fileManager.createDirectory(at: url.appendingPathComponent("large"), withIntermediateDirectories: true)
    try noise(count: (40 << 20) + 17, seed: 0x1A26E).write(to: url.appendingPathComponent("large/one.bin"))
    try noise(count: (24 << 20) + 4095, seed: 0x2B37F).write(to: url.appendingPathComponent("large/two.bin"))
    try Data().write(to: url.appendingPathComponent(".complete"))
}

func runBench(_ options: [String]) -> Int32 {
    guard options.count == 11, let delay = Double(options[5]) else {
        print("""
            usage: windows-sftp-probe bench <sftp-server.exe> <msys usr/bin> <scratch parent> <python.exe> \
            <latency relay .py> <delay ms> <apfs-sftp-server.exe> <clang64 bin> <apfs image> <apfs folder> <output folder>
            """)
        return 2
    }
    let (server, msysBin, scratchParent, python, relay) = (options[0], options[1], options[2], options[3], options[4])
    let (apfsServer, clang64, image, apfsFolder) = (options[6], options[7], options[8], options[9])
    let output = URL(fileURLWithPath: options[10])
    let fileManager = FileManager.default
    let scratch = URL(fileURLWithPath: scratchParent).appendingPathComponent("sftp-bench-\(UUID().uuidString)")
    let destination = scratch.appendingPathComponent("destination")
    let localTree = URL(fileURLWithPath: scratchParent).appendingPathComponent("sftp-bench-local-tree")
    var problems = 0
    do {
        try fileManager.createDirectory(at: destination, withIntermediateDirectories: true)
        try fileManager.createDirectory(at: output, withIntermediateDirectories: true)
        try benchLocalTree(at: localTree)

        var environment = ProcessInfo.processInfo.environment
        let pathKey = environment.keys.first { $0.uppercased() == "PATH" } ?? "Path"
        let basePath = environment[pathKey] ?? ""
        environment[pathKey] = msysBin + ";" + basePath
        environment["MSYS"] = "winsymlinks:sys"
        // Earlier runs' logs would be replayed too.
        for old in (try? fileManager.contentsOfDirectory(atPath: output.path)) ?? []
            where old.hasPrefix("requests") && old.hasSuffix(".log")
        {
            try fileManager.removeItem(at: output.appendingPathComponent(old))
        }
        let ignored = Set((ProcessInfo.processInfo.environment["VPHONE_SFTP_BENCH_IGNORE"] ?? "")
            .split(separator: ",").map(String.init))
        let relayOptions = (ProcessInfo.processInfo.environment["VPHONE_SFTP_BENCH_RELAY"] ?? "")
            .split(separator: " ").map(String.init)
        let relayEnvironment = environment
        let logs = BenchLogs(output)
        @Sendable func relayed() throws -> VPhoneSFTPSession {
            try VPhoneSFTPSession(
                arguments: [python, "-B", relay, "--delay-ms", options[5]] + relayOptions
                    + ["--log", logs.next().path, "--", server],
                environment: relayEnvironment,
                ignoring: ignored,
            )
        }
        let slow = try relayed()
        defer { slow.shutdown() }
        let poolSize = VPhoneSFTPSession.configuredPoolSize
        slow.enablePool(size: poolSize, report: { print($0) }, open: relayed)
        let direct = try VPhoneSFTPSession(arguments: [server], environment: environment)
        defer { direct.shutdown() }
        var apfsEnvironment = ProcessInfo.processInfo.environment
        apfsEnvironment[pathKey] = clang64 + ";" + basePath
        let apfs = try VPhoneSFTPSession(arguments: [apfsServer, "--", image], environment: apfsEnvironment)
        defer { apfs.shutdown() }

        let destinationPath = try slow.realpath(benchMSYSPath(destination))
        let target = try VPhoneConfinedDirectory.remote(session: slow, path: destinationPath)
        let rootStatus = try target.metadata().posix
        guard let uid = rootStatus?.uid, let gid = rootStatus?.gid else {
            print("FAIL: the destination reports no owner")
            return 1
        }
        print("destination: \(destinationPath) behind \(delay) ms each way\(relayOptions.isEmpty ? "" : " " + relayOptions.joined(separator: " ")), "
            + "pool of \(poolSize), \(ProcessInfo.processInfo.environment["VPHONE_SFTP_TREE_COPIES"] ?? "32") copies; owner \(uid):\(gid)")

        let sources: [(name: String, directory: VPhoneConfinedDirectory)] = [
            ("apfs", try VPhoneConfinedDirectory.remote(session: apfs, path: apfsFolder)),
            ("local", try VPhoneConfinedDirectory(root: localTree.path)),
        ]
        for (name, source) in sources {
            let expected = try benchManifest(source)
            let counts = Dictionary(grouping: expected.values, by: \.kind).mapValues(\.count)
            let bytes = expected.values.reduce(UInt64(0)) { $0 + $1.size }
            let start = Date()
            try target.copyTree(from: source, to: name, owner: (uid, gid), clearSetID: false)
            let seconds = Date().timeIntervalSince(start)
            print(String(format: "%@: %d files, %d folders, %d links, %.1f MiB: copyTree %.2f s (%.1f entries/s, %.2f MiB/s)",
                         name, counts["file"] ?? 0, counts["dir"] ?? 0, counts["link"] ?? 0,
                         Double(bytes) / 1_048_576, seconds, Double(expected.count) / seconds,
                         Double(bytes) / 1_048_576 / seconds))
            let perSession = try logs.all.map { try String(contentsOf: $0, encoding: .utf8).split(separator: "\n").count }
            print("  \(slow.poolSessionCount) session(s); changes logged per session so far: \(perSession)")

            let copied = try benchManifest(VPhoneConfinedDirectory.remote(session: direct, path: destinationPath + "/" + name))
            let replayed = try benchReplay(logs: logs.all, root: destinationPath + "/" + name)
            var lines: [String] = []
            for path in Set(expected.keys).union(copied.keys).sorted() {
                guard let want = expected[path], let have = copied[path] else {
                    print("FAIL \(name)/\(path): \(expected[path] == nil ? "extra" : "missing") in the copy")
                    problems += 1
                    continue
                }
                if want.kind != have.kind || want.size != have.size || want.digest != have.digest || want.link != have.link {
                    print("FAIL \(name)/\(path): \(have) is not \(want)")
                    problems += 1
                }
                let set = replayed[path]
                let wantMode: UInt32? = want.kind == "link" ? nil : (want.mode ?? 0o40755) & 0o7777
                // Without lsetstat a link keeps the owner it was made with,
                // which the copy checked: it must be the owner asked for.
                let keptOwner = want.kind == "link" && ignored.contains("lsetstat@openssh.com")
                    && set?.uid == nil && have.owner == "\(uid):\(gid)"
                if set?.mode != wantMode || !keptOwner && (set?.uid != uid || set?.gid != gid) {
                    print("FAIL \(name)/\(path): ends with \(String(describing: set)); want mode \(wantMode.map { String($0, radix: 8) } ?? "-") owner \(uid):\(gid)")
                    problems += 1
                }
                lines.append("\(path)\t\(have.kind)\t\(set?.mode.map { String($0, radix: 8) } ?? "-")\t\(set?.uid ?? 0):\(set?.gid ?? 0)\t\(have.size)\t\(have.digest)\t\(have.link)")
            }
            try (lines.joined(separator: "\n") + "\n").write(to: output.appendingPathComponent("\(name).state"), atomically: true, encoding: .utf8)
            if name == "apfs" {
                problems += try benchMirror(guest: target.directory(name), seed: source, expected: expected)
            }
        }
    } catch {
        print("FAIL: \(error)")
        problems += 1
    }
    if let walk = fileManager.enumerator(atPath: scratch.path) {
        for case let name as String in walk {
            try? fileManager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: scratch.appendingPathComponent(name).path)
        }
    }
    try? fileManager.removeItem(at: scratch)
    print(problems == 0 ? "windows-sftp-probe bench: verified" : "windows-sftp-probe bench: \(problems) problem(s)")
    return problems == 0 ? 0 : 1
}
