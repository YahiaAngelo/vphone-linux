// Windows probe for VPhoneConfinedDirectory.remote(session:path:) through its
// public API, against MSYS2's OpenSSH sftp-server on a scratch folder.
//
// Usage: windows-sftp-probe <sftp-server.exe> <msys usr/bin> <scratch parent>
// A fresh folder is made under <scratch parent> and removed afterwards. The
// server runs with <msys usr/bin> first on PATH and MSYS=winsymlinks:sys, so
// its symlink(2) makes Cygwin symbolic links (no privilege needed) rather than
// MSYS2's default deep copies. Exits 0 when every check passes.
import Crypto
import Foundation
import VPhoneCoreKit

var failures = 0

func check(_ condition: @autoclosure () throws -> Bool, _ what: String, line: Int = #line) {
    do {
        if try condition() { return }
        print("FAIL line \(line): \(what)")
    } catch {
        print("FAIL line \(line): \(what): threw \(error)")
    }
    failures += 1
}

func refuses(_ what: String, line: Int = #line, _ body: () throws -> Void,
             where matches: (VPhoneConfinedDirectoryError) -> Bool) {
    do {
        try body()
        print("FAIL line \(line): \(what): did not throw")
    } catch let error as VPhoneConfinedDirectoryError where matches(error) {
        return
    } catch {
        print("FAIL line \(line): \(what): threw \(error)")
    }
    failures += 1
}

func isSymbolicLink(_ error: VPhoneConfinedDirectoryError) -> Bool {
    if case .symbolicLink = error { return true }
    return false
}

/// The server answered the request with a status (the request reached it).
func isServerStatus(_ error: VPhoneConfinedDirectoryError) -> Bool {
    if case let .remote(_, sftp) = error, sftp.statusCode != nil { return true }
    return false
}

func sha256(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

func sha256(fileAt url: URL) throws -> String {
    let handle = try FileHandle(forReadingFrom: url)
    defer { try? handle.close() }
    var hasher = SHA256()
    while let chunk = try handle.read(upToCount: 8 << 20), !chunk.isEmpty {
        hasher.update(data: chunk)
    }
    return hasher.finalize().map { String(format: "%02x", $0) }.joined()
}

/// Pseudo-random bytes (xorshift64*), fast enough for tens of MiB.
func noise(count: Int, seed: UInt64) -> Data {
    var data = Data(count: count)
    var state = seed
    data.withUnsafeMutableBytes { bytes in
        let words = bytes.bindMemory(to: UInt64.self)
        for index in words.indices {
            state ^= state >> 12
            state ^= state << 25
            state ^= state >> 27
            words[index] = state &* 0x2545_F491_4F6C_DD1D
        }
        for index in words.count * 8 ..< bytes.count {
            bytes[index] = UInt8(truncatingIfNeeded: index)
        }
    }
    return data
}

func megabytesPerSecond(_ bytes: Int, since start: Date) -> String {
    String(format: "%.1f MiB/s", Double(bytes) / 1_048_576 / max(Date().timeIntervalSince(start), 0.001))
}

let arguments = CommandLine.arguments
if arguments.count > 1, arguments[1] == "bench" {
    exit(runBench(Array(arguments.dropFirst(2))))
}
/// What a session pool reported.
final class PoolReports: @unchecked Sendable {
    private let lock = NSLock()
    private var lines: [String] = []

    var messages: [String] {
        lock.lock()
        defer { lock.unlock() }
        return lines
    }

    @Sendable func add(_ message: String) {
        lock.lock()
        lines.append(message)
        lock.unlock()
    }
}

guard arguments.count == 4 else {
    print("usage: windows-sftp-probe <sftp-server.exe> <msys usr/bin> <scratch parent>")
    exit(2)
}
let fileManager = FileManager.default
let scratch = URL(fileURLWithPath: arguments[3]).appendingPathComponent("sftp-probe-\(UUID().uuidString)")
let remoteFolder = scratch.appendingPathComponent("remote")
let outsideFolder = scratch.appendingPathComponent("outside")
let localFolder = scratch.appendingPathComponent("local")

do {
    for folder in [remoteFolder, outsideFolder, localFolder] {
        try fileManager.createDirectory(at: folder, withIntermediateDirectories: true)
    }
    try Data("sentinel".utf8).write(to: outsideFolder.appendingPathComponent("sentinel"))

    var environment = ProcessInfo.processInfo.environment
    let pathKey = environment.keys.first { $0.uppercased() == "PATH" } ?? "Path"
    environment[pathKey] = arguments[2] + ";" + (environment[pathKey] ?? "")
    environment["MSYS"] = "winsymlinks:sys"
    let session = try VPhoneSFTPSession(arguments: [arguments[1]], environment: environment)
    defer { session.shutdown() }
    print("server: SFTP v\(session.version), read \(session.readLength) / write \(session.writeLength) bytes per request")
    print("extensions: \(session.extensions.keys.sorted().joined(separator: ", "))")

    // MSYS2 spells drive D: as /d (cygdrive prefix "/"); realpath canonicalizes.
    func msysPath(_ url: URL) -> String {
        let path = url.path.replacingOccurrences(of: "\\", with: "/")
        let trimmed = path.hasPrefix("/") && path.dropFirst().dropFirst().first == ":" ? String(path.dropFirst()) : path
        guard let drive = trimmed.first, trimmed.dropFirst().first == ":" else { return trimmed }
        return "/" + drive.lowercased() + trimmed.dropFirst(2)
    }
    let remotePath = try session.realpath(msysPath(remoteFolder))
    let outsidePath = try session.realpath(msysPath(outsideFolder))
    print("remote root: \(remotePath)")
    let root = try VPhoneConfinedDirectory.remote(session: session, path: remotePath)
    check(try root.path == remotePath, "path is the remote path")
    check(try root.metadata().isDirectory, "metadata of the root is a folder")
    refuses("a relative remote path", { _ = try VPhoneConfinedDirectory.remote(session: session, path: "relative") }) {
        $0 == .invalidPath("relative")
    }

    // MARK: Create, write, replace, read.
    let nested = try root.directory("a/b", create: true, mode: 0o755)
    try root.writeFile("a/b/file.txt", contents: Data("one".utf8), mode: 0o644)
    check(try root.readData("a/b/file.txt") == Data("one".utf8), "readData after writeFile")
    try root.writeFile("a/b/file.txt", contents: Data("two".utf8), mode: 0o644)
    check(try nested.readData("file.txt") == Data("two".utf8), "writeFile replaces atomically")
    check(try nested.entries() == ["file.txt"], "no staging file left behind")
    try root.overwriteFile("a/b/file.txt", contents: Data("three".utf8))
    check(try root.readData("a/b/file.txt") == Data("three".utf8), "overwriteFile in place")
    check(try root.status("a/b/file.txt").map { $0.isRegularFile && $0.size == 5 } == true, "status of a regular file")
    check(try root.status("a/b/file.txt")?.posix?.permissions.map { $0 & 0o170000 == 0o100000 } == true,
          "status carries the POSIX mode")
    check(try root.status("a/b/missing") == nil, "status of a missing leaf is nil")
    check(try root.status("missing/leaf") == nil, "status below a missing folder is nil")
    check(try root.exists("a/b") && root.isDirectory("a/b") && !root.isRegularFile("a/b"), "folder predicates")
    refuses("readData of a missing file", { _ = try root.readData("a/none") }) { $0 == .missing("a/none") }
    refuses("overwriteFile never creates", { try root.overwriteFile("a/none", contents: Data()) }) { $0 == .missing("a/none") }

    // MARK: Folders and entries.
    _ = try root.directory("dirs/x", create: true)
    _ = try root.directory("dirs/y", create: true)
    check(try root.directory("dirs").entries() == ["x", "y"], "entries are the sorted names")
    refuses("a missing folder", { _ = try root.directory("dirs/z") }) { $0 == .missing("dirs/z") }
    refuses("a file is not a folder", { _ = try root.directory("a/b/file.txt") }) { $0 == .notDirectory("a/b/file.txt") }
    refuses("dot-dot is refused", { _ = try root.directory("a/../a") }) { $0 == .invalidPath("a/../a") }
    let (parent, leaf) = try root.parent(of: "deep/er/leaf", create: true)
    check(try leaf == "leaf" && parent.path == remotePath + "/deep/er", "parent(of:create:) creates the folders")

    // MARK: Rename.
    try root.rename("a/b/file.txt", to: "a/moved.txt")
    check(try !root.exists("a/b/file.txt") && root.isRegularFile("a/moved.txt"), "rename moves the entry")
    try root.writeFile("a/other.txt", contents: Data("other".utf8), mode: 0o644)
    try root.rename("a/moved.txt", to: "a/other.txt")
    check(try root.readData("a/other.txt") == Data("three".utf8), "rename replaces an existing file")
    try root.rename("a/other.txt", to: "moved-across.txt", in: try root.directory("dirs"))
    check(try root.readData("dirs/moved-across.txt") == Data("three".utf8), "rename into another directory")
    try root.rename("dirs/moved-across.txt", to: "a/other.txt")

    // MARK: Copies.
    try root.copyFile(from: "a/other.txt", to: "a/copy.txt")
    check(try root.readData("a/copy.txt") == Data("three".utf8), "copyFile copies contents")
    refuses("copyFile never replaces", { try root.copyFile(from: "a/other.txt", to: "a/copy.txt") }, where: isServerStatus)
    let opened = try root.openRegularFile("a/copy.txt")
    check(try root.clone(opened, to: "a/clone.txt") == false, "clone falls back to copy")
    try root.copy(opened, to: "a/streamed.txt", mode: 0o600)
    check(try root.readData("a/streamed.txt") == Data("three".utf8), "copy streams an open remote file")
    refuses("refersTo cannot compare remote identities", { _ = try root.refersTo("a/copy.txt", file: opened) }) {
        if case .unsupported = $0 { return true }
        return false
    }
    refuses("requireSingleLink cannot be checked", { _ = try root.openRegularFile("a/copy.txt", requireSingleLink: true) }) {
        if case .unsupported = $0 { return true }
        return false
    }

    // MARK: Symbolic links.
    try root.createSymlink(target: outsidePath, at: "escape")
    try root.createSymlink(target: "a/other.txt", at: "filelink")
    if try root.isRegularFile("filelink") || root.isDirectory("escape") {
        print("FAIL: the server made copies, not symbolic links (is MSYS=winsymlinks:sys honored?)")
        failures += 1
    }
    check(try root.isSymlink("escape") && root.isSymlink("filelink"), "createSymlink makes links")
    check(try root.readLink("escape") == outsidePath, "readLink returns the link text (OpenSSH argument order)")
    check(try root.readLink("a/other.txt") == nil, "readLink of a file is nil")
    refuses("no walk through a link", { _ = try root.directory("escape") }, where: isSymbolicLink)
    refuses("no read through a link", { _ = try root.readData("escape/sentinel") }, where: isSymbolicLink)
    refuses("no status through a link", { _ = try root.status("escape/sentinel") }, where: isSymbolicLink)
    refuses("no write through a link", { try root.writeFile("escape/new", contents: Data(), mode: 0o644) }, where: isSymbolicLink)
    refuses("no mkdir through a link", { _ = try root.directory("escape/made", create: true) }, where: isSymbolicLink)
    check(!fileManager.fileExists(atPath: outsideFolder.appendingPathComponent("new").path)
        && !fileManager.fileExists(atPath: outsideFolder.appendingPathComponent("made").path), "nothing written outside")
    refuses("a link leaf is not opened", { _ = try root.openRegularFile("filelink") }, where: isSymbolicLink)
    refuses("a link leaf is not read", { _ = try root.readData("filelink") }, where: isSymbolicLink)
    refuses("a link leaf is not overwritten", { try root.overwriteFile("filelink", contents: Data("x".utf8)) }, where: isSymbolicLink)
    check(try root.readData("a/other.txt") == Data("three".utf8), "the link target is untouched")
    try root.writeFile("filelink", contents: Data("replaced".utf8), mode: 0o644)
    check(try !root.isSymlink("filelink") && root.readData("filelink") == Data("replaced".utf8)
        && root.readData("a/other.txt") == Data("three".utf8), "writeFile replaces a link leaf, not its target")
    try root.createSymlink(target: "a", at: "filelink")
    check(try root.isSymlink("filelink"), "createSymlink replaces an existing file")
    check(try root.removeItem("escape") == 0 && !root.exists("escape"), "removeItem removes a link as itself")
    check(fileManager.fileExists(atPath: outsideFolder.appendingPathComponent("sentinel").path), "the link target survives")

    // MARK: Modes and owners.
    try root.setMode("a/other.txt", 0o444)
    check(try root.status("a/other.txt")?.posix?.permissions.map { $0 & 0o222 == 0 } == true, "setMode clears write bits")
    try root.setMode("a/other.txt", 0o644)
    check(try root.status("a/other.txt")?.posix?.permissions.map { $0 & 0o200 != 0 } == true, "setMode restores write bits")
    let fileStatus = try root.status("a/other.txt")?.posix
    if let uid = fileStatus?.uid, let gid = fileStatus?.gid {
        do {
            try root.setOwner("a/other.txt", uid: uid, gid: gid)
            print("setOwner to the current owner \(uid):\(gid): accepted")
        } catch let error as VPhoneConfinedDirectoryError where isServerStatus(error) {
            print("setOwner to the current owner: the server answered \(error)")
        }
        do {
            try root.setOwner("a/other.txt", uid: uid &+ 4242, gid: gid &+ 4242)
            print("setOwner to another owner: accepted")
        } catch let error as VPhoneConfinedDirectoryError where isServerStatus(error) {
            print("setOwner to another owner: the server answered \(error)")
        }
    } else {
        print("FAIL: lstat reported no owner")
        failures += 1
    }
    // Cygwin's noacl mounts keep a folder's mode at 0755 whatever chmod asks
    // for: the requests must succeed (the server answered OK), not change it.
    let modes = try root.directory("dirs/x")
    try modes.setPermissions(mode: 0o555, owner: fileStatus.flatMap { status in status.uid.flatMap { uid in status.gid.map { (uid, $0) } } })
    print("setPermissions(0555) on a folder: the server reports \(String(try root.status("dirs/x")?.posix?.permissions ?? 0, radix: 8))")
    try modes.setPermissions(mode: 0o755)
    refuses("setMode of a missing entry", { try root.setMode("a/none", 0o644) }) { $0 == .missing("a/none") }
    refuses("setMode below a missing folder", { try root.setMode("none/leaf", 0o644) }) { $0 == .missing("none/leaf") }

    // MARK: Tree copies.
    let localTree = localFolder.appendingPathComponent("tree")
    try fileManager.createDirectory(at: localTree.appendingPathComponent("sub/deeper"), withIntermediateDirectories: true)
    try Data("top".utf8).write(to: localTree.appendingPathComponent("top.txt"))
    try Data("deep".utf8).write(to: localTree.appendingPathComponent("sub/deeper/deep.txt"))
    let readOnly = localTree.appendingPathComponent("sub/readonly.txt")
    try Data("ro".utf8).write(to: readOnly)
    try fileManager.setAttributes([.posixPermissions: 0o444], ofItemAtPath: readOnly.path)
    let localDirectory = try VPhoneConfinedDirectory(root: localTree.path)
    try root.copyTree(from: localDirectory, to: "copied/tree")
    check(try root.readData("copied/tree/top.txt") == Data("top".utf8), "copyTree local -> remote copies files")
    check(try root.readData("copied/tree/sub/deeper/deep.txt") == Data("deep".utf8), "copyTree copies nested files")
    check(try root.directory("copied/tree").entries() == ["sub", "top.txt"], "copyTree copies exactly the entries")
    check(try root.status("copied/tree/sub/readonly.txt")?.posix?.permissions.map { $0 & 0o222 == 0 } == true,
          "a read-only local file arrives without write bits")
    check(try root.status("copied/tree")?.posix?.permissions.map { $0 & 0o700 == 0o700 } == true,
          "the copied root gets its mode")
    refuses("copyTree into an existing folder", { try root.copyTree(from: localDirectory, to: "copied/tree") }, where: isServerStatus)
    _ = try root.directory("linkdir", create: true)
    try root.writeFile("linkdir/target", contents: Data("t".utf8), mode: 0o640)
    try root.createSymlink(target: "target", at: "linkdir/link")
    try root.copyTree(from: try root.directory("linkdir"), to: "linkcopy")
    check(try root.readLink("linkcopy/link") == "target", "copyTree remote -> remote recreates links")
    check(try root.readData("linkcopy/target") == Data("t".utf8), "copyTree remote -> remote copies files")
    let back = try VPhoneConfinedDirectory(root: localFolder.path)
    try back.copyTree(from: try root.directory("copied/tree"), to: "back")
    check(try back.readData("back/sub/deeper/deep.txt") == Data("deep".utf8), "copyTree remote -> local")
    check(try back.status("back/sub/readonly.txt").map { $0.attributes & 0x1 != 0 } == true,
          "a file without write bits arrives read-only")
    refuses("a remote link cannot be copied to Windows", { try back.copyTree(from: try root.directory("linkdir"), to: "links") }) {
        if case .unsupported = $0 { return true }
        return false
    }
    try back.writeFile("local.txt", contents: Data("local".utf8), mode: 0o644)
    try back.copyFile(from: "local.txt", to: "a/from-local.txt", in: root)
    check(try root.readData("a/from-local.txt") == Data("local".utf8), "copyFile local -> remote")
    try root.copyFile(from: "a/other.txt", to: "from-remote.txt", in: back)
    check(try back.readData("from-remote.txt") == Data("three".utf8), "copyFile remote -> local")
    refuses("rename between a local and a remote folder", { try back.rename("local.txt", to: "x", in: root) }) {
        $0 == .crossesDevice("local.txt")
    }

    // MARK: Session pools.
    // A tree copy spreads its entries over the pool's sessions (separate
    // server processes on one file system) with the same result. The tree is
    // large enough for every lane to take work, so every session opens.
    let poolTree = localFolder.appendingPathComponent("pool-tree")
    for folder in 0 ..< 16 {
        let directory = poolTree.appendingPathComponent(String(format: "d%02d", folder))
        try fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        for file in 0 ..< 12 {
            let path = directory.appendingPathComponent(String(format: "f%02d", file))
            try Data("\(folder)/\(file)".utf8).write(to: path)
            if file == 5 {
                try fileManager.setAttributes([.posixPermissions: 0o444], ofItemAtPath: path.path)
            }
        }
    }
    let poolSource = try VPhoneConfinedDirectory(root: poolTree.path)
    func poolTreeArrived(_ relative: String) throws -> Bool {
        let copied = try root.directory(relative)
        guard try copied.entries() == (0 ..< 16).map({ String(format: "d%02d", $0) }) else { return false }
        for folder in 0 ..< 16 {
            let directory = try copied.directory(String(format: "d%02d", folder))
            guard try directory.entries() == (0 ..< 12).map({ String(format: "f%02d", $0) }) else { return false }
            for file in 0 ..< 12 {
                let name = String(format: "f%02d", file)
                guard try directory.readData(name) == Data("\(folder)/\(file)".utf8),
                      try directory.status(name)?.posix?.permissions.map({ ($0 & 0o222 == 0) == (file == 5) }) == true
                else { return false }
            }
        }
        return true
    }
    let serverArguments = [arguments[1]]
    let serverEnvironment = environment
    let pooled = try VPhoneSFTPSession(arguments: serverArguments, environment: serverEnvironment)
    let pooledReports = PoolReports()
    pooled.enablePool(size: 3, report: pooledReports.add) {
        try VPhoneSFTPSession(arguments: serverArguments, environment: serverEnvironment)
    }
    let pooledRoot = try VPhoneConfinedDirectory.remote(session: pooled, path: remotePath)
    check(pooled.poolSessionCount == 1, "a pool opens no session before work asks for one")
    try pooledRoot.copyTree(from: poolSource, to: "pooled/many")
    check(pooled.poolSessionCount == 3 && pooledReports.messages.count == 2, "a tree copy opens the pool's sessions")
    check(try poolTreeArrived("pooled/many"), "pooled copyTree local -> remote: every file, its contents and write bits")
    try pooledRoot.copyTree(from: try pooledRoot.directory("pooled/many"), to: "pooled/many-again")
    check(try poolTreeArrived("pooled/many-again"), "pooled copyTree remote -> remote")
    try pooledRoot.copyTree(from: localDirectory, to: "pooled/tree")
    check(try root.readData("pooled/tree/top.txt") == Data("top".utf8)
        && root.readData("pooled/tree/sub/deeper/deep.txt") == Data("deep".utf8), "pooled copyTree local -> remote")
    check(try root.directory("pooled/tree").entries() == ["sub", "top.txt"]
        && root.directory("pooled/tree/sub").entries() == ["deeper", "readonly.txt"], "pooled copyTree copies exactly the entries")
    check(try root.status("pooled/tree/sub/readonly.txt")?.posix?.permissions.map { $0 & 0o222 == 0 } == true,
          "pooled: a read-only local file arrives without write bits")
    try pooledRoot.copyTree(from: try pooledRoot.directory("linkdir"), to: "pooled/links")
    check(try root.readLink("pooled/links/link") == "target" && root.readData("pooled/links/target") == Data("t".utf8),
          "pooled copyTree remote -> remote recreates links and copies files")
    try back.copyTree(from: try pooledRoot.directory("pooled/tree"), to: "pooled-back")
    check(try back.readData("pooled-back/sub/deeper/deep.txt") == Data("deep".utf8), "pooled copyTree remote -> local")
    refuses("pooled copyTree below a link", { try pooledRoot.copyTree(from: localDirectory, to: "filelink/tree") }, where: isSymbolicLink)
    refuses("pooled copyTree into an existing folder", { try pooledRoot.copyTree(from: localDirectory, to: "pooled/tree") },
            where: isServerStatus)
    pooled.shutdown()
    check(pooled.poolSessionCount == 1, "the pool's sessions end with the session leading it")

    // A pool that cannot grow goes on with the sessions it has, and says so once.
    let lonely = try VPhoneSFTPSession(arguments: serverArguments, environment: serverEnvironment)
    let lonelyReports = PoolReports()
    lonely.enablePool(size: 4, report: lonelyReports.add) { throw VPhoneSFTPError.connection("refused by the probe") }
    try VPhoneConfinedDirectory.remote(session: lonely, path: remotePath).copyTree(from: poolSource, to: "pooled/lonely")
    check(lonely.poolSessionCount == 1 && lonelyReports.messages.count == 1
        && lonelyReports.messages[0].contains("refused by the probe"), "a refused pool session is reported once; one session remains")
    check(try poolTreeArrived("pooled/lonely"), "the copy completes on fewer sessions")
    lonely.shutdown()

    // A session whose server offers other extensions is not used.
    let picky = try VPhoneSFTPSession(arguments: serverArguments, environment: serverEnvironment)
    let pickyReports = PoolReports()
    picky.enablePool(size: 2, report: pickyReports.add) {
        try VPhoneSFTPSession(arguments: serverArguments, environment: serverEnvironment, ignoring: ["fsync@openssh.com"])
    }
    try VPhoneConfinedDirectory.remote(session: picky, path: remotePath).copyTree(from: poolSource, to: "pooled/picky")
    check(picky.poolSessionCount == 1 && pickyReports.messages.first?.contains("extensions") == true,
          "a pool session with other extensions is refused")
    picky.shutdown()

    // Without statvfs a directory's device is its session's identity: a
    // pool's sessions share it, or every folder would cross devices.
    let noStatvfs: Set<String> = ["statvfs@openssh.com", "fstatvfs@openssh.com"]
    let anonymous = try VPhoneSFTPSession(arguments: serverArguments, environment: serverEnvironment, ignoring: noStatvfs)
    anonymous.enablePool(size: 3) {
        try VPhoneSFTPSession(arguments: serverArguments, environment: serverEnvironment, ignoring: noStatvfs)
    }
    try VPhoneConfinedDirectory.remote(session: anonymous, path: remotePath).copyTree(from: poolSource, to: "pooled/anonymous")
    check(try anonymous.poolSessionCount == 3 && poolTreeArrived("pooled/anonymous"), "without statvfs a pooled copy keeps one device")
    anonymous.shutdown()

    // MARK: Large files.
    let size = (65 << 20) + 4097
    let big = noise(count: size, seed: 0x5EED)
    let bigHash = sha256(big)
    let bigURL = localFolder.appendingPathComponent("big.bin")
    try big.write(to: bigURL)
    _ = try root.directory("big", create: true)
    var start = Date()
    try root.replaceFile("big/from-file.bin", fromFileAt: bigURL, mode: 0o644)
    print("replaceFile \(size) bytes: \(megabytesPerSecond(size, since: start))")
    start = Date()
    let readBack = try root.readData("big/from-file.bin")
    print("readData \(size) bytes: \(megabytesPerSecond(size, since: start))")
    check(readBack.count == size && sha256(readBack) == bigHash, "large replaceFile/readData round trip (SHA-256)")
    check(try sha256(fileAt: remoteFolder.appendingPathComponent("big/from-file.bin")) == bigHash,
          "the server's copy on disk matches (SHA-256)")
    start = Date()
    try root.writeFile("big/from-data.bin", contents: big, mode: 0o600)
    print("writeFile \(size) bytes: \(megabytesPerSecond(size, since: start))")
    try root.copyFile(from: "big/from-data.bin", to: "big-back.bin", in: back)
    check(try sha256(fileAt: localFolder.appendingPathComponent("big-back.bin")) == bigHash,
          "large writeFile + copyFile remote -> local (SHA-256)")
    let bigFile = try root.openRegularFile("big/from-data.bin")
    check(bigFile.size == Int64(size), "openRegularFile reports the size")
    var slice = [UInt8](repeating: 0, count: 3 << 20)
    let offset = (40 << 20) + 123
    let count = try slice.withUnsafeMutableBytes { try bigFile.read(into: $0, at: Int64(offset)) }
    check(count == slice.count && Data(slice) == big[offset ..< offset + slice.count], "read(into:at:) at an offset")
    let tail = try slice.withUnsafeMutableBytes { try bigFile.read(into: $0, at: Int64(size - 10)) }
    check(tail == 10, "read(into:at:) stops at the end of the file")

    // MARK: Seeds (the dyld cache mirror's first pull; Seed.swift).
    try runSeedChecks(root: root, remotePath: remotePath, serverArguments: serverArguments, environment: serverEnvironment)

    // MARK: Hard links and volumes.
    try root.link("a/copy.txt", to: "a/hard.txt")
    check(try root.readData("a/hard.txt") == Data("three".utf8), "link makes a second name (hardlink@openssh.com)")
    refuses("link never replaces", { try root.link("a/copy.txt", to: "a/hard.txt") }, where: isServerStatus)
    refuses("link refuses a symbolic link", { try root.link("filelink", to: "a/hard2.txt") }, where: isSymbolicLink)
    refuses("a folder on the same volume is not a mounted volume", { _ = try root.mountedVolume("dirs") }) {
        $0 == .missing("a volume mounted on dirs")
    }
    refuses("mountedFrom has no SFTP answer", { _ = try root.mountedFrom() }) {
        if case .unsupported = $0 { return true }
        return false
    }

    // MARK: Removal.
    check(try root.removeItem("big") >= UInt64(2 * size), "removeItem counts the bytes removed")
    check(try !root.exists("big"), "removeItem removes a tree")
    check(try root.removeItem("nothing/here") == 0, "removing something absent is not an error")
    for name in try root.entries() {
        try root.removeItem(name)
    }
    check(try root.entries().isEmpty, "everything removed")

    // MARK: A server without OpenSSH's extensions (the draft-only paths).
    let draftSession = try VPhoneSFTPSession(
        arguments: [arguments[1]], environment: environment,
        ignoring: ["posix-rename@openssh.com", "lsetstat@openssh.com", "statvfs@openssh.com", "fstatvfs@openssh.com",
                   "hardlink@openssh.com", "fsync@openssh.com", "limits@openssh.com"],
    )
    check(draftSession.reversesSymlinkArguments && draftSession.writeLength == 32 << 10,
          "ignored extensions keep OpenSSH's symlink order and fall back to 32 KiB requests")
    let draft = try VPhoneConfinedDirectory.remote(session: draftSession, path: remotePath)
    check(draft.device == draftSession.identity, "without statvfs the device is the session identity")
    try draft.writeFile("one.txt", contents: Data("1".utf8), mode: 0o644)
    try draft.writeFile("one.txt", contents: Data("2".utf8), mode: 0o644)
    check(try draft.readData("one.txt") == Data("2".utf8), "writeFile replaces without posix-rename")
    try draft.writeFile("two.txt", contents: Data("3".utf8), mode: 0o644)
    try draft.rename("two.txt", to: "one.txt")
    check(try draft.readData("one.txt") == Data("3".utf8) && !draft.exists("two.txt"), "rename replaces without posix-rename")
    try draft.setMode("one.txt", 0o444)
    check(try draft.status("one.txt")?.posix?.permissions.map { $0 & 0o222 == 0 } == true, "setMode through SETSTAT")
    try draft.setMode("one.txt", 0o644)
    try draft.createSymlink(target: "one.txt", at: "link")
    check(try draft.readLink("link") == "one.txt", "symlink order without any advertised @openssh.com use")
    refuses("SETSTAT is refused on a link leaf", { try draft.setMode("link", 0o600) }, where: isSymbolicLink)
    refuses("mountedVolume needs statvfs", { _ = try draft.mountedVolume("sub") }) {
        if case .unsupported = $0 { return true }
        return false
    }
    refuses("link needs hardlink@openssh.com", { try draft.link("one.txt", to: "hard.txt") }) {
        if case .unsupported = $0 { return true }
        return false
    }
    // copyTree with an owner on a server without lsetstat@openssh.com: a
    // link the server made already has its user's owner, so nothing is
    // changed; a different owner is still refused.
    _ = try draft.directory("links", create: true)
    try draft.createSymlink(target: "b-file", at: "links/a-link")
    try draft.writeFile("links/b-file", contents: Data("b".utf8), mode: 0o644)
    if let made = try draft.status("links/a-link")?.posix, let uid = made.uid, let gid = made.gid {
        try draft.copyTree(from: try draft.directory("links"), to: "links-owned", owner: (uid, gid))
        check(try draft.readLink("links-owned/a-link") == "b-file"
            && draft.readData("links-owned/b-file") == Data("b".utf8), "copyTree with the link's own owner needs no lsetstat")
        refuses("copyTree to another link owner needs lsetstat", {
            try draft.copyTree(from: try draft.directory("links"), to: "links-other", owner: (uid &+ 4242, gid &+ 4242))
        }) {
            if case .unsupported = $0 { return true }
            return false
        }
    } else {
        print("FAIL: lstat of a link reported no owner")
        failures += 1
    }
    let medium = noise(count: (5 << 20) + 77, seed: 0xD12AF7)
    try draft.writeFile("medium.bin", contents: medium, mode: 0o644)
    check(try sha256(draft.readData("medium.bin")) == sha256(medium), "32 KiB requests round trip (SHA-256)")
    refuses("rename between two sessions", { try draft.rename("one.txt", to: "x", in: root) }) { $0 == .crossesDevice("one.txt") }
    check(try draft.removeItem("medium.bin") == UInt64(medium.count), "removeItem without statvfs")
    for name in try draft.entries() {
        try draft.removeItem(name)
    }
    check(try root.entries().isEmpty, "everything removed through the second session")
    var stopped = Date()
    draftSession.shutdown()
    print("shutdown took \(String(format: "%.2f", Date().timeIntervalSince(stopped))) s")
    stopped = Date()
    session.shutdown()
    print("shutdown took \(String(format: "%.2f", Date().timeIntervalSince(stopped))) s")
    refuses("a shut-down session refuses requests", { _ = try root.entries() }) {
        if case let .remote(_, sftp) = $0, case .connection = sftp { return true }
        return false
    }
} catch {
    print("FAIL: \(error)")
    failures += 1
}
// Read-only files must be writable again before Windows deletes them.
if let walk = fileManager.enumerator(atPath: scratch.path) {
    for case let name as String in walk {
        try? fileManager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: scratch.appendingPathComponent(name).path)
    }
}
try? fileManager.removeItem(at: scratch)
print(failures == 0 ? "windows-sftp-probe: all checks passed" : "windows-sftp-probe: \(failures) failure(s)")
exit(failures == 0 ? 0 : 1)
