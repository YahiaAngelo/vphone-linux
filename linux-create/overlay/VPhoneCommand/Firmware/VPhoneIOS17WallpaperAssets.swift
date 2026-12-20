// vphone-linux overlay: HEIC -> PNG with libheif's heif-dec (or heif-convert) instead of ImageIO; the
// asset regex is #/…/# (bare /…/ literals need Swift 6 mode, and linux-create builds in 5 mode).
import ArgumentParser
import FirmwarePatcher
import Foundation
import VPhoneCoreKit

enum VPhoneIOS17WallpaperAssets {
    private static let document = "main.caml"
    private static let backup = "main.caml.vphone-original"

    static func update(system: VPhoneConfinedDirectory, enabled: Bool) throws -> Int {
        let path = String(FirmwareGuestSystemPatchSet.ios17WallpaperPath.dropFirst())
        guard try system.isDirectory(path) else { return 0 }
        let wallpapers = try system.directory(path)
        var converted = 0
        for name in try wallpapers.entries() where name.hasPrefix("7565.") && name.hasSuffix(".wallpaper") {
            let variant = try wallpapers.directory(name)
            for animation in try variant.entries() where animation.hasSuffix(".ca") {
                converted += try updateAnimation(variant.directory(animation), enabled: enabled)
            }
        }
        return converted
    }

    private static func updateAnimation(_ animation: VPhoneConfinedDirectory, enabled: Bool) throws -> Int {
        let hasBackup = try animation.isRegularFile(backup)
        guard enabled || hasBackup else { return 0 }
        // vphone-linux: without a HEIF decoder the wallpaper is left stock (the patch stays
        // pending) rather than failing the whole install; turning it off needs no decoder.
        if enabled, heifDecoder() == nil {
            print("  [!] \(FirmwareGuestSystemPatchSet.ios17Wallpaper): skipped, no HEIF decoder on this host (install libheif's heif-dec)")
            return 0
        }
        let original = try animation.readData(hasBackup ? backup : document)
        guard var xml = String(data: original, encoding: .utf8) else {
            throw ValidationError("The stock wallpaper animation is not UTF-8.")
        }
        let references = Set(xml.matches(of: #/src="(assets\/[^"\/]+\.HEIC)"/#).map { String($0.1) })
        guard !references.isEmpty else { return 0 }
        let assets = try animation.directory("assets")
        for reference in references.sorted() {
            guard let filename = reference.dropFirst("assets/".count).removingPercentEncoding,
                  !filename.contains("/"), !filename.contains("\0")
            else {
                throw ValidationError("Invalid stock wallpaper asset reference: \(reference)")
            }
            let pngName = String(filename.dropLast(".HEIC".count)) + ".vphone.png"
            let pngReference = String(reference.dropLast(".HEIC".count)) + ".vphone.png"
            if enabled {
                if !hasBackup, try assets.exists(pngName) {
                    throw ValidationError("The stock wallpaper asset already exists: \(pngName)")
                }
                try assets.writeFile(pngName, contents: png(from: assets.readData(filename)),
                                     mode: 0o644, owner: (0, 0))
                // Both src and relativePath refer to the same original image.
                xml = xml.replacingOccurrences(of: reference + "\"", with: pngReference + "\"")
            } else {
                try assets.removeItem(pngName)
            }
        }
        if enabled {
            if !hasBackup { try animation.copyFile(from: document, to: backup) }
            try animation.writeFile(document, contents: Data(xml.utf8), mode: 0o644, owner: (0, 0))
        } else {
            try animation.rename(backup, to: document)
        }
        return references.count
    }

    /// libheif's command-line decoder: heif-dec (libheif 1.17 and later) or
    /// heif-convert (earlier releases, same arguments).
    private static func heifDecoder() -> URL? {
        for name in ["heif-dec", "heif-convert"] {
            for directory in ["/usr/bin", "/usr/local/bin"] {
                let path = "\(directory)/\(name)"
                if FileManager.default.isExecutableFile(atPath: path) { return URL(fileURLWithPath: path) }
            }
        }
        return nil
    }

    private static func png(from original: Data) throws -> Data {
        guard let decoder = heifDecoder() else {
            throw ValidationError("The host has no HEIF decoder for a stock wallpaper image (install libheif's heif-dec).")
        }
        let folder = FileManager.default.temporaryDirectory
            .appendingPathComponent("vphone-wallpaper-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: folder) }
        let input = folder.appendingPathComponent("image.heic")
        let output = folder.appendingPathComponent("image.png")
        try original.write(to: input)
        let result = try VPhoneProcessRunner.runCapturing(decoder, [input.path, output.path])
        guard result.exitCode == 0, let data = try? Data(contentsOf: output), !data.isEmpty else {
            throw ValidationError("The host could not decode a stock wallpaper image: \(result.stderr)")
        }
        return data
    }
}
