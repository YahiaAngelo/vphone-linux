// windows-sftp-probe: VPhoneConfinedDirectory.seedDecision and
// fetchRegularFiles (VPhoneConfinedDirectory+Seed.swift), the first pull of
// the installer's dyld cache mirror.
//
// A "guest" folder and a "seed" folder, the seed reached through a second
// server process as the installer reaches the cryptex image, hold files that
// are the same, differ in size, differ in a sampled block, differ only in a
// block between the samples (taken from the seed: the accepted limitation of
// sampling), or are missing or not regular files in the seed.
import Foundation
import VPhoneCoreKit

/// What a fetch's `read` was handed, by name, from several lanes.
final class SeedFetched: @unchecked Sendable {
    private let lock = NSLock()
    private var contents: [String: Data] = [:]
    private var calls: [String: Int] = [:]

    var all: [String: Data] {
        lock.lock()
        defer { lock.unlock() }
        return contents
    }

    func callCount(_ name: String) -> Int {
        lock.lock()
        defer { lock.unlock() }
        return calls[name] ?? 0
    }

    /// The call number of this one for `name`, from 1.
    func record(_ name: String, _ data: Data) -> Int {
        lock.lock()
        defer { lock.unlock() }
        contents[name] = data
        calls[name, default: 0] += 1
        return calls[name]!
    }
}

/// The whole of an open file, read in 8 MiB steps as the mirror reads.
func seedReadAll(_ file: VPhoneConfinedFile) throws -> Data {
    var data = Data()
    var buffer = [UInt8](repeating: 0, count: 8 << 20)
    while true {
        let count = try buffer.withUnsafeMutableBytes { try file.read(into: $0, at: Int64(data.count)) }
        if count == 0 { return data }
        data.append(contentsOf: buffer[0 ..< count])
    }
}

func runSeedChecks(root: VPhoneConfinedDirectory, remotePath: String, serverArguments: [String], environment: [String: String]) throws {
    let block = VPhoneConfinedDirectory.seedSampleBlockSize
    let size = 40 * block + 123
    let spans = VPhoneConfinedDirectory.seedSampleSpans(size: UInt64(size))
    let sampled = Set(spans.map { Int($0.offset) / block })
    check(spans.count == 2 + VPhoneConfinedDirectory.seedSampleInteriorBlocks && sampled.contains(0) && sampled.contains(40)
        && spans.last?.length == 123, "the samples are the first, the last and the interior blocks")
    check(VPhoneConfinedDirectory.seedSampleSpans(size: 0).isEmpty
        && VPhoneConfinedDirectory.seedSampleSpans(size: 100).map(\.length) == [100], "an empty file has no samples, a small one one")
    guard let interior = sampled.sorted().dropFirst().first, let hidden = (1 ..< 40).first(where: { !sampled.contains($0) }) else {
        print("FAIL: no interior or unsampled block")
        failures += 1
        return
    }

    let base = noise(count: size, seed: 0x5EED_CAFE)
    func changed(_ data: Data, at offset: Int) -> Data {
        var copy = data
        copy[offset] ^= 0xFF
        return copy
    }
    // name: (guest, seed or nil)
    let cases: [(String, Data, Data?)] = [
        ("same.bin", base, base),
        ("tiny.bin", Data("tiny".utf8), Data("tiny".utf8)),
        ("empty.bin", Data(), Data()),
        ("resized.bin", base, base + Data([0])),
        ("spot.bin", base, changed(base, at: interior * block + 7)),
        ("tail.bin", base, changed(base, at: size - 1)),
        ("hidden.bin", base, changed(base, at: hidden * block + 11)),
        ("missing.bin", base, nil),
        ("linked.bin", base, nil),
    ]
    _ = try root.directory("mirror/guest", create: true)
    _ = try root.directory("mirror/seed", create: true)
    for (name, guest, seed) in cases {
        try root.writeFile("mirror/guest/\(name)", contents: guest, mode: 0o644)
        if let seed {
            try root.writeFile("mirror/seed/\(name)", contents: seed, mode: 0o644)
        }
    }
    try root.createSymlink(target: "same.bin", at: "mirror/seed/linked.bin")

    let guestSession = try VPhoneSFTPSession(arguments: serverArguments, environment: environment)
    defer { guestSession.shutdown() }
    let reports = PoolReports()
    guestSession.enablePool(size: 3, report: reports.add) {
        try VPhoneSFTPSession(arguments: serverArguments, environment: environment)
    }
    let seedSession = try VPhoneSFTPSession(arguments: serverArguments, environment: environment)
    defer { seedSession.shutdown() }
    let guest = try VPhoneConfinedDirectory.remote(session: guestSession, path: remotePath + "/mirror/guest")
    let seed = try VPhoneConfinedDirectory.remote(session: seedSession, path: remotePath + "/mirror/seed")

    func decision(_ name: String) throws -> (seeded: Bool, reason: String, sampled: UInt64) {
        guard let status = try guest.status(name) else { return (false, "no guest file", 0) }
        let (decision, sampled) = try guest.seedDecision(name, like: status, seed: seed)
        switch decision {
        case .seed: return (true, "", sampled)
        case let .remote(reason): return (false, reason, sampled)
        }
    }
    let fullSample = UInt64(spans.reduce(0) { $0 + $1.length })
    check(try decision("same.bin") == (true, "", fullSample), "an equal seed is used, after reading only the samples here")
    check(try decision("tiny.bin").seeded && decision("empty.bin") == (true, "", 0), "small and empty files are seeded")
    check(try decision("resized.bin") == (false, "the seed's file has \(size + 1) bytes, this one \(size)", 0),
          "a seed of another size is refused before anything is read")
    check(try decision("spot.bin").reason.contains("offset \(interior * block) differs"), "a changed sampled block is refused")
    check(try decision("tail.bin").reason.contains("offset \(40 * block) differs"), "a changed last byte is refused")
    check(try decision("missing.bin").reason == "the seed has no regular file of that name"
        && decision("linked.bin").reason == "the seed has no regular file of that name",
          "a seed without the file, or with a link in its place, is refused")
    check(try decision("hidden.bin").seeded, "accepted limitation: a change between the samples is not seen")

    var entries: [(name: String, status: VPhoneWindowsFileStatus)] = []
    for name in try guest.entries() {
        if let status = try guest.status(name), status.isRegularFile {
            entries.append((name, status))
        }
    }
    let fetched = SeedFetched()
    let report = try guest.fetchRegularFiles(entries, seed: seed, lanes: 3) { name, _, file in
        let data = try seedReadAll(file)
        _ = fetched.record(name, data)
        return UInt64(data.count)
    }
    let expected = Dictionary(uniqueKeysWithValues: cases.map { ($0.0, $0.0 == "hidden.bin" ? $0.2! : $0.1) })
    check(fetched.all == expected, "every file arrives with the guest's bytes (hidden.bin: the seed's)")
    check(report.seededFiles == 4 && report.remoteFiles == 5
        && report.seededBytes == UInt64(2 * size + 4) && report.remoteBytes == UInt64(5 * size),
          "fetchRegularFiles counts 4 seeded files and 5 read here")
    check(report.refused.map(\.name) == ["linked.bin", "missing.bin", "resized.bin", "spot.bin", "tail.bin"],
          "the refusals are reported in entry order")
    check(report.sampledBytes == 4 * fullSample + 4, "samples were read here only for the same-size seeds")
    print("seeded fetch: \(report.seededFiles) seeded, \(report.remoteFiles) read here; "
        + "refused: \(report.refused.map { "\($0.name) (\($0.reason))" }.joined(separator: "; "))")

    // A seed file that gives fewer bytes than the guest's size is read again here.
    let short = SeedFetched()
    let retried = try guest.fetchRegularFiles(entries.filter { $0.name == "same.bin" }, seed: seed, lanes: 1) { name, _, file in
        let data = try seedReadAll(file)
        return short.record(name, data) == 1 ? 0 : UInt64(data.count)
    }
    check(short.callCount("same.bin") == 2 && short.all["same.bin"] == base && retried.remoteFiles == 1
        && retried.refused.first?.reason == "the seed gave 0 of its \(size) bytes", "a short seed read is redone from the guest")

    // Without a seed every file is read here.
    let plain = try guest.fetchRegularFiles(entries, seed: nil, lanes: 2) { _, _, file in
        UInt64(try seedReadAll(file).count)
    }
    check(plain.remoteFiles == entries.count && plain.seededFiles == 0 && plain.sampledBytes == 0 && plain.refused.isEmpty,
          "without a seed every file is read here")
    _ = try root.removeItem("mirror")
}
