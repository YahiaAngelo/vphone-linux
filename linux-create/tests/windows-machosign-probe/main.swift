// Windows probe for MachOKit and VPhoneSign, driven by tests/test_windows_machosign.py.
//
// usage: windows-machosign-probe <arm64 Mach-O> <empty work folder>
//
// 1. Parses the Mach-O with MachOKit: header, every load command, the code
//    signature and each CodeDirectory, whose code slots must hash the pages
//    of the file.
// 2. Signs copies in the work folder with VPhoneSigner.sign(fileAt:), ldid
//    style and Apple ad hoc style, one of them read-only and with a leftover
//    temporary beside it, and checks each result the same way: every code
//    slot of every CodeDirectory is the digest of its page, the identifier is
//    the file name, and the bytes returned are the bytes written.
import Crypto
import Foundation
import MachOKit
import VPhoneSign
import WinSDK

struct ProbeFailure: Error, CustomStringConvertible {
    let description: String
}

func require(_ condition: Bool, _ message: @autoclosure () -> String) throws {
    if !condition { throw ProbeFailure(description: message()) }
}

func digest(_ type: CodeSignHashType, of data: Data) -> Data {
    switch type {
    case .sha1: Data(Insecure.SHA1.hash(data: data))
    case .sha256, .sha256_truncated: Data(SHA256.hash(data: data))
    case .sha384: Data(SHA384.hash(data: data))
    }
}

struct Inspection {
    var commands = 0
    var directories: [(identifier: String, hashType: CodeSignHashType, slots: Int, flags: UInt32)] = []
}

/// Everything step 1 checks, for one file.
func inspect(_ url: URL) throws -> Inspection {
    let bytes = try Data(contentsOf: url)
    guard case let .machO(machO) = try MachOKit.loadFromFile(url: url) else {
        throw ProbeFailure(description: "\(url.lastPathComponent): expected a thin Mach-O")
    }
    let header = machO.header
    try require(header.magic == .magic64, "not MH_MAGIC_64")
    try require(header.cpuType == .arm64, "cputype \(String(describing: header.cpuType))")

    var result = Inspection()
    var commandBytes = 0
    var signature: linkedit_data_command?
    var segments: [String] = []
    for command in machO.loadCommands {
        result.commands += 1
        commandBytes += command.commandSize
        try require(command.commandSize >= 8 && command.commandSize % 8 == 0,
                    "load command \(command.type) has size \(command.commandSize)")
        switch command {
        case let .codeSignature(info): signature = info.layout
        case let .segment64(segment): segments.append(segment.segmentName)
        default: break
        }
    }
    try require(result.commands == Int(header.layout.ncmds),
                "\(result.commands) load commands, header says \(header.layout.ncmds)")
    try require(commandBytes == Int(header.layout.sizeofcmds),
                "\(commandBytes) command bytes, header says \(header.layout.sizeofcmds)")
    try require(segments.contains("__TEXT") && segments.contains("__LINKEDIT"), "segments \(segments)")
    guard let signature else { throw ProbeFailure(description: "no LC_CODE_SIGNATURE") }
    try require(Int(signature.dataoff) + Int(signature.datasize) <= bytes.count, "signature past the end")

    guard let codeSign = machO.codeSign else { throw ProbeFailure(description: "MachOKit read no signature") }
    let directories = codeSign.codeDirectories
    try require(!directories.isEmpty, "no CodeDirectory")
    for directory in directories {
        let layout = directory.layout
        guard let hashType = directory.hashType else {
            throw ProbeFailure(description: "unknown hash type \(layout.hashType)")
        }
        let pageSize = layout.pageSize == 0 ? 0 : 1 << Int(layout.pageSize)
        let codeLimit = directory.codeLimit64(in: codeSign).map { Int($0.layout.codeLimit64) }
            .flatMap { $0 == 0 ? nil : $0 } ?? Int(layout.codeLimit)
        try require(codeLimit == Int(signature.dataoff), "codeLimit \(codeLimit), signature at \(signature.dataoff)")
        try require(pageSize > 0, "pageSize 0")
        let slots = Int(layout.nCodeSlots)
        try require(slots == (codeLimit + pageSize - 1) / pageSize, "\(slots) slots for \(codeLimit) bytes")
        for slot in 0 ..< slots {
            let start = slot * pageSize
            let page = bytes.subdata(in: start ..< min(start + pageSize, codeLimit))
            let expected = digest(hashType, of: page).prefix(Int(layout.hashSize))
            guard let stored = directory.hash(forSlot: slot, in: codeSign), stored == expected else {
                throw ProbeFailure(description: "\(hashType) slot \(slot) does not hash its page")
            }
        }
        result.directories.append((directory.identifier(in: codeSign), hashType, slots, layout.flags))
    }
    return result
}

func setReadOnly(_ url: URL) throws {
    let ok = url.path.withCString(encodedAs: UTF16.self) {
        SetFileAttributesW($0, DWORD(FILE_ATTRIBUTE_READONLY))
    }
    try require(ok, "cannot make \(url.path) read-only: \(GetLastError())")
}

func isReadOnly(_ url: URL) -> Bool {
    let attributes = url.path.withCString(encodedAs: UTF16.self) { GetFileAttributesW($0) }
    return attributes != INVALID_FILE_ATTRIBUTES && attributes & DWORD(FILE_ATTRIBUTE_READONLY) != 0
}

func run() throws {
    let arguments = CommandLine.arguments
    guard arguments.count == 3 else {
        throw ProbeFailure(description: "usage: windows-machosign-probe <Mach-O> <empty work folder>")
    }
    let source = URL(fileURLWithPath: arguments[1])
    let work = URL(fileURLWithPath: arguments[2], isDirectory: true)
    try require((try FileManager.default.contentsOfDirectory(atPath: work.path)).isEmpty, "work folder is not empty")

    let original = try inspect(source)
    print("original: \(original.commands) load commands")
    for directory in original.directories {
        print("original: CodeDirectory \(directory.hashType) \(directory.slots) slots \(directory.identifier)")
    }

    let name = source.lastPathComponent
    let cases: [(folder: String, style: VPhoneSignOptions.Style, readOnly: Bool)] = [
        ("ldid", .ldid, false),
        ("apple-adhoc", .appleAdHoc, true),
    ]
    for (folder, style, readOnly) in cases {
        let directory = work.appendingPathComponent(folder, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        let copy = directory.appendingPathComponent(name)
        try FileManager.default.copyItem(at: source, to: copy)
        let leftover = directory.appendingPathComponent(".\(name).vphonesign")
        if readOnly {
            try setReadOnly(copy)
            // an interrupted run's temporary, which signing must replace
            try Data("stale".utf8).write(to: leftover)
            try setReadOnly(leftover)
        }

        let returned = try VPhoneSigner.sign(fileAt: copy, options: .init(style: style))
        let written = try Data(contentsOf: copy)
        try require(returned == written, "\(folder): returned bytes differ from the file")
        try require(written != (try Data(contentsOf: source)), "\(folder): signing changed nothing")
        try require(!FileManager.default.fileExists(atPath: leftover.path), "\(folder): temporary left behind")
        try require(isReadOnly(copy) == readOnly, "\(folder): read-only attribute not carried over")
        let entries = try FileManager.default.contentsOfDirectory(atPath: directory.path)
        try require(entries == [name], "\(folder): unexpected files \(entries)")

        let signed = try inspect(copy)
        try require(signed.commands == original.commands, "\(folder): \(signed.commands) load commands")
        try require(!signed.directories.isEmpty, "\(folder): no CodeDirectory")
        for directory in signed.directories {
            try require(directory.identifier == name, "\(folder): identifier \(directory.identifier)")
            let adhoc = directory.flags & 0x2 != 0
            try require(adhoc == (style == .appleAdHoc), "\(folder): flags 0x\(String(directory.flags, radix: 16))")
            print("\(folder): CodeDirectory \(directory.hashType) \(directory.slots) slots verified")
        }
        try require(try VPhoneSigner.identifier(ofFileAt: copy) == name, "\(folder): identifier read back")
    }
    print("ok")
}

do {
    try run()
} catch {
    FileHandle.standardError.write(Data("windows-machosign-probe: \(error)\n".utf8))
    exit(1)
}
