import Foundation
import WinSDK

/// Native Windows counterpart of the asset staging in
/// `VPhoneFirmwarePreparer.mergeCloudOS` and `VPhonePCCGPUDriver.stage(from:)`.
///
/// The cloudOS tree and every supplied input are read only; all writes land in
/// the caller's private iPhone staging tree. Copied entries must be ordinary
/// files and directories: any Windows reparse point (symlink, junction, cloud
/// placeholder, ...) is rejected before anything is copied or replaced.
enum WindowsFirmwareAssets {
    static let gpuBundleName = "AppleParavirtGPUMetalIOGPUFamily.bundle"
    static let gpuExecutableName = "AppleParavirtGPUMetalIOGPUFamily"
    static let gpuBundleIdentifier = "com.apple.driver.AppleParavirtGPUMetalIOGPUFamily"
    static let compilerPluginName = "libAppleParavirtCompilerPluginIOGPUFamily.dylib"

    enum Error: Swift.Error, LocalizedError {
        case missingComponent(URL)
        case notDirectory(URL)
        case reparsePoint(URL)
        case invalidGPUBundle(URL, reason: String)
        case wrongPlatformVersion(URL, expected: String, actual: String)
        case invalidCompilerPlugin(URL, reason: String)
        case win32(operation: String, URL, code: DWORD)

        var errorDescription: String? {
            switch self {
            case let .missingComponent(url):
                "Missing firmware component: \(url.path)"
            case let .notDirectory(url):
                "Expected a directory: \(url.path)"
            case let .reparsePoint(url):
                "Refusing reparse point (symlink, junction or placeholder): \(url.path)"
            case let .invalidGPUBundle(url, reason):
                "The GPU driver at \(url.path) is incomplete or invalid: \(reason)"
            case let .wrongPlatformVersion(url, expected, actual):
                "The GPU driver at \(url.path) is for iPhoneOS \(actual), but cloudOS \(expected) is required."
            case let .invalidCompilerPlugin(url, reason):
                "The GPU compiler plugin at \(url.path) is invalid: \(reason)"
            case let .win32(operation, url, code):
                "\(operation) failed for \(url.path) (Win32 error \(code))"
            }
        }
    }

    // MARK: - cloudOS merge

    /// Same selection and overwrite rules as upstream `mergeCloudOS`:
    /// kernelcaches, five Firmware subdirectories and top-level Firmware
    /// `.im4p` files replace the iPhone's; `.dmg` images and their
    /// `.dmg.trustcache` files are added only where the iPhone has none.
    static func mergeCloudOS(from cloud: URL, into phone: URL) throws {
        try requireDirectory(cloud)
        try requireDirectory(phone)
        try copyMatching(from: cloud, into: phone) { $0.hasPrefix("kernelcache.") }
        let cloudFirmware = cloud.appendingPathComponent("Firmware")
        let phoneFirmware = phone.appendingPathComponent("Firmware")
        for subdirectory in ["agx", "all_flash", "ane", "dfu", "pmp"] {
            let source = cloudFirmware.appendingPathComponent(subdirectory)
            let destination = phoneFirmware.appendingPathComponent(subdirectory)
            guard try attributes(of: source) != nil else { throw Error.missingComponent(source) }
            try ensureDirectory(phoneFirmware)
            try ensureDirectory(destination)
            try copyMatching(from: source, into: destination) { _ in true }
        }
        try copyMatching(from: cloudFirmware, into: phoneFirmware) { $0.hasSuffix(".im4p") }
        try copyMatching(from: cloud, into: phone, overwrite: false) { $0.hasSuffix(".dmg") }
        try copyMatching(from: cloudFirmware, into: phoneFirmware, overwrite: false) {
            $0.hasSuffix(".dmg.trustcache")
        }
    }

    // MARK: - GPU driver

    /// Stages an explicit local GPU driver bundle as `.pcc-gpu/<bundle>`,
    /// validated like upstream `VPhonePCCGPUDriver.stage(from:)`. An explicitly
    /// supplied compiler plugin is merged under its canonical name; without
    /// one the staged bundle carries no plugin (there is no fallback source).
    static func stageGPUDriver(
        from bundle: URL,
        into phone: URL,
        expectedPlatformVersion: String,
        plugin: URL?,
    ) throws {
        let source = bundle.standardizedFileURL
        try validateGPUBundle(at: source, expectedPlatformVersion: expectedPlatformVersion)
        try requireOrdinaryTree(source)
        if let plugin {
            try validateCompilerPlugin(plugin)
        }
        try requireDirectory(phone)

        let stagingDirectory = phone.appendingPathComponent(".pcc-gpu")
        let destination = stagingDirectory.appendingPathComponent(gpuBundleName)
        try ensureDirectory(stagingDirectory)
        try replace(destination, withCopyOf: source)
        print("[+] GPU driver staged: \(destination.path)")

        if let plugin {
            print("[*] Merging supplied GPU compiler plugin...")
            try replace(destination.appendingPathComponent(compilerPluginName), withCopyOf: plugin)
        } else {
            print("[*] No GPU compiler plugin supplied; the staged GPU bundle carries none")
        }
    }

    /// A point release's driver names the SDK it was built with: cloudOS
    /// 18.7.2 ships one that says 18.7. Compare major and minor only.
    static func release(_ version: String) -> String {
        version.split(separator: ".").prefix(2).joined(separator: ".")
    }

    private static func validateGPUBundle(at source: URL, expectedPlatformVersion: String) throws {
        guard try isDirectory(source) else {
            throw Error.invalidGPUBundle(source, reason: "not a directory")
        }
        for file in [gpuExecutableName, "Info.plist", "_CodeSignature/CodeResources"] {
            guard try isFile(source.appendingPathComponent(file)) else {
                throw Error.invalidGPUBundle(source, reason: "missing \(file)")
            }
        }
        let info = try Data(contentsOf: source.appendingPathComponent("Info.plist"), options: .mappedIfSafe)
        guard let properties = try PropertyListSerialization.propertyList(from: info, format: nil) as? [String: Any]
        else { throw Error.invalidGPUBundle(source, reason: "Info.plist is not a dictionary") }
        guard properties["CFBundleIdentifier"] as? String == gpuBundleIdentifier else {
            throw Error.invalidGPUBundle(source, reason: "CFBundleIdentifier is not \(gpuBundleIdentifier)")
        }
        guard properties["CFBundleExecutable"] as? String == gpuExecutableName else {
            throw Error.invalidGPUBundle(source, reason: "CFBundleExecutable is not \(gpuExecutableName)")
        }
        let actual = properties["DTPlatformVersion"] as? String ?? "unknown"
        guard release(actual) == release(expectedPlatformVersion) else {
            throw Error.wrongPlatformVersion(source, expected: expectedPlatformVersion, actual: actual)
        }
    }

    private static func validateCompilerPlugin(_ plugin: URL) throws {
        guard plugin.lastPathComponent == compilerPluginName else {
            throw Error.invalidCompilerPlugin(plugin, reason: "expected a file named \(compilerPluginName)")
        }
        guard try isFile(plugin) else {
            throw Error.invalidCompilerPlugin(plugin, reason: "not a regular file")
        }
    }

    // MARK: - Copying

    private static func copyMatching(
        from source: URL,
        into destination: URL,
        overwrite: Bool = true,
        where predicate: (String) -> Bool,
    ) throws {
        try requireDirectory(source)
        let names = try FileManager.default.contentsOfDirectory(atPath: source.path).filter(predicate)
        for name in names {
            let to = destination.appendingPathComponent(name)
            if !overwrite, try attributes(of: to) != nil {
                continue
            }
            try replace(to, withCopyOf: source.appendingPathComponent(name))
        }
    }

    /// Upstream `clone` without `clonefile`: remove any existing destination,
    /// then copy bytes. Both sides are checked for reparse points first, and
    /// the copy is made writable so later patch stages can rewrite it.
    private static func replace(_ destination: URL, withCopyOf source: URL) throws {
        let fm = FileManager.default
        guard try attributes(of: source) != nil else { throw Error.missingComponent(source) }
        try requireOrdinaryTree(source)
        if try attributes(of: destination) != nil {
            try requireOrdinaryTree(destination)
            try fm.removeItem(at: destination)
        }
        try fm.copyItem(at: source, to: destination)
        try makeWritable(destination)
    }

    private static func makeWritable(_ root: URL) throws {
        let readOnly = DWORD(FILE_ATTRIBUTE_READONLY)
        let settable = DWORD(FILE_ATTRIBUTE_ARCHIVE) | DWORD(FILE_ATTRIBUTE_HIDDEN)
            | DWORD(FILE_ATTRIBUTE_NOT_CONTENT_INDEXED) | DWORD(FILE_ATTRIBUTE_OFFLINE)
            | DWORD(FILE_ATTRIBUTE_SYSTEM) | DWORD(FILE_ATTRIBUTE_TEMPORARY)
        try forEachOrdinaryEntry(in: root) { url, attributes in
            guard attributes & DWORD(FILE_ATTRIBUTE_DIRECTORY) == 0, attributes & readOnly != 0 else { return }
            var updated = attributes & settable
            if updated == 0 { updated = DWORD(FILE_ATTRIBUTE_NORMAL) }
            let ok = try withWin32Path(url) { SetFileAttributesW($0, updated) }
            guard ok else { throw Error.win32(operation: "SetFileAttributesW", url, code: GetLastError()) }
        }
    }

    // MARK: - Entry checks

    private static func requireDirectory(_ url: URL) throws {
        guard try attributes(of: url) != nil else { throw Error.missingComponent(url) }
        guard try isDirectory(url) else { throw Error.notDirectory(url) }
    }

    private static func ensureDirectory(_ url: URL) throws {
        if try attributes(of: url) != nil {
            guard try isDirectory(url) else { throw Error.notDirectory(url) }
        } else {
            try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        }
    }

    private static func requireOrdinaryTree(_ root: URL) throws {
        try forEachOrdinaryEntry(in: root) { _, _ in }
    }

    /// Visits `root` and, for a directory, every descendant; throws on any
    /// reparse point instead of following or copying it.
    private static func forEachOrdinaryEntry(in root: URL, _ body: (URL, DWORD) throws -> Void) throws {
        guard let rootAttributes = try attributes(of: root) else { throw Error.missingComponent(root) }
        try body(root, rootAttributes)
        guard rootAttributes & DWORD(FILE_ATTRIBUTE_DIRECTORY) != 0 else { return }
        for name in try FileManager.default.contentsOfDirectory(atPath: root.path) {
            try forEachOrdinaryEntry(in: root.appendingPathComponent(name), body)
        }
    }

    private static func isDirectory(_ url: URL) throws -> Bool {
        guard let attributes = try attributes(of: url) else { return false }
        return attributes & DWORD(FILE_ATTRIBUTE_DIRECTORY) != 0
    }

    private static func isFile(_ url: URL) throws -> Bool {
        guard let attributes = try attributes(of: url) else { return false }
        return attributes & DWORD(FILE_ATTRIBUTE_DIRECTORY) == 0
    }

    /// Attributes of the entry itself (never its reparse target), or nil when
    /// it does not exist. Reparse points are rejected here.
    private static func attributes(of url: URL) throws -> DWORD? {
        var data = WIN32_FILE_ATTRIBUTE_DATA()
        let ok = try withWin32Path(url) { GetFileAttributesExW($0, GetFileExInfoStandard, &data) }
        guard ok else {
            let code = GetLastError()
            if code == DWORD(ERROR_FILE_NOT_FOUND) || code == DWORD(ERROR_PATH_NOT_FOUND) { return nil }
            throw Error.win32(operation: "GetFileAttributesExW", url, code: code)
        }
        guard data.dwFileAttributes & DWORD(FILE_ATTRIBUTE_REPARSE_POINT) == 0 else {
            throw Error.reparsePoint(url)
        }
        return data.dwFileAttributes
    }

    /// Native backslash path, extended-length prefixed when it would exceed
    /// the legacy MAX_PATH limit.
    private static func withWin32Path<R>(_ url: URL, _ body: (UnsafePointer<WCHAR>) throws -> R) throws -> R {
        var path = url.standardizedFileURL.withUnsafeFileSystemRepresentation { $0.map { String(cString: $0) } } ?? ""
        path = path.replacingOccurrences(of: "/", with: "\\")
        if path.utf16.count >= 248, !path.hasPrefix("\\\\?\\") {
            path = path.hasPrefix("\\\\") ? "\\\\?\\UNC\\" + String(path.dropFirst(2)) : "\\\\?\\" + path
        }
        return try path.withCString(encodedAs: UTF16.self) { try body($0) }
    }
}
