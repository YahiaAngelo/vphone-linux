import Foundation
import VPhoneCoreKit
#if os(Windows)
import WinSDK
#endif

enum VPhoneVirtualMachineSelection {
    private static var isTTY: Bool {
        #if os(Windows)
        // vphone-windows: Foundation has no descriptor for a Windows
        // FileHandle; stdin is interactive when its handle is a console.
        var mode: DWORD = 0
        return GetConsoleMode(FileHandle.standardInput._handle, &mode)
        #else
        isatty(FileHandle.standardInput.fileDescriptor) != 0
        #endif
    }

    private static func err(_ s: String) {
        FileHandle.standardError.write(Data((s + "\n").utf8))
    }

    /// Resolve an existing-VM name, prompting with a numbered picker when omitted.
    static func resolveExisting(_ provided: String?, in library: VPhoneLibrary) throws -> String {
        if let provided, !provided.isEmpty {
            return provided
        } // supplied name → no library scan
        let names = try library.bundles().map(\.name).sorted() // no-name path: propagate real scan errors
        return try VPhoneVirtualMachinePicker.resolve(
            provided: nil,
            names: names,
            libraryRoot: library.root.path,
            isInteractive: isTTY,
            read: { readLine(strippingNewline: true) },
            write: { err($0) },
        )
    }

    /// Resolve a NEW name (rename/clone destination): return it if given, else prompt for text.
    static func resolveNewName(_ provided: String?, prompt: String) throws -> String {
        if let provided, !provided.isEmpty {
            return provided
        }
        guard isTTY else { throw VPhoneVirtualMachinePickerError.notInteractive }
        FileHandle.standardError.write(Data((prompt + " ").utf8))
        guard let line = readLine(strippingNewline: true)?
            .trimmingCharacters(in: .whitespacesAndNewlines), !line.isEmpty
        else {
            throw VPhoneVirtualMachinePickerError.aborted
        }
        return line
    }
}
