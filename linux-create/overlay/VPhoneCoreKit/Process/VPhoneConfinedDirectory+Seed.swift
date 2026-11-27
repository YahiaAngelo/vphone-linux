// vphone-windows overlay (new file, Windows only): reading the files of a
// remote folder from a seed folder that should hold the same bytes.
//
// `cfw install` copies the OS cryptex tree from its image (served on this
// host by apfs-sftp-server) into the guest, and minutes later mirrors the
// guest's dyld cache folder, gigabytes, back to the host. Over the guest's
// link that pull is the slow part, and the image holds the same bytes.
// `fetchRegularFiles` takes a file from the seed when the seed has a regular
// file of the same name and size and a sample of blocks reads the same on both
// sides: the first and the last block and `seedSampleInteriorBlocks` spread
// evenly between them, `seedSampleBlockSize` bytes each. Otherwise the file
// is read from the remote folder itself.
//
// The sample catches a seed that is another file, another version or a file
// changed since the copy at its start, end or sampled blocks; it cannot prove
// equality. A same-size file that differs only between the sampled blocks is
// taken from the seed. Callers offer a seed only for a tree they copied from
// it themselves.
#if os(Windows)
import Foundation

/// Where `VPhoneConfinedDirectory.seedDecision` says a file is read from.
public enum VPhoneSeedDecision {
    /// The seed's file, open, with the size of the remote one and the same
    /// bytes in every sampled block.
    case seed(VPhoneConfinedFile)
    /// The remote file itself, for this reason.
    case remote(String)
}

/// How `fetchRegularFiles` got its files. Seconds are summed over the lanes.
public struct VPhoneSeededFetchReport: Sendable {
    public struct Refusal: Sendable {
        public let name: String
        public let reason: String
    }

    public var seededFiles = 0
    public var seededBytes: UInt64 = 0
    public var seededSeconds = 0.0
    public var remoteFiles = 0
    public var remoteBytes: UInt64 = 0
    public var remoteSeconds = 0.0
    /// Remote bytes read for the samples, and the seconds the decisions took.
    public var sampledBytes: UInt64 = 0
    public var sampledSeconds = 0.0
    /// Files read remotely although a seed was given, in entry order.
    public var refused: [Refusal] = []

    public init() {}
}

extension VPhoneConfinedDirectory {
    public static let seedSampleBlockSize = 64 << 10
    public static let seedSampleInteriorBlocks = 6

    /// The sampled blocks of a file of `size` bytes, in file order: the
    /// first, the last and `seedSampleInteriorBlocks` spread evenly between,
    /// aligned to `seedSampleBlockSize` (the last one shorter when the file
    /// ends inside it). A small file has fewer distinct blocks; an empty one
    /// has none.
    public static func seedSampleSpans(size: UInt64) -> [(offset: UInt64, length: Int)] {
        guard size > 0 else { return [] }
        let block = UInt64(seedSampleBlockSize)
        let last = (size - 1) / block
        let interior = UInt64(seedSampleInteriorBlocks)
        var indices: Set<UInt64> = [0, last]
        for step in 1 ... interior {
            indices.insert(last * step / (interior + 1))
        }
        return indices.sorted().map { ($0 * block, Int(min(block, size - $0 * block))) }
    }

    /// Whether this folder's regular file `name`, listed as `status`, can be
    /// read from `seed` instead (see the notes at the top of this file), and
    /// how many of its bytes were read here to decide. A seed that cannot be
    /// read is a reason to read the file here; an error here is thrown.
    public func seedDecision(_ name: String, like status: VPhoneWindowsFileStatus, seed: VPhoneConfinedDirectory) throws
        -> (decision: VPhoneSeedDecision, sampled: UInt64)
    {
        let spans = Self.seedSampleSpans(size: status.size)
        let seedFile: VPhoneConfinedFile
        let seedSamples: [[UInt8]]
        do {
            guard let seedStatus = try seed.status(name), seedStatus.isRegularFile else {
                return (.remote("the seed has no regular file of that name"), 0)
            }
            guard seedStatus.size == status.size else {
                return (.remote("the seed's file has \(seedStatus.size) bytes, this one \(status.size)"), 0)
            }
            seedFile = try seed.openRegularFile(name)
            guard seedFile.status.size == status.size, let samples = try Self.sampleBytes(of: seedFile, spans) else {
                return (.remote("the seed's file changed while it was read"), 0)
            }
            seedSamples = samples
        } catch let error as VPhoneConfinedDirectoryError {
            return (.remote("the seed: \(error)"), 0)
        }
        let file = try openRegularFile(name)
        guard file.status.size == status.size, let samples = try Self.sampleBytes(of: file, spans) else {
            return (.remote("the file changed since it was listed"), 0)
        }
        let sampled = spans.reduce(UInt64(0)) { $0 + UInt64($1.length) }
        if let index = spans.indices.first(where: { samples[$0] != seedSamples[$0] }) {
            return (.remote("its block at offset \(spans[index].offset) differs from the seed's"), sampled)
        }
        return (.seed(seedFile), sampled)
    }

    /// Hand every entry (a regular file of this folder and its status, as the
    /// caller listed it) to `read`, open in `seed` when `seedDecision` allows
    /// and here otherwise. `read` returns the bytes it read; a seed file
    /// that does not give `status.size` bytes, or fails as a remote file does,
    /// is handed over again from here. Files are spread over `lanes` threads,
    /// each reaching this folder and the seed through its own session of
    /// their pools (`onPoolLane`). After a failure no new file is started; the
    /// error of the first entry that failed is thrown.
    public func fetchRegularFiles(
        _ entries: [(name: String, status: VPhoneWindowsFileStatus)],
        seed: VPhoneConfinedDirectory?,
        lanes: Int,
        read: @escaping @Sendable (_ name: String, _ status: VPhoneWindowsFileStatus, _ file: VPhoneConfinedFile) throws -> UInt64,
    ) throws -> VPhoneSeededFetchReport {
        try SeededFetch(directory: self, seed: seed, entries: entries, read: read)
            .run(lanes: max(1, min(lanes, entries.count)))
    }

    /// The bytes of `file` in each of `spans`, or nil when the file ends
    /// before one of them does. A remote file's requests are all sent before
    /// the first answer is awaited.
    static func sampleBytes(of file: VPhoneConfinedFile, _ spans: [(offset: UInt64, length: Int)]) throws -> [[UInt8]]? {
        var blocks = spans.map { [UInt8](repeating: 0, count: $0.length) }
        guard let remote = file.remoteFile else {
            for index in spans.indices {
                let filled = try blocks[index].withUnsafeMutableBytes { buffer in
                    var filled = 0
                    while filled < buffer.count {
                        let count = try file.read(into: UnsafeMutableRawBufferPointer(rebasing: buffer[filled...]),
                                                  at: Int64(spans[index].offset) + Int64(filled))
                        if count == 0 { break }
                        filled += count
                    }
                    return filled
                }
                if filled < spans[index].length { return nil }
            }
            return blocks
        }
        let session = remote.session
        var requests: [(block: Int, start: Int, length: Int, pending: VPhoneSFTPPending<[UInt8]?>)] = []
        var failure: Error?
        send: for (index, span) in spans.enumerated() {
            var start = 0
            while start < span.length {
                let length = min(session.readLength, span.length - start)
                do {
                    requests.append((index, start, length, try session.startRead(remote.handle, at: span.offset + UInt64(start), length: length)))
                } catch {
                    failure = error
                    break send
                }
                start += length
            }
        }
        var short = false
        // Every request sent is awaited, whatever happened before it.
        for request in requests {
            do {
                let bytes = try session.wait(request.pending) ?? []
                guard failure == nil, !short else { continue }
                guard bytes.count <= request.length else {
                    failure = VPhoneSFTPError.protocolViolation("a READ returned more than it asked for")
                    continue
                }
                let end = request.start + bytes.count
                blocks[request.block].replaceSubrange(request.start ..< end, with: bytes)
                if bytes.count < request.length {
                    // A short answer: the rest of the request, or the end.
                    let rest = try blocks[request.block].withUnsafeMutableBytes { buffer in
                        try session.read(remote.handle, at: spans[request.block].offset + UInt64(end),
                                         into: UnsafeMutableRawBufferPointer(rebasing: buffer[end ..< request.start + request.length]))
                    }
                    short = bytes.count + rest < request.length
                }
            } catch {
                failure = failure ?? error
            }
        }
        if let failure = failure as? VPhoneSFTPError {
            throw VPhoneRemoteDirectory.failure(failure, remote.path)
        }
        if let failure { throw failure }
        return short ? nil : blocks
    }
}

/// One `fetchRegularFiles`: lanes take entries in order until none are left
/// or one has failed.
private final class SeededFetch: @unchecked Sendable {
    private let directory: VPhoneConfinedDirectory
    private let seed: VPhoneConfinedDirectory?
    private let entries: [(name: String, status: VPhoneWindowsFileStatus)]
    private let read: @Sendable (String, VPhoneWindowsFileStatus, VPhoneConfinedFile) throws -> UInt64
    private let condition = NSCondition()
    private var next = 0
    private var serving = 0
    private var report = VPhoneSeededFetchReport()
    private var refusals: [(index: Int, refusal: VPhoneSeededFetchReport.Refusal)] = []
    private var failure: (index: Int, error: Error)?

    init(
        directory: VPhoneConfinedDirectory,
        seed: VPhoneConfinedDirectory?,
        entries: [(name: String, status: VPhoneWindowsFileStatus)],
        read: @escaping @Sendable (String, VPhoneWindowsFileStatus, VPhoneConfinedFile) throws -> UInt64,
    ) {
        self.directory = directory
        self.seed = seed
        self.entries = entries
        self.read = read
    }

    func run(lanes: Int) throws -> VPhoneSeededFetchReport {
        condition.lock()
        serving = lanes
        condition.unlock()
        for lane in 1 ..< max(lanes, 1) {
            let thread = Thread { [self] in serve(lane: lane) }
            thread.name = "SFTP seeded fetch"
            thread.start()
        }
        serve(lane: 0)
        condition.lock()
        while serving > 0 {
            condition.wait()
        }
        let failure = failure
        var report = report
        report.refused = refusals.sorted { $0.index < $1.index }.map(\.refusal)
        condition.unlock()
        if let failure { throw failure.error }
        return report
    }

    private func take() -> Int? {
        condition.lock()
        defer { condition.unlock() }
        guard failure == nil, next < entries.count else { return nil }
        next += 1
        return next - 1
    }

    private func serve(lane: Int) {
        let here = directory.onPoolLane(lane)
        let seedHere = seed?.onPoolLane(lane)
        while let index = take() {
            do {
                try fetch(index, here: here, seed: seedHere)
            } catch {
                condition.lock()
                if failure.map({ index < $0.index }) ?? true {
                    failure = (index, error)
                }
                condition.unlock()
            }
        }
        condition.lock()
        serving -= 1
        condition.broadcast()
        condition.unlock()
    }

    private func fetch(_ index: Int, here: VPhoneConfinedDirectory, seed: VPhoneConfinedDirectory?) throws {
        let (name, status) = entries[index]
        var reason: String?
        if let seed {
            let deciding = Date()
            let (decision, sampled) = try here.seedDecision(name, like: status, seed: seed)
            let decided = Date()
            record { $0.sampledBytes += sampled; $0.sampledSeconds += decided.timeIntervalSince(deciding) }
            switch decision {
            case let .seed(file):
                do {
                    let count = try read(name, status, file)
                    if count == status.size {
                        let seconds = Date().timeIntervalSince(decided)
                        record { $0.seededFiles += 1; $0.seededBytes += count; $0.seededSeconds += seconds }
                        return
                    }
                    reason = "the seed gave \(count) of its \(status.size) bytes"
                } catch let error as VPhoneConfinedDirectoryError {
                    reason = "reading the seed: \(error)"
                }
            case let .remote(why):
                reason = why
            }
        }
        let start = Date()
        let count = try read(name, status, here.openRegularFile(name))
        let seconds = Date().timeIntervalSince(start)
        condition.lock()
        report.remoteFiles += 1
        report.remoteBytes += count
        report.remoteSeconds += seconds
        if let reason {
            refusals.append((index, .init(name: name, reason: reason)))
        }
        condition.unlock()
    }

    private func record(_ change: (inout VPhoneSeededFetchReport) -> Void) {
        condition.lock()
        change(&report)
        condition.unlock()
    }
}
#endif
