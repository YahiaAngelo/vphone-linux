import FirmwarePatcher
import Foundation
import VPhoneCoreKit
import WinSDK
import WinSys

private struct AssemblyError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

private func diagnostic(_ message: String) {
    FileHandle.standardError.write(Data((message + "\n").utf8))
}

private func requireSuccess(_ code: DWORD, _ operation: String) throws {
    guard code == ERROR_SUCCESS else {
        throw AssemblyError("\(operation): Windows error \(code)")
    }
}

private func childPath(_ parent: String, _ name: String) -> String {
    parent + (parent.hasSuffix("/") || parent.hasSuffix("\\") ? "" : "\\") + name
}

private func extract(_ archive: String, with executable: URL, into parent: String, named name: String) throws {
    let process = Process()
    process.executableURL = executable
    process.arguments = [archive, parent, name]
    try process.run()
    process.waitUntilExit()
    guard process.terminationReason == .exit, process.terminationStatus == 0 else {
        throw AssemblyError("IPSW extractor failed for \(archive): \(process.terminationStatus)")
    }
}

private func manifest(in tree: URL, version: String, build: String, product: String) throws -> URL {
    let path = tree.appendingPathComponent("BuildManifest.plist")
    let data = try Data(contentsOf: path, options: .mappedIfSafe)
    guard let plist = try PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
          plist["ProductVersion"] as? String == version,
          plist["ProductBuildVersion"] as? String == build,
          let products = plist["SupportedProductTypes"] as? [String],
          products.contains(product) else {
        throw AssemblyError("Expected \(product) \(version) (\(build)) at \(path.path)")
    }
    guard let identities = plist["BuildIdentities"] as? [[String: Any]], !identities.isEmpty else {
        throw AssemblyError("No build identities in \(path.path)")
    }
    for identity in identities {
        guard let components = identity["Manifest"] as? [String: [String: Any]] else {
            throw AssemblyError("Invalid component manifest in \(path.path)")
        }
        for (component, entry) in components {
            guard let raw = (entry["Info"] as? [String: Any])?["Path"] else { continue }
            guard let relative = raw as? String, !relative.isEmpty,
                  relative.split(separator: "/", omittingEmptySubsequences: false)
                    .allSatisfy({ VPhoneVirtualMachineManifest.isPlainFileName(String($0)) }) else {
                throw AssemblyError("Invalid \(component) path in \(path.path)")
            }
        }
    }
    return path
}

private func assemble(_ args: [String]) throws {
    let extractor = URL(fileURLWithPath: args[1])
    let parentPath = args[4]
    let driver = URL(fileURLWithPath: args[5], isDirectory: true)
    let plugin = args.count == 7 ? URL(fileURLWithPath: args[6]) : nil
    let guest = VPhoneGuestDevice.iPhone17_3
    let name = guest.restoreTreeName(version: "26.6.2", build: "23G90")

    var parentHandle: HANDLE?
    try requireSuccess(parentPath.withCString(encodedAs: UTF16.self) {
        winfs_open_root($0, &parentHandle, nil)
    }, "Open restore tree parent \(parentPath)")
    guard let parentHandle else { throw AssemblyError("No restore tree parent handle") }
    defer { CloseHandle(parentHandle) }

    var existing: HANDLE?
    let destination = name.withCString(encodedAs: UTF16.self) {
        winfs_open_at(parentHandle, $0, WINFS_OPEN_DIRECTORY, &existing, nil)
    }
    if destination == DWORD(ERROR_SUCCESS), let existing { CloseHandle(existing) }
    if destination != DWORD(ERROR_FILE_NOT_FOUND) {
        let error = destination == DWORD(ERROR_SUCCESS) ? DWORD(ERROR_ALREADY_EXISTS) : destination
        throw AssemblyError("Restore tree destination unavailable: \(name) (Windows error \(error))")
    }

    let workName = ".vphone-fw-\(UUID().uuidString)"
    let workPath = childPath(parentPath, workName)
    var workHandle: HANDLE?
    try requireSuccess(workName.withCString(encodedAs: UTF16.self) {
        winfs_open_at(parentHandle, $0, WINFS_CREATE_DIRECTORY, &workHandle, nil)
    }, "Create private firmware staging directory")
    guard let workHandle else { throw AssemblyError("No firmware staging directory handle") }

    var published = false
    defer {
        CloseHandle(workHandle)
        if published {
            do { try FileManager.default.removeItem(atPath: workPath) }
            catch { diagnostic("Warning: staging cleanup failed at \(workPath): \(error.localizedDescription)") }
        } else {
            diagnostic("Unpublished firmware staging directory retained: \(workPath)")
        }
    }

    try extract(args[2], with: extractor, into: workPath, named: "phone")
    try extract(args[3], with: extractor, into: workPath, named: "cloud")
    let phone = URL(fileURLWithPath: childPath(workPath, "phone"), isDirectory: true)
    let cloud = URL(fileURLWithPath: childPath(workPath, "cloud"), isDirectory: true)
    let phoneManifest = try manifest(in: phone, version: "26.6.2", build: "23G90", product: guest.productType)
    _ = try manifest(in: cloud, version: "26.4", build: "23E5207q", product: "iPhone99,11")
    try FileManager.default.copyItem(at: phoneManifest, to: phone.appendingPathComponent("iPhone-BuildManifest.plist"))
    try WindowsFirmwareAssets.mergeCloudOS(from: cloud, into: phone)
    try FirmwareManifest.generate(iPhoneDir: phone, cloudOSDir: cloud, device: guest, verbose: true)
    try WindowsFirmwareAssets.stageGPUDriver(from: driver, into: phone, expectedPlatformVersion: "26.4", plugin: plugin)

    var treeHandle: HANDLE?
    try requireSuccess("phone".withCString(encodedAs: UTF16.self) {
        winfs_open_at(workHandle, $0, WINFS_OPEN_DIRECTORY_FOR_RENAME, &treeHandle, nil)
    }, "Open complete firmware tree for publication")
    guard let treeHandle else { throw AssemblyError("No firmware tree handle") }
    defer { CloseHandle(treeHandle) }
    try requireSuccess(name.withCString(encodedAs: UTF16.self) {
        winfs_publish_at(treeHandle, parentHandle, $0)
    }, "Publish firmware tree \(name)")
    published = true
    print("Unpatched hybrid restore tree: \(childPath(parentPath, name))")
}

let arguments = CommandLine.arguments
if arguments.count != 6 && arguments.count != 7 {
    diagnostic("Usage: windows-fw-assemble EXTRACTOR.EXE PHONE-IPSW CLOUD-IPSW ABSOLUTE-PARENT GPU-BUNDLE [GPU-COMPILER-PLUGIN]")
    ExitProcess(2)
}

do { try assemble(arguments) }
catch {
    diagnostic(error.localizedDescription)
    ExitProcess(1)
}
