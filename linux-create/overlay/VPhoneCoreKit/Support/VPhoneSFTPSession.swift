// vphone-windows overlay (new file, Windows only): an SFTP version 3 client
// (draft-ietf-secsh-filexfer-02, plus the OpenSSH extensions it advertises)
// spoken over a child process's standard input and output.
//
// On Linux the guest volumes of a booted SSH ramdisk are mounted with sshfs.
// Windows has no FUSE, so the same SFTP server (`/usr/libexec/sftp-server`,
// run as a command because the ramdisk's dropbear has no sftp subsystem) is
// driven directly: VPhoneConfinedDirectory.remote(session:path:) puts the
// confined-directory API on top of a session. The child is usually
//   ssh.exe -o ProxyCommand=<usbmux connector> root@<guest> /usr/libexec/sftp-server
// but any argument vector whose standard streams speak SFTP works (the
// Windows test runs MSYS2's sftp-server.exe directly).
//
// The session is safe to use from many threads at once, and that is how it is
// made fast over a slow link: every operation sends its request and waits for
// its own reply, so independent operations from different threads are in
// flight together. A dedicated thread reads every reply and hands it to its
// waiter, so neither pipe can fill and deadlock the two sides. Within one
// call, bulk reads, writes and batched lookups keep a bounded window of
// requests outstanding; `start…`/`wait` pipeline other requests the same way.
// One server process still handles one request at a time: a session can lead
// a pool of sessions to the same server (`enablePool`), which a remote tree
// copy spreads its entries over.
#if os(Windows)
import Foundation
import WinSDK

// MARK: - Values

/// SFTP v3 file attributes. A nil field was not reported (or is not to be
/// changed, in a setstat request).
public struct VPhoneSFTPAttributes: Sendable, Equatable {
    public struct Extended: Sendable, Equatable {
        public var type: String
        public var data: [UInt8]
    }

    public var size: UInt64?
    public var uid: UInt32?
    public var gid: UInt32?
    /// The full st_mode: file type bits and permission bits.
    public var permissions: UInt32?
    /// Seconds since 1970. SFTP v3 carries access and modification time as
    /// one field: a request sends them only when both are set.
    public var accessTime: UInt32?
    public var modificationTime: UInt32?
    public var extended: [Extended]

    public init(
        size: UInt64? = nil,
        uid: UInt32? = nil,
        gid: UInt32? = nil,
        permissions: UInt32? = nil,
        accessTime: UInt32? = nil,
        modificationTime: UInt32? = nil,
        extended: [Extended] = [],
    ) {
        self.size = size
        self.uid = uid
        self.gid = gid
        self.permissions = permissions
        self.accessTime = accessTime
        self.modificationTime = modificationTime
        self.extended = extended
    }

    public static let typeMask: UInt32 = 0o170000
    public static let directoryType: UInt32 = 0o040000
    public static let regularType: UInt32 = 0o100000
    public static let symbolicLinkType: UInt32 = 0o120000

    /// The S_IFMT bits, when permissions were reported.
    public var fileType: UInt32? { permissions.map { $0 & Self.typeMask } }
    public var isDirectory: Bool { fileType == Self.directoryType }
    public var isRegularFile: Bool { fileType == Self.regularType }
    public var isSymbolicLink: Bool { fileType == Self.symbolicLinkType }
}

/// An open file or directory on the server.
public struct VPhoneSFTPHandle: Sendable, Hashable {
    public let bytes: [UInt8]
}

/// One READDIR result.
public struct VPhoneSFTPEntry: Sendable, Equatable {
    public let name: String
    /// The server's `ls -l` style line.
    public let longName: String
    public let attributes: VPhoneSFTPAttributes
}

/// statvfs@openssh.com.
public struct VPhoneSFTPFileSystemStatus: Sendable, Equatable {
    public let blockSize: UInt64
    public let fragmentSize: UInt64
    public let blocks: UInt64
    public let freeBlocks: UInt64
    public let availableBlocks: UInt64
    public let files: UInt64
    public let freeFiles: UInt64
    public let availableFiles: UInt64
    public let fileSystemID: UInt64
    public let flags: UInt64
    public let maximumNameLength: UInt64
}

/// SSH_FXP_OPEN flags.
public struct VPhoneSFTPOpenFlags: OptionSet, Sendable {
    public let rawValue: UInt32
    public init(rawValue: UInt32) { self.rawValue = rawValue }
    public static let read = VPhoneSFTPOpenFlags(rawValue: 0x01)
    public static let write = VPhoneSFTPOpenFlags(rawValue: 0x02)
    public static let append = VPhoneSFTPOpenFlags(rawValue: 0x04)
    public static let create = VPhoneSFTPOpenFlags(rawValue: 0x08)
    public static let truncate = VPhoneSFTPOpenFlags(rawValue: 0x10)
    public static let exclusive = VPhoneSFTPOpenFlags(rawValue: 0x20)
}

// MARK: - Errors

public enum VPhoneSFTPError: Error, CustomStringConvertible, Equatable, Sendable {
    /// The server answered `operation` on `path` with a status other than OK.
    case status(operation: String, path: String, code: UInt32, message: String)
    /// The server sent something that is not SFTP v3 as this client speaks it.
    case protocolViolation(String)
    /// The server process could not be started, or its pipes failed or closed.
    case connection(String)
    /// The server did not advertise the extension an operation needs.
    case missingExtension(String)

    public static let ok: UInt32 = 0
    public static let endOfFile: UInt32 = 1
    public static let noSuchFile: UInt32 = 2
    public static let permissionDenied: UInt32 = 3
    public static let failure: UInt32 = 4
    public static let badMessage: UInt32 = 5
    public static let noConnection: UInt32 = 6
    public static let connectionLost: UInt32 = 7
    public static let operationUnsupported: UInt32 = 8

    /// The status code, for `.status`.
    public var statusCode: UInt32? {
        if case let .status(_, _, code, _) = self { return code }
        return nil
    }

    public var description: String {
        switch self {
        case let .status(operation, path, code, message):
            let name = switch code {
            case Self.endOfFile: "end of file"
            case Self.noSuchFile: "no such file"
            case Self.permissionDenied: "permission denied"
            case Self.failure: "failure"
            case Self.badMessage: "bad message"
            case Self.noConnection: "no connection"
            case Self.connectionLost: "connection lost"
            case Self.operationUnsupported: "operation unsupported"
            default: "status \(code)"
            }
            let detail = message.isEmpty || message.lowercased() == name ? "" : " (\(message))"
            return "SFTP \(operation) \(path): \(name)\(detail)"
        case let .protocolViolation(what):
            return "SFTP protocol error: \(what)"
        case let .connection(what):
            return "SFTP connection: \(what)"
        case let .missingExtension(name):
            return "the SFTP server does not offer \(name)"
        }
    }
}

// MARK: - Session

/// A request sent and not yet answered (see `VPhoneSFTPSession.wait`). Every
/// pending request must be waited for: its reply is kept until then.
struct VPhoneSFTPPending<Value> {
    fileprivate let id: UInt32
    fileprivate let decode: (SFTPReply) throws -> Value
}

/// An SFTP v3 session with a server on the standard streams of a child
/// process. Thread-safe; concurrent operations are pipelined.
public final class VPhoneSFTPSession: @unchecked Sendable {
    /// The protocol version the server answered with (3 or less).
    public let version: UInt32
    /// Extension name -> data, from the server's VERSION packet.
    public let extensions: [String: String]
    /// A random identity for this session: the device number of remote
    /// directories when the server cannot report a file system ID. The
    /// sessions of a pool (see `enablePool`) all have the first one's.
    public fileprivate(set) var identity: UInt64
    /// Bytes per READ and WRITE request.
    public let readLength: Int
    public let writeLength: Int
    /// Requests kept outstanding by one bulk transfer.
    public let window: Int
    /// OpenSSH's sftp-server takes SSH_FXP_SYMLINK's two paths in the
    /// opposite order to the draft (target first). Every server that
    /// advertises an @openssh.com extension (ignored or not) is OpenSSH's.
    public let reversesSymlinkArguments: Bool

    private let process: Process?
    private let pipes: [Pipe]
    private let toServer: HANDLE
    private let mailbox: SFTPMailbox
    /// Held while a packet is written: request IDs and packets stay whole.
    private let sendLock = NSLock()
    private var nextID: UInt32 = 1
    private var closed = false
    /// The pool this session leads (see `enablePool`), under `poolLock`.
    private var pool: SFTPSessionPool?
    private let poolLock = NSLock()
    /// The session whose pool this one belongs to.
    fileprivate weak var origin: VPhoneSFTPSession?

    /// Start `arguments[0]` with the rest as its arguments and speak SFTP
    /// over its standard input and output. `environment` nil inherits this
    /// process's; `standardError` nil inherits this process's too.
    /// Extensions named in `ignoring` are treated as not advertised: the
    /// draft-only paths (for a server whose extension misbehaves, or a test).
    public convenience init(
        arguments: [String],
        environment: [String: String]? = nil,
        standardError: FileHandle? = nil,
        window: Int = 32,
        ignoring ignoredExtensions: Set<String> = [],
    ) throws {
        guard let executable = arguments.first else {
            throw VPhoneSFTPError.connection("no SFTP server command")
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = Array(arguments.dropFirst())
        if let environment {
            process.environment = environment
        }
        let input = Pipe()
        let output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        if let standardError {
            process.standardError = standardError
        }
        do {
            try process.run()
        } catch {
            throw VPhoneSFTPError.connection("could not start \(executable): \(error)")
        }
        // Foundation closes the child's pipe ends in this process after
        // launching; only the server holds them, so its exit ends the stream.
        try self.init(
            process: process,
            pipes: [input, output],
            toServer: input.fileHandleForWriting._handle,
            fromServer: output.fileHandleForReading._handle,
            window: window,
            ignoring: ignoredExtensions,
        )
    }

    private init(
        process: Process?,
        pipes: [Pipe],
        toServer: HANDLE,
        fromServer: HANDLE,
        window: Int,
        ignoring ignoredExtensions: Set<String>,
    ) throws {
        self.process = process
        self.pipes = pipes
        self.toServer = toServer
        let reader = SFTPPipeReader(fromServer)
        mailbox = SFTPMailbox()
        self.window = max(1, min(window, 64))
        var random = SystemRandomNumberGenerator()
        identity = random.next()
        var read = 32 << 10
        var write = 32 << 10
        // The handshake is read here; the reader thread starts after it.
        do {
            var hello = SFTPEncoder(type: Message.initialize, id: nil)
            hello.u32(3)
            try Self.send(hello.finish(), to: toServer)
            var decoder = try SFTPDecoder(reader.packet())
            guard try decoder.u8() == Message.version else {
                throw VPhoneSFTPError.protocolViolation("the server did not answer INIT with VERSION")
            }
            let version = try decoder.u32()
            guard version >= 3 else {
                throw VPhoneSFTPError.protocolViolation("the server speaks SFTP version \(version), not 3")
            }
            var extensions: [String: String] = [:]
            while !decoder.isAtEnd {
                let name = try decoder.string()
                extensions[name] = try decoder.string()
            }
            reversesSymlinkArguments = extensions.keys.contains { $0.hasSuffix("@openssh.com") }
            extensions = extensions.filter { !ignoredExtensions.contains($0.key) }
            // limits@openssh.com reports the largest READ/WRITE payloads;
            // without it, 32 KiB is what every OpenSSH sftp-server accepts.
            if extensions["limits@openssh.com"] != nil {
                var request = SFTPEncoder(type: Message.extended, id: 0)
                request.string("limits@openssh.com")
                try Self.send(request.finish(), to: toServer)
                if case var .extendedReply(limits) = try Self.decodeReply(reader.packet()).1 {
                    _ = try limits.u64() // largest packet
                    let maximumRead = try limits.u64()
                    let maximumWrite = try limits.u64()
                    if maximumRead > 0 { read = Int(min(maximumRead, 256 << 10)) }
                    if maximumWrite > 0 { write = Int(min(maximumWrite, 256 << 10)) }
                }
            }
            self.version = version
            self.extensions = extensions
        } catch {
            Self.stop(process, pipes: pipes, mailbox: nil)
            throw error
        }
        readLength = read
        writeLength = write
        mailbox.start(reader)
    }

    deinit {
        shutdown()
    }

    /// True when the server advertised `name` (e.g. "posix-rename@openssh.com").
    public func supports(_ name: String) -> Bool {
        extensions[name] != nil
    }

    /// End the session: the server sees end of input and exits; it is
    /// terminated if it has not within five seconds. Operations still
    /// waiting fail.
    public func shutdown() {
        poolLock.lock()
        let members = pool?.close() ?? []
        poolLock.unlock()
        sendLock.lock()
        if !closed {
            closed = true
            mailbox.fail(.connection("the session was shut down"))
            Self.stop(process, pipes: pipes, mailbox: mailbox)
        }
        sendLock.unlock()
        for member in members {
            member.shutdown()
        }
    }

    private static func stop(_ process: Process?, pipes: [Pipe], mailbox: SFTPMailbox?) {
        try? pipes.first?.fileHandleForWriting.close()
        if let process {
            let deadline = Date().addingTimeInterval(5)
            while process.isRunning, Date() < deadline {
                Thread.sleep(forTimeInterval: 0.02)
            }
            if process.isRunning {
                process.terminate()
                process.waitUntilExit()
            }
        }
        // The reader sees the end of the stream once the server is gone (or
        // its blocking read is cancelled, should another process still hold
        // the pipe), and only then is its handle closed.
        mailbox?.join()
        try? pipes.last?.fileHandleForReading.close()
    }

    // MARK: Pool

    /// Let bulk work that can be spread (a remote tree copy) use up to `size`
    /// sessions with this session's server: this one and up to `size - 1`
    /// more, each started by `open` when work first asks for it, one at a
    /// time (a server limiting unauthenticated connections sees one new
    /// connection at once). Each is its own server process, which is what
    /// spreads the work when the server side (a guest's dropbear and
    /// sftp-server) is single-threaded. `open` must start the same server
    /// with the same view of the file system. A session `open` cannot start,
    /// or whose protocol version or extensions differ from this one's, is not
    /// used and no further one is tried: the work goes on with the sessions
    /// already open, and `report` says so. Pool sessions share this session's
    /// `identity` and end with it. Call once, before the work starts.
    public func enablePool(
        size: Int,
        report: @escaping @Sendable (String) -> Void = { _ in },
        open: @escaping @Sendable () throws -> VPhoneSFTPSession,
    ) {
        poolLock.lock()
        defer { poolLock.unlock() }
        guard pool == nil, size > 1 else { return }
        pool = SFTPSessionPool(size: min(size, 64), open: open, report: report)
    }

    /// Sessions in this session's pool open now, this one included (1
    /// without a pool).
    public var poolSessionCount: Int {
        if let origin { return origin.poolSessionCount }
        poolLock.lock()
        defer { poolLock.unlock() }
        return 1 + (pool?.openCount ?? 0)
    }

    /// The pool session for work lane `lane`: lanes take the pool's sessions
    /// in turn, opening one when its turn first comes; while it cannot be
    /// (another is being opened, or opening failed) the lane shares one
    /// already open. This session without a pool; a pool session answers for
    /// the session that leads its pool.
    func poolMember(_ lane: Int) -> VPhoneSFTPSession {
        if let origin { return origin.poolMember(lane) }
        poolLock.lock()
        let pool = pool
        poolLock.unlock()
        return pool?.member(lane, of: self) ?? self
    }

    /// The value of VPHONE_SFTP_SESSIONS (1 ... 16), or 4: how many sessions
    /// a pool for bulk work should have.
    public static var configuredPoolSize: Int {
        ProcessInfo.processInfo.environment["VPHONE_SFTP_SESSIONS"].flatMap { Int($0) }.map { max(1, min($0, 16)) } ?? 4
    }

    // MARK: Paths

    public func realpath(_ path: String) throws -> String {
        try wait(start(Message.realpath, name("realpath", path)) { $0.string(path) })
    }

    public func readlink(_ path: String) throws -> String {
        try wait(start(Message.readlink, name("readlink", path)) { $0.string(path) })
    }

    // MARK: Attributes

    public func lstat(_ path: String) throws -> VPhoneSFTPAttributes {
        try wait(startLstat(path))
    }

    public func stat(_ path: String) throws -> VPhoneSFTPAttributes {
        try wait(start(Message.stat, attributes("stat", path)) { $0.string(path) })
    }

    public func fstat(_ handle: VPhoneSFTPHandle) throws -> VPhoneSFTPAttributes {
        try wait(startFstat(handle))
    }

    /// SSH_FXP_SETSTAT: follows a symbolic link at `path`.
    public func setstat(_ path: String, _ attributes: VPhoneSFTPAttributes) throws {
        try wait(start(Message.setstat, ok("setstat", path)) { $0.string(path); $0.attributes(attributes) })
    }

    /// lsetstat@openssh.com: a symbolic link at `path` is changed itself.
    public func lsetstat(_ path: String, _ attributes: VPhoneSFTPAttributes) throws {
        try wait(startLsetstat(path, attributes))
    }

    public func fsetstat(_ handle: VPhoneSFTPHandle, _ attributes: VPhoneSFTPAttributes) throws {
        try wait(startFsetstat(handle, attributes))
    }

    /// statvfs@openssh.com.
    public func statvfs(_ path: String) throws -> VPhoneSFTPFileSystemStatus {
        try wait(startStatvfs(path))
    }

    // MARK: Files

    public func open(
        _ path: String,
        flags: VPhoneSFTPOpenFlags,
        attributes: VPhoneSFTPAttributes = VPhoneSFTPAttributes(),
    ) throws -> VPhoneSFTPHandle {
        try wait(startOpen(path, flags: flags, attributes: attributes))
    }

    public func close(_ handle: VPhoneSFTPHandle) throws {
        try wait(startClose(handle))
    }

    /// fsync@openssh.com.
    public func fsync(_ handle: VPhoneSFTPHandle) throws {
        try requireExtension("fsync@openssh.com")
        try wait(start(Message.extended, ok("fsync@openssh.com", "<handle>")) {
            $0.string("fsync@openssh.com"); $0.bytes(handle.bytes)
        })
    }

    /// One READ: up to `length` bytes at `offset`, nil at end of file. The
    /// server may return fewer bytes than asked for before the end.
    public func read(_ handle: VPhoneSFTPHandle, at offset: UInt64, length: Int) throws -> [UInt8]? {
        try wait(startRead(handle, at: offset, length: length))
    }

    /// Fill `buffer` from `offset` with pipelined READs, stopping at end of
    /// file. Returns the bytes read; fewer than `buffer.count` only at the end
    /// of the file. With `expectedSize` (what LSTAT reported), no request
    /// crosses that offset: when the buffer reaches past it, the request that
    /// starts there finds the end of the file in the same round trip.
    public func read(
        _ handle: VPhoneSFTPHandle,
        at offset: UInt64,
        into buffer: UnsafeMutableRawBufferPointer,
        expectedSize: UInt64? = nil,
    ) throws -> Int {
        guard buffer.count > 0, let base = buffer.baseAddress else { return 0 }
        let end = offset + UInt64(buffer.count)
        var queue: [(pending: VPhoneSFTPPending<[UInt8]?>, offset: UInt64, length: Int)] = []
        var next = offset
        var filled = 0
        var atEnd = false
        var failure: Error?
        func issue(_ start: UInt64, _ length: Int) throws -> (pending: VPhoneSFTPPending<[UInt8]?>, offset: UInt64, length: Int) {
            (try startRead(handle, at: start, length: length), start, length)
        }
        while true {
            while failure == nil, !atEnd, next < end, queue.count < window {
                var length = min(UInt64(readLength), end - next)
                if let expectedSize, next < expectedSize {
                    length = min(length, expectedSize - next)
                }
                queue.append(try issue(next, Int(length)))
                next += length
            }
            guard !queue.isEmpty else { break }
            let request = queue.removeFirst()
            let reply: [UInt8]?
            do {
                reply = try wait(request.pending)
            } catch let error as VPhoneSFTPError where error.statusCode != nil {
                if failure == nil, !atEnd { failure = error }
                continue
            }
            guard failure == nil, !atEnd else { continue }
            guard let bytes = reply, !bytes.isEmpty else {
                atEnd = true
                continue
            }
            guard bytes.count <= request.length else {
                let violation = VPhoneSFTPError.protocolViolation("a READ returned more than it asked for")
                mailbox.fail(violation)
                failure = violation
                continue
            }
            let position = Int(request.offset - offset)
            bytes.withUnsafeBytes { (base + position).copyMemory(from: $0.baseAddress!, byteCount: $0.count) }
            filled = position + bytes.count
            if bytes.count < request.length {
                // A short read before the end: ask for the rest next.
                queue.insert(try issue(request.offset + UInt64(bytes.count), request.length - bytes.count), at: 0)
            }
        }
        if let failure { throw failure }
        return filled
    }

    /// Read from `offset` to the end of the file.
    public func readToEnd(_ handle: VPhoneSFTPHandle, from offset: UInt64 = 0, sizeHint: UInt64 = 0) throws -> Data {
        var data = Data(count: Int(clamping: max(sizeHint + 1, 64 << 10)))
        var total = 0
        while true {
            let count = try data.withUnsafeMutableBytes {
                try read(handle, at: offset + UInt64(total), into: UnsafeMutableRawBufferPointer(rebasing: $0[total...]),
                         expectedSize: sizeHint > 0 ? offset + sizeHint : nil)
            }
            total += count
            guard total == data.count else { break }
            data.count += max(data.count, 1 << 20)
        }
        data.count = total
        return data
    }

    /// Write all of `bytes` at `offset` with pipelined WRITEs.
    public func write(_ handle: VPhoneSFTPHandle, at offset: UInt64, _ bytes: UnsafeRawBufferPointer) throws {
        guard bytes.count > 0, let base = bytes.baseAddress else { return }
        var queue: [VPhoneSFTPPending<Void>] = []
        var position = 0
        var failure: Error?
        func settle(_ pending: VPhoneSFTPPending<Void>) throws {
            do {
                try wait(pending)
            } catch let error as VPhoneSFTPError where error.statusCode != nil {
                failure = failure ?? error
            }
        }
        while failure == nil, position < bytes.count {
            if queue.count == window {
                try settle(queue.removeFirst())
                continue
            }
            let length = min(writeLength, bytes.count - position)
            queue.append(try startWrite(handle, at: offset + UInt64(position), UnsafeRawBufferPointer(start: base + position, count: length)))
            position += length
        }
        for pending in queue {
            try settle(pending)
        }
        if let failure { throw failure }
    }

    public func write(_ handle: VPhoneSFTPHandle, at offset: UInt64, _ data: Data) throws {
        try data.withUnsafeBytes { try write(handle, at: offset, $0) }
    }

    // MARK: Directories

    public func opendir(_ path: String) throws -> VPhoneSFTPHandle {
        try wait(start(Message.opendir, handle("opendir", path)) { $0.string(path) })
    }

    /// The next batch of entries, nil at the end.
    public func readdir(_ handle: VPhoneSFTPHandle) throws -> [VPhoneSFTPEntry]? {
        try wait(start(Message.readdir, { (reply: SFTPReply) throws -> [VPhoneSFTPEntry]? in
            switch reply {
            case let .name(entries): return entries
            case let .status(code, _) where code == VPhoneSFTPError.endOfFile: return nil
            case let reply: throw Self.unexpected(reply, "readdir", "<handle>")
            }
        }) { $0.bytes(handle.bytes) })
    }

    /// Every entry of the directory at `path`, "." and ".." included, in the
    /// server's order.
    public func listDirectory(_ path: String) throws -> [VPhoneSFTPEntry] {
        let handle = try opendir(path)
        var entries: [VPhoneSFTPEntry] = []
        do {
            while let batch = try readdir(handle) {
                entries += batch
            }
        } catch {
            try? close(handle)
            throw error
        }
        try close(handle)
        return entries
    }

    public func mkdir(_ path: String, attributes: VPhoneSFTPAttributes = VPhoneSFTPAttributes()) throws {
        try wait(startMkdir(path, attributes: attributes))
    }

    public func rmdir(_ path: String) throws {
        try wait(start(Message.rmdir, ok("rmdir", path)) { $0.string(path) })
    }

    // MARK: Names

    public func remove(_ path: String) throws {
        try wait(start(Message.remove, ok("remove", path)) { $0.string(path) })
    }

    /// SSH_FXP_RENAME. OpenSSH's server refuses to replace an existing
    /// destination; use `posixRename` for rename(2) semantics.
    public func rename(_ source: String, to destination: String) throws {
        try wait(start(Message.rename, ok("rename", source)) { $0.string(source); $0.string(destination) })
    }

    /// posix-rename@openssh.com: rename(2), replacing the destination.
    public func posixRename(_ source: String, to destination: String) throws {
        try requireExtension("posix-rename@openssh.com")
        try wait(start(Message.extended, ok("posix-rename@openssh.com", source)) {
            $0.string("posix-rename@openssh.com"); $0.string(source); $0.string(destination)
        })
    }

    /// hardlink@openssh.com: link(2).
    public func hardlink(_ source: String, to destination: String) throws {
        try requireExtension("hardlink@openssh.com")
        try wait(start(Message.extended, ok("hardlink@openssh.com", source)) {
            $0.string("hardlink@openssh.com"); $0.string(source); $0.string(destination)
        })
    }

    /// A symbolic link at `path` whose text is `target`. The arguments go in
    /// the order the server expects (see `reversesSymlinkArguments`).
    public func symlink(target: String, at path: String) throws {
        let reversed = reversesSymlinkArguments
        try wait(start(Message.symlink, ok("symlink", path)) {
            if reversed {
                $0.string(target); $0.string(path)
            } else {
                $0.string(path); $0.string(target)
            }
        })
    }

    // MARK: Batches

    /// LSTAT every path with the requests pipelined; each result is the
    /// attributes or the server's error.
    public func lstat(_ paths: [String]) throws -> [Result<VPhoneSFTPAttributes, VPhoneSFTPError>] {
        try describe(paths, fileSystems: false).map(\.attributes)
    }

    /// LSTAT, and with `fileSystems` statvfs@openssh.com (when offered),
    /// for every path, all pipelined.
    public func describe(_ paths: [String], fileSystems: Bool) throws
        -> [(attributes: Result<VPhoneSFTPAttributes, VPhoneSFTPError>, fileSystem: Result<VPhoneSFTPFileSystemStatus, VPhoneSFTPError>?)]
    {
        let withFileSystems = fileSystems && supports("statvfs@openssh.com")
        typealias Described = (
            attributes: VPhoneSFTPPending<VPhoneSFTPAttributes>,
            fileSystem: VPhoneSFTPPending<VPhoneSFTPFileSystemStatus>?
        )
        var results: [(attributes: Result<VPhoneSFTPAttributes, VPhoneSFTPError>,
                       fileSystem: Result<VPhoneSFTPFileSystemStatus, VPhoneSFTPError>?)] = []
        results.reserveCapacity(paths.count)
        var queue: [Described] = []
        var next = 0
        // Each path is one or two requests; keep about `window` outstanding.
        let perPath = withFileSystems ? 2 : 1
        while results.count < paths.count {
            while next < paths.count, queue.count * perPath < window {
                let path = paths[next]
                queue.append((try startLstat(path), withFileSystems ? try startStatvfs(path) : nil))
                next += 1
            }
            let described = queue.removeFirst()
            let attributes = Result { try self.wait(described.attributes) }
            let fileSystem = described.fileSystem.map { pending in Result { try self.wait(pending) } }
            results.append((try Self.serverResult(attributes), try fileSystem.map(Self.serverResult)))
        }
        return results
    }

    // MARK: Pipelined requests

    // Each `start…` sends one request and returns at once; `wait` returns its
    // answer (or throws the server's status). The server handles requests in
    // the order they were sent, so several can be outstanding on one handle.

    /// The answer to `pending`, waiting for it if it has not arrived.
    func wait<Value>(_ pending: VPhoneSFTPPending<Value>) throws -> Value {
        try pending.decode(mailbox.take(pending.id))
    }

    func startLstat(_ path: String) throws -> VPhoneSFTPPending<VPhoneSFTPAttributes> {
        try start(Message.lstat, attributes("lstat", path)) { $0.string(path) }
    }

    func startFstat(_ handle: VPhoneSFTPHandle) throws -> VPhoneSFTPPending<VPhoneSFTPAttributes> {
        try start(Message.fstat, attributes("fstat", "<handle>")) { $0.bytes(handle.bytes) }
    }

    func startStatvfs(_ path: String) throws -> VPhoneSFTPPending<VPhoneSFTPFileSystemStatus> {
        try requireExtension("statvfs@openssh.com")
        return try start(Message.extended, { (reply: SFTPReply) throws -> VPhoneSFTPFileSystemStatus in
            guard case var .extendedReply(decoder) = reply else {
                throw Self.unexpected(reply, "statvfs", path)
            }
            return try Self.fileSystemStatus(&decoder)
        }) { $0.string("statvfs@openssh.com"); $0.string(path) }
    }

    func startOpen(_ path: String, flags: VPhoneSFTPOpenFlags, attributes: VPhoneSFTPAttributes) throws
        -> VPhoneSFTPPending<VPhoneSFTPHandle>
    {
        try start(Message.open, handle("open", path)) { $0.string(path); $0.u32(flags.rawValue); $0.attributes(attributes) }
    }

    func startClose(_ handle: VPhoneSFTPHandle) throws -> VPhoneSFTPPending<Void> {
        try start(Message.close, ok("close", "<handle>")) { $0.bytes(handle.bytes) }
    }

    /// One READ: nil at the end of the file.
    func startRead(_ handle: VPhoneSFTPHandle, at offset: UInt64, length: Int) throws -> VPhoneSFTPPending<[UInt8]?> {
        try start(Message.read, { (reply: SFTPReply) throws -> [UInt8]? in
            switch reply {
            case let .data(bytes): return bytes
            case let .status(code, _) where code == VPhoneSFTPError.endOfFile: return nil
            case let reply: throw Self.unexpected(reply, "read", "<handle>")
            }
        }) { $0.bytes(handle.bytes); $0.u64(offset); $0.u32(UInt32(clamping: length)) }
    }

    /// One WRITE of all of `bytes` (at most `writeLength`); they are copied
    /// into the request before this returns.
    func startWrite(_ handle: VPhoneSFTPHandle, at offset: UInt64, _ bytes: UnsafeRawBufferPointer) throws -> VPhoneSFTPPending<Void> {
        try start(Message.write, ok("write", "<handle>")) { $0.bytes(handle.bytes); $0.u64(offset); $0.bytes(bytes) }
    }

    func startFsetstat(_ handle: VPhoneSFTPHandle, _ attributes: VPhoneSFTPAttributes) throws -> VPhoneSFTPPending<Void> {
        try start(Message.fsetstat, ok("fsetstat", "<handle>")) { $0.bytes(handle.bytes); $0.attributes(attributes) }
    }

    func startLsetstat(_ path: String, _ attributes: VPhoneSFTPAttributes) throws -> VPhoneSFTPPending<Void> {
        try requireExtension("lsetstat@openssh.com")
        return try start(Message.extended, ok("lsetstat", path)) {
            $0.string("lsetstat@openssh.com"); $0.string(path); $0.attributes(attributes)
        }
    }

    func startMkdir(_ path: String, attributes: VPhoneSFTPAttributes) throws -> VPhoneSFTPPending<Void> {
        try start(Message.mkdir, ok("mkdir", path)) { $0.string(path); $0.attributes(attributes) }
    }

    // MARK: - Internals

    private enum Message {
        static let initialize: UInt8 = 1
        static let version: UInt8 = 2
        static let open: UInt8 = 3
        static let close: UInt8 = 4
        static let read: UInt8 = 5
        static let write: UInt8 = 6
        static let lstat: UInt8 = 7
        static let fstat: UInt8 = 8
        static let setstat: UInt8 = 9
        static let fsetstat: UInt8 = 10
        static let opendir: UInt8 = 11
        static let readdir: UInt8 = 12
        static let remove: UInt8 = 13
        static let mkdir: UInt8 = 14
        static let rmdir: UInt8 = 15
        static let realpath: UInt8 = 16
        static let stat: UInt8 = 17
        static let rename: UInt8 = 18
        static let readlink: UInt8 = 19
        static let symlink: UInt8 = 20
        static let status: UInt8 = 101
        static let handle: UInt8 = 102
        static let data: UInt8 = 103
        static let name: UInt8 = 104
        static let attributes: UInt8 = 105
        static let extended: UInt8 = 200
        static let extendedReply: UInt8 = 201
    }

    private func requireExtension(_ name: String) throws {
        guard supports(name) else { throw VPhoneSFTPError.missingExtension(name) }
    }

    /// A batch member's result: the server's status as a failure; a broken
    /// session still throws.
    private static func serverResult<Value>(_ result: Result<Value, Error>) throws -> Result<Value, VPhoneSFTPError> {
        switch result {
        case let .success(value):
            return .success(value)
        case let .failure(error as VPhoneSFTPError) where error.statusCode != nil:
            return .failure(error)
        case let .failure(error):
            throw error
        }
    }

    // Reply shapes. Each throws the server's status, or a protocol error.

    private func ok(_ operation: String, _ path: String) -> (SFTPReply) throws -> Void {
        { reply in
            guard case let .status(code, _) = reply, code == VPhoneSFTPError.ok else {
                throw Self.unexpected(reply, operation, path)
            }
        }
    }

    private func handle(_ operation: String, _ path: String) -> (SFTPReply) throws -> VPhoneSFTPHandle {
        { reply in
            guard case let .handle(handle) = reply else { throw Self.unexpected(reply, operation, path) }
            return handle
        }
    }

    private func attributes(_ operation: String, _ path: String) -> (SFTPReply) throws -> VPhoneSFTPAttributes {
        { reply in
            guard case let .attributes(attributes) = reply else { throw Self.unexpected(reply, operation, path) }
            return attributes
        }
    }

    private func name(_ operation: String, _ path: String) -> (SFTPReply) throws -> String {
        { reply in
            guard case let .name(entries) = reply, let first = entries.first else { throw Self.unexpected(reply, operation, path) }
            return first.name
        }
    }

    private static func unexpected(_ reply: SFTPReply, _ operation: String, _ path: String) -> VPhoneSFTPError {
        if case let .status(code, message) = reply {
            return .status(operation: operation, path: path, code: code, message: message)
        }
        return .protocolViolation("unexpected reply to \(operation) \(path)")
    }

    private static func fileSystemStatus(_ decoder: inout SFTPDecoder) throws -> VPhoneSFTPFileSystemStatus {
        try VPhoneSFTPFileSystemStatus(
            blockSize: decoder.u64(), fragmentSize: decoder.u64(), blocks: decoder.u64(),
            freeBlocks: decoder.u64(), availableBlocks: decoder.u64(), files: decoder.u64(),
            freeFiles: decoder.u64(), availableFiles: decoder.u64(), fileSystemID: decoder.u64(),
            flags: decoder.u64(), maximumNameLength: decoder.u64(),
        )
    }

    // Transport.

    /// Send one request; its reply is decoded by `decode` in `wait`. A reply
    /// that is not of the expected shape is a protocol error and ends the
    /// session, as a failed write does.
    private func start<Value>(
        _ type: UInt8,
        _ decode: @escaping (SFTPReply) throws -> Value,
        _ fields: (inout SFTPEncoder) -> Void,
    ) throws -> VPhoneSFTPPending<Value> {
        sendLock.lock()
        defer { sendLock.unlock() }
        try mailbox.check()
        let id = nextID
        nextID &+= 1
        var encoder = SFTPEncoder(type: type, id: id)
        fields(&encoder)
        do {
            try Self.send(encoder.finish(), to: toServer)
        } catch let error as VPhoneSFTPError {
            mailbox.fail(error)
            throw error
        }
        let mailbox = mailbox
        return VPhoneSFTPPending(id: id) { reply in
            do {
                return try decode(reply)
            } catch let error as VPhoneSFTPError where error.statusCode == nil {
                mailbox.fail(error)
                throw error
            }
        }
    }

    private static func send(_ packet: [UInt8], to handle: HANDLE) throws {
        var offset = 0
        try packet.withUnsafeBytes { bytes in
            while offset < bytes.count {
                var written: DWORD = 0
                guard WriteFile(handle, bytes.baseAddress! + offset, DWORD(bytes.count - offset), &written, nil),
                      written > 0
                else {
                    throw VPhoneSFTPError.connection(
                        "writing to the server failed: \(VPhoneWindowsFiles.message(for: GetLastError()))",
                    )
                }
                offset += Int(written)
            }
        }
    }

    fileprivate static func decodeReply(_ packet: [UInt8]) throws -> (UInt32, SFTPReply) {
        var decoder = SFTPDecoder(packet)
        let type = try decoder.u8()
        let id = try decoder.u32()
        switch type {
        case Message.status:
            let code = try decoder.u32()
            // Version 3 servers may omit the message and language tag.
            let message = try decoder.isAtEnd ? "" : decoder.string()
            return (id, .status(code, message))
        case Message.handle:
            let handle = try decoder.bytes()
            return (id, .handle(VPhoneSFTPHandle(bytes: handle)))
        case Message.data:
            let data = try decoder.bytes()
            return (id, .data(data))
        case Message.name:
            let count = try decoder.u32()
            var entries: [VPhoneSFTPEntry] = []
            for _ in 0 ..< count {
                let name = try decoder.string()
                let longName = try decoder.string()
                let attributes = try decoder.attributes()
                entries.append(VPhoneSFTPEntry(name: name, longName: longName, attributes: attributes))
            }
            return (id, .name(entries))
        case Message.attributes:
            let attributes = try decoder.attributes()
            return (id, .attributes(attributes))
        case Message.extendedReply:
            return (id, .extendedReply(decoder))
        default:
            throw VPhoneSFTPError.protocolViolation("unknown reply type \(type)")
        }
    }
}

/// The sessions of a pool (see `VPhoneSFTPSession.enablePool`) other than
/// the one leading it, which is slot 0.
private final class SFTPSessionPool: @unchecked Sendable {
    private enum Slot {
        case untried
        case open(VPhoneSFTPSession)
        case unavailable
    }

    let size: Int
    private let open: @Sendable () throws -> VPhoneSFTPSession
    private let report: @Sendable (String) -> Void
    private let lock = NSLock()
    private var slots: [Slot]
    /// A session is being started (one at a time).
    private var opening = false
    private var closed = false

    init(size: Int, open: @escaping @Sendable () throws -> VPhoneSFTPSession, report: @escaping @Sendable (String) -> Void) {
        self.size = size
        self.open = open
        self.report = report
        slots = Array(repeating: .untried, count: size)
    }

    var openCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return openSessions.count
    }

    /// Under the lock.
    private var openSessions: [VPhoneSFTPSession] {
        slots.compactMap { slot in
            if case let .open(session) = slot { return session }
            return nil
        }
    }

    func member(_ lane: Int, of leader: VPhoneSFTPSession) -> VPhoneSFTPSession {
        let slot = lane % size
        guard slot != 0 else { return leader }
        lock.lock()
        if case let .open(session) = slots[slot] {
            lock.unlock()
            return session
        }
        guard case .untried = slots[slot], !opening, !closed else {
            defer { lock.unlock() }
            return shared(lane, leader)
        }
        opening = true
        lock.unlock()
        let started = Result { try open() }
        lock.lock()
        opening = false
        var member: VPhoneSFTPSession?
        var discarded: VPhoneSFTPSession?
        var problem: String?
        switch started {
        case let .success(session) where closed:
            discarded = session
        case let .success(session) where session.version != leader.version || session.extensions != leader.extensions:
            discarded = session
            problem = "its server does not offer the first session's protocol version and extensions"
        case let .success(session):
            session.identity = leader.identity
            session.origin = leader
            slots[slot] = .open(session)
            member = session
        case let .failure(error):
            problem = "\(error)"
        }
        if problem != nil {
            for index in slots.indices {
                if case .untried = slots[index] {
                    slots[index] = .unavailable
                }
            }
        }
        let result = member ?? shared(lane, leader)
        let count = 1 + openSessions.count
        lock.unlock()
        discarded?.shutdown()
        if let problem {
            report("[!] SFTP session \(slot + 1) of \(size) could not be opened (\(problem)); continuing with \(count)")
        } else if member != nil {
            report("[*] SFTP session \(slot + 1) of \(size) open")
        }
        return result
    }

    /// Under the lock: one of the sessions open, by lane.
    private func shared(_ lane: Int, _ leader: VPhoneSFTPSession) -> VPhoneSFTPSession {
        let sessions = openSessions
        let index = lane % (sessions.count + 1)
        return index == 0 ? leader : sessions[index - 1]
    }

    /// No more sessions: the open ones, for the leader to end.
    func close() -> [VPhoneSFTPSession] {
        lock.lock()
        defer { lock.unlock() }
        closed = true
        let sessions = openSessions
        slots = Array(repeating: .unavailable, count: size)
        return sessions
    }
}

/// A decoded reply.
fileprivate enum SFTPReply {
    case status(UInt32, String)
    case handle(VPhoneSFTPHandle)
    case data([UInt8])
    case name([VPhoneSFTPEntry])
    case attributes(VPhoneSFTPAttributes)
    case extendedReply(SFTPDecoder)
}

/// Replies by request ID, filled by the reader thread. Once the session is
/// broken (the stream position is lost, or it was shut down), replies that
/// arrived are still handed out and every other wait fails.
private final class SFTPMailbox: @unchecked Sendable {
    private let condition = NSCondition()
    private var replies: [UInt32: SFTPReply] = [:]
    private var broken: VPhoneSFTPError?
    private var running = false
    /// The reader thread, for CancelSynchronousIo.
    private var thread: HANDLE?

    func start(_ reader: SFTPPipeReader) {
        condition.lock()
        running = true
        condition.unlock()
        let thread = Thread { [self] in
            var handle: HANDLE?
            DuplicateHandle(GetCurrentProcess(), GetCurrentThread(), GetCurrentProcess(), &handle, 0, false, DWORD(DUPLICATE_SAME_ACCESS))
            condition.lock()
            self.thread = handle
            condition.unlock()
            run(reader)
        }
        thread.name = "SFTP replies"
        thread.start()
    }

    private func run(_ reader: SFTPPipeReader) {
        var failure: VPhoneSFTPError
        do {
            while true {
                let (id, reply) = try VPhoneSFTPSession.decodeReply(reader.packet())
                condition.lock()
                replies[id] = reply
                condition.broadcast()
                condition.unlock()
            }
        } catch let error as VPhoneSFTPError {
            failure = error
        } catch {
            failure = .protocolViolation("\(error)")
        }
        condition.lock()
        broken = broken ?? failure
        running = false
        if let thread {
            CloseHandle(thread)
            self.thread = nil
        }
        condition.broadcast()
        condition.unlock()
    }

    /// Throw when the session is broken.
    func check() throws {
        condition.lock()
        defer { condition.unlock() }
        if let broken { throw broken }
    }

    func fail(_ error: VPhoneSFTPError) {
        condition.lock()
        broken = broken ?? error
        condition.broadcast()
        condition.unlock()
    }

    func take(_ id: UInt32) throws -> SFTPReply {
        condition.lock()
        defer { condition.unlock() }
        while true {
            if let reply = replies.removeValue(forKey: id) {
                return reply
            }
            if let broken { throw broken }
            condition.wait()
        }
    }

    /// Wait for the reader thread to end, cancelling its blocking read if
    /// the stream does not end by itself within two seconds.
    func join() {
        let deadline = Date().addingTimeInterval(2)
        condition.lock()
        defer { condition.unlock() }
        while running {
            if Date() >= deadline, let thread {
                CancelSynchronousIo(thread)
            }
            _ = condition.wait(until: Date().addingTimeInterval(0.05))
        }
    }
}

/// Packets from the server's standard output, through one reused buffer.
private final class SFTPPipeReader {
    /// The largest packet accepted (OpenSSH's own limit is 256 KiB; READDIR
    /// replies stay far below this).
    private static let maximumPacket = 4 << 20
    private let handle: HANDLE
    private var buffer = [UInt8](repeating: 0, count: 1 << 20)
    private var start = 0
    private var end = 0

    init(_ handle: HANDLE) {
        self.handle = handle
    }

    /// One packet's payload (type byte onward).
    func packet() throws -> [UInt8] {
        try fill(4)
        let length = buffer[start ..< start + 4].reduce(0) { $0 << 8 | Int($1) }
        guard length >= 1, length <= Self.maximumPacket else {
            throw VPhoneSFTPError.protocolViolation("packet length \(length)")
        }
        try fill(4 + length)
        defer { start += 4 + length }
        return Array(buffer[start + 4 ..< start + 4 + length])
    }

    private func fill(_ needed: Int) throws {
        while end - start < needed {
            if start > 0 {
                buffer.withUnsafeMutableBytes { $0.baseAddress!.copyMemory(from: $0.baseAddress! + start, byteCount: end - start) }
                end -= start
                start = 0
            }
            if buffer.count < needed {
                buffer += [UInt8](repeating: 0, count: needed - buffer.count)
            }
            var count: DWORD = 0
            let room = buffer.count - end
            let succeeded = buffer.withUnsafeMutableBytes {
                ReadFile(handle, $0.baseAddress! + end, DWORD(room), &count, nil)
            }
            guard succeeded else {
                let code = GetLastError()
                throw VPhoneSFTPError.connection(code == DWORD(ERROR_BROKEN_PIPE)
                    ? "the server closed the connection"
                    : "reading from the server failed: \(VPhoneWindowsFiles.message(for: code))")
            }
            guard count > 0 else {
                throw VPhoneSFTPError.connection("the server closed the connection")
            }
            end += Int(count)
        }
    }
}

// MARK: - Wire format

private struct SFTPEncoder {
    private var buffer: [UInt8]

    init(type: UInt8, id: UInt32?) {
        buffer = [0, 0, 0, 0, type]
        if let id { u32(id) }
    }

    mutating func u8(_ value: UInt8) { buffer.append(value) }

    mutating func u32(_ value: UInt32) {
        buffer.append(contentsOf: [UInt8(value >> 24), UInt8(value >> 16 & 0xff), UInt8(value >> 8 & 0xff), UInt8(value & 0xff)])
    }

    mutating func u64(_ value: UInt64) {
        u32(UInt32(value >> 32))
        u32(UInt32(value & 0xffff_ffff))
    }

    mutating func string(_ value: String) { bytes(Array(value.utf8)) }

    mutating func bytes(_ value: [UInt8]) {
        u32(UInt32(value.count))
        buffer.append(contentsOf: value)
    }

    mutating func bytes(_ value: UnsafeRawBufferPointer) {
        buffer.reserveCapacity(buffer.count + 4 + value.count)
        u32(UInt32(value.count))
        buffer.append(contentsOf: value)
    }

    mutating func attributes(_ value: VPhoneSFTPAttributes) {
        let times = value.accessTime != nil && value.modificationTime != nil
        var flags: UInt32 = 0
        if value.size != nil { flags |= 0x1 }
        if value.uid != nil, value.gid != nil { flags |= 0x2 }
        if value.permissions != nil { flags |= 0x4 }
        if times { flags |= 0x8 }
        if !value.extended.isEmpty { flags |= 0x8000_0000 }
        u32(flags)
        if let size = value.size { u64(size) }
        if let uid = value.uid, let gid = value.gid { u32(uid); u32(gid) }
        if let permissions = value.permissions { u32(permissions) }
        if times, let access = value.accessTime, let modification = value.modificationTime { u32(access); u32(modification) }
        if !value.extended.isEmpty {
            u32(UInt32(value.extended.count))
            for item in value.extended {
                string(item.type)
                bytes(item.data)
            }
        }
    }

    mutating func finish() -> [UInt8] {
        let length = UInt32(buffer.count - 4)
        buffer[0] = UInt8(length >> 24)
        buffer[1] = UInt8(length >> 16 & 0xff)
        buffer[2] = UInt8(length >> 8 & 0xff)
        buffer[3] = UInt8(length & 0xff)
        return buffer
    }
}

private struct SFTPDecoder {
    private let buffer: ArraySlice<UInt8>
    private var position: Int

    init(_ packet: [UInt8]) {
        buffer = packet[...]
        position = buffer.startIndex
    }

    var isAtEnd: Bool { position >= buffer.endIndex }

    private mutating func take(_ count: Int) throws -> ArraySlice<UInt8> {
        guard count >= 0, buffer.endIndex - position >= count else {
            throw VPhoneSFTPError.protocolViolation("truncated packet")
        }
        defer { position += count }
        return buffer[position ..< position + count]
    }

    mutating func u8() throws -> UInt8 { try take(1).first! }

    mutating func u32() throws -> UInt32 { try take(4).reduce(0) { $0 << 8 | UInt32($1) } }

    mutating func u64() throws -> UInt64 { try take(8).reduce(0) { $0 << 8 | UInt64($1) } }

    mutating func bytes() throws -> [UInt8] { try Array(take(Int(u32()))) }

    mutating func string() throws -> String { try String(decoding: bytes(), as: UTF8.self) }

    mutating func attributes() throws -> VPhoneSFTPAttributes {
        let flags = try u32()
        var value = VPhoneSFTPAttributes()
        if flags & 0x1 != 0 { value.size = try u64() }
        if flags & 0x2 != 0 { value.uid = try u32(); value.gid = try u32() }
        if flags & 0x4 != 0 { value.permissions = try u32() }
        if flags & 0x8 != 0 { value.accessTime = try u32(); value.modificationTime = try u32() }
        if flags & 0x8000_0000 != 0 {
            let count = try u32()
            for _ in 0 ..< count {
                let type = try string()
                let data = try bytes()
                value.extended.append(.init(type: type, data: data))
            }
        }
        return value
    }
}
#endif
