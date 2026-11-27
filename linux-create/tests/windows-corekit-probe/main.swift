// Windows probe for VPhoneConfinedDirectory through its public API.
//
// Usage: windows-corekit-probe <root> <junction-target>
// <root> is a disposable empty folder holding only a directory junction named
// `escape` that points at <junction-target>, which holds a file `sentinel`.
// No privileges are needed (mklink /J). Exits 0 when every check passes.
import Foundation
import VPhoneArchiveKit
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

let arguments = CommandLine.arguments
guard arguments.count == 3 else {
    print("usage: windows-corekit-probe <root> <junction-target>")
    exit(2)
}
let target = URL(fileURLWithPath: arguments[2])

do {
    let root = try VPhoneConfinedDirectory(root: arguments[1])

    // Create, write, read, replace.
    let nested = try root.directory("a/b", create: true)
    try root.writeFile("a/b/file.txt", contents: Data("one".utf8), mode: 0o644)
    check(try root.readData("a/b/file.txt") == Data("one".utf8), "readData after writeFile")
    try root.writeFile("a/b/file.txt", contents: Data("two".utf8), mode: 0o644)
    check(try nested.readData("file.txt") == Data("two".utf8), "writeFile replaces atomically")
    check(try nested.entries() == ["file.txt"], "no staging file left behind")
    try root.overwriteFile("a/b/file.txt", contents: Data("three".utf8))
    check(try root.readData("a/b/file.txt") == Data("three".utf8), "overwriteFile in place")

    // Read-only mode maps to FILE_ATTRIBUTE_READONLY; removal still works.
    try root.writeFile("a/readonly.bin", contents: Data([1, 2, 3]), mode: 0o444)
    check(try root.status("a/readonly.bin").map { $0.attributes & 0x1 != 0 } == true, "mode 0444 is read-only")

    // Rename, copy, hard link.
    try root.rename("a/b/file.txt", to: "a/moved.txt")
    check(try !root.exists("a/b/file.txt") && root.isRegularFile("a/moved.txt"), "rename moves the entry")
    try root.copyFile(from: "a/moved.txt", to: "a/copy.txt")
    check(try root.readData("a/copy.txt") == Data("three".utf8), "copyFile copies contents")
    refuses("copyFile never replaces", { try root.copyFile(from: "a/moved.txt", to: "a/copy.txt") }) {
        if case .win32 = $0 { return true }
        return false
    }
    try root.link("a/moved.txt", to: "a/linked.txt")
    let opened = try root.openRegularFile("a/moved.txt")
    check(try root.refersTo("a/linked.txt", file: opened), "hard link names the same file")
    refuses("requireSingleLink refuses a hard-linked file", { _ = try root.openRegularFile("a/moved.txt", requireSingleLink: true) }) {
        $0 == .hardLinked("a/moved.txt")
    }

    // Tree copy.
    try root.copyTree(from: try root.directory("a"), to: "tree/copy")
    check(try root.readData("tree/copy/copy.txt") == Data("three".utf8), "copyTree copies files")
    check(try root.isDirectory("tree/copy/b"), "copyTree copies folders")

    // Junctions are never entered, written through or followed.
    check(try root.isSymlink("escape"), "a junction reads as a link")
    refuses("walking into a junction", { _ = try root.directory("escape") }) { $0 == .symbolicLink("escape") }
    refuses("writing through a junction", {
        try root.writeFile("escape/planted.txt", contents: Data("x".utf8), mode: 0o644)
    }) { $0 == .symbolicLink("escape/planted.txt") }
    refuses("reading through a junction", { _ = try root.readData("escape/sentinel") }) {
        $0 == .symbolicLink("escape/sentinel")
    }
    refuses("copying a tree with a junction", { try root.copyTree(from: root, to: "tree/withjunction") }) {
        if case .unsupported = $0 { return true }
        return false
    }

    // Paths that could leave the root.
    for bad in ["../x", "/x", "a//b", "a/./b", "a\\b", "NUL", "a/con.txt", "x:stream"] {
        refuses("invalid path \(bad)", { try root.writeFile(bad, contents: Data(), mode: 0o644) }) {
            $0 == .invalidPath(bad)
        }
    }

    // POSIX-only operations are explicit errors.
    refuses("setMode", { try root.setMode("a/moved.txt", 0o600) }) {
        if case .unsupported = $0 { return true }
        return false
    }
    refuses("owner", { try root.writeFile("a/owned", contents: Data(), mode: 0o644, owner: (501, 20)) }) {
        if case .unsupported = $0 { return true }
        return false
    }
    refuses("createSymlink", { try root.createSymlink(target: "a", at: "link") }) {
        if case .unsupported = $0 { return true }
        return false
    }

    // Removal: the junction goes as itself, its target stays.
    check(try root.removeItem("a") > 0, "removeItem reports freed bytes")
    check(try !root.exists("a"), "removeItem removes the tree")
    try root.removeItem("escape")
    check(try !root.exists("escape"), "removeItem removes the junction")
    check(FileManager.default.fileExists(atPath: target.appendingPathComponent("sentinel").path),
          "the junction target is untouched")
    try root.removeItem("tree")
    check(try root.entries().isEmpty, "root is empty again")

    // The path of the held root resolves back to the folder.
    check(try URL(fileURLWithPath: root.path).standardizedFileURL.path
        == URL(fileURLWithPath: arguments[1]).standardizedFileURL.path, "path of the held handle")
} catch {
    print("FAIL: unexpected error \(error)")
    failures += 1
}

if failures == 0 {
    print("VPhoneCoreKit: confined create/write/replace/rename/copy/link/tree copy, junction refusal and removal passed")
    exit(0)
}
print("\(failures) check(s) failed")
exit(1)
