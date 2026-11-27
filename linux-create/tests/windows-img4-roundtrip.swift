// Exercises Img4tool on Windows through the API FirmwarePatcher's
// Binary/IM4PHandler.swift uses: IM4P(Data), payload(), fourcc, description
// and IM4P(fourcc:description:payload:compression:). Built and driven by
// test_windows_img4_roundtrip.py.
//
//   im4p <file>                         round-trip a real container
//   im4m <file> valid|invalid           check the OpenSSL signature result
//   aes <cipher> <plain> <iv> <key>     decrypt an AES-256-CBC payload
import Foundation
import Img4tool

struct ProbeFailure: Error, CustomStringConvertible {
    let description: String
}

func require(_ condition: Bool, _ message: @autoclosure () -> String) throws {
    if !condition { throw ProbeFailure(description: message()) }
}

func read(_ path: String) throws -> Data {
    try Data(contentsOf: URL(fileURLWithPath: path))
}

/// Rebuilds the payload the way IM4PHandler.save does and parses the result again.
func roundTrip(_ original: IM4P, payload: Data, compression: String?) throws {
    let rebuilt = try IM4P(fourcc: original.fourcc, description: original.description,
                           payload: payload, compression: compression)
    let reparsed = try IM4P(rebuilt.data)
    let label = compression ?? "none"
    try require(reparsed.fourcc == original.fourcc,
                "\(label): fourcc \(reparsed.fourcc) != \(original.fourcc)")
    try require(reparsed.description == original.description,
                "\(label): description \(reparsed.description) != \(original.description)")
    try require(!reparsed.isEncrypted, "\(label): rebuilt container reports a KBAG")
    try require(try reparsed.payload() == payload, "\(label): payload differs after re-parse")
    print("\(label): \(rebuilt.data.count) bytes, payload equal")
}

func im4p(_ path: String) throws {
    let original = try IM4P(read(path))
    try require(original.fourcc.utf8.count == 4, "fourcc \(original.fourcc) is not four characters")
    try require(!original.isEncrypted, "\(path) is encrypted")
    let payload = try original.payload()
    try require(!payload.isEmpty, "empty payload")
    print("\(original.fourcc) \(original.description): container \(original.data.count) bytes, payload \(payload.count) bytes")
    // IM4PHandler.save writes these two. Img4tool's "lzss" encoder is not
    // exercised: LZSSCompressor.compressRaw traps on `1 ... 0` at offset 0 on
    // every platform (Vendor/Img4tool/Decompression.swift).
    for compression in [nil, "lzfse"] {
        try roundTrip(original, payload: payload, compression: compression)
    }
    // The container IM4PHandler writes back for iBSS is LZFSE-compressed.
    if original.fourcc == "ibss" {
        let saved = try IM4P(fourcc: original.fourcc, description: original.description,
                             payload: payload, compression: "lzfse")
        try require(saved.data.count < payload.count, "LZFSE iBSS container is not smaller than its payload")
    }
}

func im4m(_ path: String, expectValid: Bool) throws {
    let manifest = try IM4M(read(path))
    let valid = manifest.isSignatureValid
    try require(valid == expectValid, "signature valid=\(valid), expected \(expectValid)")
    print("signature valid=\(valid)")
}

func aes(cipher: String, plain: String, iv: String, key: String) throws {
    let ciphertext = try read(cipher)
    let plaintext = try read(plain)
    let container = try IM4P(fourcc: "aest", description: "aes", payload: ciphertext)
    try require(try IM4P(container.data).payload(iv: iv, key: key) == plaintext, "AES payload differs")
    let wrongKey = String(key.dropLast()) + (key.hasSuffix("0") ? "1" : "0")
    if let decoded = try? container.payload(iv: iv, key: wrongKey) {
        try require(decoded != plaintext, "a wrong key decrypted the payload")
    }
    print("aes: \(plaintext.count) bytes equal")
}

@main
enum Img4Roundtrip {
    static func main() {
        let arguments = Array(CommandLine.arguments.dropFirst())
        do {
            switch (arguments.first, arguments.count) {
            case ("im4p", 2):
                try im4p(arguments[1])
            case ("im4m", 3) where ["valid", "invalid"].contains(arguments[2]):
                try im4m(arguments[1], expectValid: arguments[2] == "valid")
            case ("aes", 5):
                try aes(cipher: arguments[1], plain: arguments[2], iv: arguments[3], key: arguments[4])
            default:
                throw ProbeFailure(description: "usage: im4p <file> | im4m <file> valid|invalid | aes <cipher> <plain> <iv> <key>")
            }
        } catch {
            FileHandle.standardError.write(Data("windows-img4-roundtrip: \(error)\n".utf8))
            exit(1)
        }
    }
}
