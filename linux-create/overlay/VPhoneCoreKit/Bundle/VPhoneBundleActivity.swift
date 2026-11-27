// vphone-linux overlay: open-file scan through /proc instead of libproc.
// vphone-windows: the Restart Manager's holder list (Shims/WinSys winproc_holders) and a
// handle-anchored socket-file check.
#if os(Windows)
import WinSDK
import WinSys
#endif
import Darwin
import Foundation

// MARK: - Activity

/// Whether a machine is in use, for operations that read or replace its state
/// files and need them to stand still: cloning, snapshotting and reverting.
///
/// A running `vphone-vm` keeps the disk image, `SEPStorage` and `nvram.bin`
/// open, and they move together: the SEP's anti-replay counters and the xART
/// gigalocker on the disk advance as a pair. A copy of a running machine can
/// take one at a different moment from the other, and the guest then panics in
/// the SEP on its next boot. So the check looks for any process holding one of
/// the three open, by device and inode rather than path. Another user's process
/// (a VM started under sudo) cannot be inspected without root, so a
/// `vphone.sock` counts as running too unless it is missing, not a socket, or
/// refuses the connection as a stale one does. A root-owned socket this user
/// may not connect to is running.
public enum VPhoneBundleActivity {
    /// The files a running VM holds open, and the ones a clone, snapshot or
    /// revert must take together, by their names inside the bundle.
    public static func stateFileNames(of bundle: VPhoneBundle) -> [String] {
        [bundle.manifest.diskImage, bundle.manifest.sepStorage, bundle.manifest.nvramStorage]
    }

    /// Throws `VPhoneBundleActivityError.running` unless the machine is stopped.
    ///
    /// Any holder refuses, not only a process that runs the machine: a file
    /// another program is reading or writing is not standing still either.
    /// The error names each holder's executable, so a refusal caused by, say,
    /// a backup tool reading `Disk.img` is not mistaken for a running VM.
    public static func requireStopped(_ bundle: VPhoneBundle) throws {
        try requireStopped(bundle, waitingForReaders: 0)
    }

    /// How long an operation that only reads a machine waits for holders
    /// that do not run it to close its files: Launchpad's disk meter holds an
    /// image for 0.1 s or less, longer on a slow Mac.
    public static let readerWait: TimeInterval = 2

    /// `requireStopped` for an operation that only reads the machine's files,
    /// a clone's source: while every holder is a process that does not run a
    /// machine (Launchpad's disk meter, Spotlight, a backup tool), it checks
    /// again every 0.1 s for up to `wait` seconds before refusing. A VM
    /// process holding a file, or a live control socket, refuses at once.
    /// Operations that write the files keep `requireStopped`.
    public static func requireStopped(_ bundle: VPhoneBundle, waitingForReaders wait: TimeInterval) throws {
        let urls = stateFileNames(of: bundle).map { bundle.url.appendingPathComponent($0) }
        let socket = bundle.url.appendingPathComponent("vphone.sock")
        try requireStopped(
            name: bundle.name,
            waitingForReaders: wait,
            holders: { processesHolding(urls).map { VPhoneProcessHolder(pid: $0) } },
            socketIsLive: { controlSocketIsLive(socket) },
            sleep: { Thread.sleep(forTimeInterval: $0) },
        )
    }

    /// The decision behind `requireStopped`, with the process table, the
    /// socket probe and the clock injected. With no holders the socket
    /// decides. Holders refuse at once when one runs a machine or the wait
    /// is over; otherwise, while the socket is not live, they are asked again
    /// after `interval`. With `wait` 0 the socket is not probed for a held
    /// machine, as before the wait existed.
    static func requireStopped(
        name: String,
        waitingForReaders wait: TimeInterval,
        interval: TimeInterval = 0.1,
        holders: () -> [VPhoneProcessHolder],
        socketIsLive: () -> Bool,
        sleep: (TimeInterval) -> Void,
    ) throws {
        var waited: TimeInterval = 0
        while true {
            let found = holders()
            if found.isEmpty {
                if socketIsLive() {
                    throw VPhoneBundleActivityError.running(name: name, holders: [])
                }
                return
            }
            // Compared with a margin, so 20 steps of 0.1 s make 2 s.
            if waited + interval / 2 >= wait || found.contains(where: \.runsMachine) || socketIsLive() {
                throw VPhoneBundleActivityError.running(name: name, holders: found)
            }
            sleep(interval)
            waited += interval
        }
    }

    // MARK: - Processes

    /// The processes of this user that have any of `urls` open, sorted. One
    /// pass over the process table, whatever the number of files; a missing
    /// file is held by nobody.
    static func processesHolding(_ urls: [URL]) -> [pid_t] {
        #if os(Windows)
        // vphone-windows: the Restart Manager names every process, in any
        // session, that has one of the files open; a missing file is held by
        // nobody. When it cannot answer, the files count as held by an
        // unknown process (pid 0) rather than as free: a refused clone is
        // safer than a torn copy.
        let paths = urls.map { VPhoneWindowsFiles.win32Path($0.path) }
            .filter { FileManager.default.fileExists(atPath: $0) }
        guard !paths.isEmpty else { return [] }
        let wide = paths.map { path -> UnsafeMutablePointer<WCHAR> in
            let units = Array(path.utf16) + [0]
            let copy = UnsafeMutablePointer<WCHAR>.allocate(capacity: units.count)
            copy.initialize(from: units, count: units.count)
            return copy
        }
        defer { wide.forEach { $0.deallocate() } }
        let list: [UnsafePointer<WCHAR>?] = wide.map { UnsafePointer($0) }
        var pids = [DWORD](repeating: 0, count: 64)
        var count: DWORD = 0
        var code = winproc_holders(list, DWORD(list.count), &pids, DWORD(pids.count), &count)
        if code == DWORD(ERROR_MORE_DATA) {
            pids = [DWORD](repeating: 0, count: Int(count))
            code = winproc_holders(list, DWORD(list.count), &pids, DWORD(pids.count), &count)
        }
        guard code == DWORD(ERROR_SUCCESS) else { return [0] }
        return Set(pids[..<Int(count)]).map { pid_t(bitPattern: $0) }.sorted()
        #else
        var targets = Set<FileID>()
        for url in urls {
            var info = stat()
            if stat(url.path, &info) == 0 {
                targets.insert(FileID(device: info.st_dev, inode: info.st_ino))
            }
        }
        guard !targets.isEmpty else { return [] }
        return VPhoneGuestProcesses.allPIDs().filter { holds(pid: $0, anyOf: targets) }
        #endif
    }

    #if !os(Windows)

    private struct FileID: Hashable {
        let device: dev_t
        let inode: ino_t
    }

    private static func holds(pid: pid_t, anyOf targets: Set<FileID>) -> Bool {
        // vphone-linux: /proc/PID/fd instead of libproc. Another user's process
        // is unreadable (EACCES) and skipped, as on macOS.
        let dir = "/proc/\(pid)/fd"
        guard let fds = try? FileManager.default.contentsOfDirectory(atPath: dir) else { return false }
        for fd in fds {
            var info = stat()
            guard stat("\(dir)/\(fd)", &info) == 0 else { continue }
            if targets.contains(FileID(device: info.st_dev, inode: info.st_ino)) {
                return true
            }
        }
        return false
    }
    #endif

    // MARK: - Control socket

    /// Whether `vphone.sock` belongs to a live VM. Only two answers mean it
    /// does not: no socket there (nothing at the path, or something other than
    /// a socket, judged without following a link), and a socket whose
    /// `connect` fails with ECONNREFUSED or ENOENT, the file a VM that exited
    /// leaves behind. Any other failure counts as live: a VM started under
    /// sudo owns its socket as root with mode 0755, so this user's `connect`
    /// fails with EACCES while the VM runs, and its processes are hidden from
    /// `processesHolding` too.
    private static func controlSocketIsLive(_ url: URL) -> Bool {
        #if os(Windows)
        // vphone-windows: a Unix-domain socket file is a reparse point with
        // the AF_UNIX tag. Winsock sockets cannot be probed through
        // VPhoneUnixSocket here, so one that exists counts as live, the same
        // choice made below for a socket that cannot be probed; anything
        // else at the path is not a socket.
        let path = VPhoneWindowsFiles.win32Path(url.path)
        guard let (parent, leaf) = VPhoneWindowsFiles.splitParent(path),
              let directory = VPhoneWindowsFiles.openRoot(parent).handle,
              let status = VPhoneWindowsFiles.open(leaf, in: directory.raw, WINFS_OPEN_ENTRY).status
        else { return false }
        return status.kind == .reparsePoint(tag: 0x8000_0023) // IO_REPARSE_TAG_AF_UNIX
        #else
        var info = stat()
        guard lstat(url.path, &info) == 0, info.st_mode & S_IFMT == S_IFSOCK else { return false }
        switch VPhoneUnixSocket.connect(to: url.path) {
        case let .success(fd):
            close(fd)
            return true
        case let .failure(.connect(failure)):
            return failure != ECONNREFUSED && failure != ENOENT
        case .failure(.pathTooLong), .failure(.socket):
            // A socket that cannot be probed (a path too long for sun_path, or
            // no descriptor to probe with) is there all the same, and calling
            // it stale would let a clone or revert copy or replace the state
            // files of a running guest, so it counts as live; removing a stale
            // one by hand clears the refusal.
            return true
        }
        #endif
    }
}

// MARK: - Error

public enum VPhoneBundleActivityError: Error, Equatable {
    /// The machine's state files are held open by `holders`, or its control
    /// socket is live (then `holders` may be empty).
    case running(name: String, holders: [VPhoneProcessHolder])

    /// `running` with each process's executable looked up now.
    public static func running(name: String, pids: [pid_t]) -> VPhoneBundleActivityError {
        .running(name: name, holders: pids.map { VPhoneProcessHolder(pid: $0) })
    }
}

extension VPhoneBundleActivityError: CustomStringConvertible, LocalizedError {
    public var description: String {
        switch self {
        case let .running(name, holders):
            let (machine, others) = VPhoneProcessHolder.classify(holders)
            guard machine.isEmpty, !others.isEmpty else {
                let who = holders.isEmpty ? "" : " (process \(VPhoneProcessHolder.describe(machine + others)))"
                return "VM '\(name)' is running\(who). Stop it, then try again."
            }
            // No VM process holds the files: say who does, so a backup tool
            // or Launchpad's disk meter is not taken for a running VM.
            return "VM '\(name)' is in use: its disk or state files are open in process "
                + "\(VPhoneProcessHolder.describe(others)), which does not run it. "
                + "Try again once that process closes them."
        }
    }

    public var errorDescription: String? {
        description
    }
}
