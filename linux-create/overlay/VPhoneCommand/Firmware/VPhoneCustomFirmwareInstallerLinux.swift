#if os(Linux) || os(Windows)
// vphone-windows: this path compiles on Windows too, where the guest volumes
// are SFTP roots instead of sshfs mounts (VPhoneCustomFirmwareInstallerWindows.swift).
import ArgumentParser
import CoreFoundation
import Foundation
#if os(Linux)
import Glibc
#endif
import FirmwarePatcher
import VPhoneArchiveKit
import VPhoneCoreKit
import VPhonePatchKit
import VPhoneSign

// vphone-linux: the host installer path for a VM booted into the SSH ramdisk.
//
// The macOS installer clones Disk.img, attaches it with diskutil and mounts the
// guest volumes with mount_apfs.  On Linux the sealed System cannot be mounted
// read-write on the host, so the ramdisk guest mounts the target volumes under
// /mnt1 (System), /mnt7 (xART) and /mnt6 (Preboot) and the host reaches them
// over sshfs.  The sshfs wrapper in tools/ runs sftp-server as a command
// because the SSHRD dropbear has no sftp subsystem.
//
// Everything below reuses the guest-half functions of the macOS path; only the
// volume plumbing and the host-only cryptex/AEA/sign steps still need their
// Linux replacements (they call the macOS tools today).
/// The vphone-linux checkout: $VPHONE_LINUX_ROOT, or the first directory above
/// this binary (it lives in linux-create/.build/...) that holds run-vphone.sh.
/// vphone-windows: the binary is built outside the checkout (build/swiftpm in
/// the workspace), so a `vphone-linux` child holding run-vphone.sh counts too.
func vphoneLinuxRoot() -> String {
    if let root = ProcessInfo.processInfo.environment["VPHONE_LINUX_ROOT"], !root.isEmpty {
        return root
    }
    var dir = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
        .deletingLastPathComponent()
    while dir.path != "/" {
        if FileManager.default.fileExists(atPath: dir.appendingPathComponent("run-vphone.sh").path) {
            return dir.path
        }
        #if os(Windows)
        let child = dir.appendingPathComponent("vphone-linux")
        if FileManager.default.fileExists(atPath: child.appendingPathComponent("run-vphone.sh").path) {
            return child.path
        }
        #endif
        let parent = dir.deletingLastPathComponent()
        #if os(Windows)
        // A drive root ("D:/") is its own parent, and is never "/".
        if parent.standardizedFileURL.path == dir.standardizedFileURL.path { break }
        #endif
        dir = parent
    }
    return FileManager.default.currentDirectoryPath
}

/// rcodesign: $VPHONE_RCODESIGN, then PATH, then ~/.cargo/bin of the user who ran
/// sudo (cargo installs it there), then root's. vphone-windows: then the
/// workspace build, toolchain/rcodesign/bin (`cargo install apple-codesign
/// --version 0.29.0 --locked --root toolchain/rcodesign`).
func rcodesignPath() -> String {
    let env = ProcessInfo.processInfo.environment
    var candidates = [env["VPHONE_RCODESIGN"]].compactMap { $0 }
    #if os(Windows)
    for dir in (env["Path"] ?? env["PATH"] ?? "").split(separator: ";") {
        candidates.append("\(dir)\\rcodesign.exe")
    }
    if let profile = env["USERPROFILE"] { candidates.append(profile + "\\.cargo\\bin\\rcodesign.exe") }
    candidates.append(URL(fileURLWithPath: vphoneLinuxRoot()).deletingLastPathComponent()
        .appendingPathComponent("toolchain/rcodesign/bin/rcodesign.exe").path)
    #else
    for dir in (env["PATH"] ?? "").split(separator: ":") {
        candidates.append("\(dir)/rcodesign")
    }
    if let user = env["SUDO_USER"], let pw = getpwnam(user), let home = pw.pointee.pw_dir {
        candidates.append(String(cString: home) + "/.cargo/bin/rcodesign")
    }
    if let home = env["HOME"] { candidates.append(home + "/.cargo/bin/rcodesign") }
    #endif
    return candidates.first { FileManager.default.isExecutableFile(atPath: $0) } ?? "rcodesign"
}

struct VPhoneLinuxGuestConnection {
    let ecid: String
    let system: String
    let xart: String
    let preboot: String

    init(bundleConfiguration: Data, environment: [String: String]) throws {
        guard let config = try PropertyListSerialization.propertyList(
            from: bundleConfiguration, format: nil) as? [String: Any],
            let identifier = config["machineIdentifier"] as? Data,
            let identity = try PropertyListSerialization.propertyList(
                from: identifier, format: nil) as? [String: Any],
            let number = identity["ECID"] as? NSNumber,
            CoreFoundation.CFGetTypeID(number) != CoreFoundation.CFBooleanGetTypeID(),
            let selected = UInt64(number.stringValue), selected != 0
        else {
            throw ValidationError("The selected VM's config.plist has no valid machine ECID; refusing to connect to an unbound CFW target.")
        }
        if let override = environment["VPHONE_ECID"] {
            let digits = override.lowercased().hasPrefix("0x") ? String(override.dropFirst(2)) : override
            guard (1...16).contains(digits.count),
                digits.utf8.allSatisfy({ (48...57).contains($0) || (65...70).contains($0) || (97...102).contains($0) }),
                let value = UInt64(digits, radix: 16), value == selected
            else {
                throw ValidationError("VPHONE_ECID must match the selected VM's machine ECID; refusing a conflicting CFW target.")
            }
        }
        ecid = String(format: "%016llX", selected)
        func path(_ key: String, fallback: String) throws -> String {
            let value = environment[key] ?? fallback
            guard value.hasPrefix("/"), !value.utf8.contains(0) else {
                throw ValidationError("\(key) must be an absolute guest path without NUL bytes.")
            }
            return value
        }
        system = try path("VPHONE_GUEST_SYSTEM", fallback: "/mnt1")
        xart = try path("VPHONE_GUEST_XART", fallback: "/mnt7")
        preboot = try path("VPHONE_GUEST_PREBOOT", fallback: "/mnt6")
    }

    func environment(_ inherited: [String: String], askpass: String) -> [String: String] {
        var result = inherited
        result["VPHONE_ECID"] = ecid
        result["SSH_ASKPASS"] = askpass
        result["VPHONE_SSH_ASKPASS"] = askpass
        result["SSH_ASKPASS_REQUIRE"] = "force"
        result["DISPLAY"] = ":0"
        return result
    }

    static func mountArguments(
        hostPath: String, guestPath: String, connector: String,
        executable: String = "/usr/bin/sshfs"
    ) -> [String] {
        // Keep the launch behavior, but never parse caller paths as shell code.
        let script = #"printf 'alpine\n' | "$1" -f "$2" "$3" -o ssh_command=/usr/bin/ssh -o sftp_server=/usr/libexec/sftp-server -o "$4" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o PreferredAuthentications=password -o NumberOfPasswordPrompts=1 -o reconnect -o ServerAliveInterval=15 -o password_stdin &"#
        // SSHFS 3.7.3 does not unescape ssh_command paths. Use its native SFTP
        // server option instead; only ProxyCommand needs the checkout path.
        let quoted = connector.replacingOccurrences(of: "%", with: "%%")
            .replacingOccurrences(of: "'", with: "'\\''")
        let proxy = "ProxyCommand=/usr/bin/python3 '\(quoted)' proxy 22"
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: ",", with: "\\,")
        return ["-c", script, "vphone-sshfs", executable,
                "root@vphone:\(guestPath)", hostPath, proxy]
    }
}

/// The root of a guest volume this run reached under the work folder's `name`:
/// the sshfs mount there on Linux, the SFTP root registered for it on Windows.
extension VPhoneCustomFirmwareInstaller {
    func guestVolumeRoot(_ name: String, in work: WorkDirectory) throws -> VPhoneConfinedDirectory {
        #if os(Windows)
        _ = work
        return try windowsGuest.root(name)
        #else
        return try work.directory.mountedVolume(name)
        #endif
    }
}

extension VPhoneCustomFirmwareInstaller {
    func synchronizeLinuxGuest(_ environment: [String: String]) throws {
        let result = try VPhoneProcessRunner.runCapturing(
            URL(fileURLWithPath: vphoneLinuxRoot() + "/tools/ssh-ramdisk.sh"), ["sync"], env: environment)
        guard result.succeeded else {
            throw ValidationError("Selected guest sync failed (\(result.exitCode)): \(result.stderr)")
        }
    }

    func recoverLinuxCache(allowLegacyJournal: Bool) throws {
        guard geteuid() == 0 else { throw ValidationError("Cache recovery needs root. Run this command with sudo.") }
        let bundleDirectory = try pinBundle(owner: VPhoneInvokingUser.current?.uid)
        let device = configuredGuestDevice(in: bundleDirectory) ?? guestDevice(of: nil)
        guard !device.hasPlainArm64Userland else {
            throw ValidationError("Linux cache-only recovery cannot restore tvOS's standalone dyld/cache pair. Keep the boot fence and recover both components together.")
        }
        let env = ProcessInfo.processInfo.environment
        let connection = try VPhoneLinuxGuestConnection(
            bundleConfiguration: bundleDirectory.readData("config.plist"), environment: env)
        try VPhoneStagedDyldCache.PendingPublication.validateRecoveryTarget(
            bundleDirectory: bundleDirectory, guestECID: connection.ecid, allowLegacy: allowLegacyJournal)
        var work = try makeWorkDirectory()
        let askpass = work.file("ssh-askpass.sh")
        try work.directory.writeFile("ssh-askpass.sh", contents: Data("#!/bin/sh\necho alpine\n".utf8), mode: 0o700)
        let environment = connection.environment(env, askpass: askpass.path)
        let system = work.file("system")
        _ = try work.directory.directory("system", create: true, mode: 0o700)
        defer { _ = try? tool("/usr/bin/fusermount3", ["-u", system.path], quiet: true) }
        try mountRemote(system, guestPath: connection.system, environment: environment)
        let systemRoot = try work.directory.mountedVolume("system")
        let relative = device.dyldSharedCacheDirectory
        let stage = try VPhoneStagedDyldCache.recover(
            bundleDirectory: bundleDirectory, source: systemRoot.directory(relative), guestECID: connection.ecid,
            allowLegacyJournal: allowLegacyJournal, synchronizeGuest: {
                try synchronizeLinuxGuest(environment)
            })
        print("[+] Cache rollback and guest sync completed. The interrupted CFW install still needs to be rerun.")
        let stageURL = URL(fileURLWithPath: try stage.path, isDirectory: true)
        let oldURL = stageURL.deletingLastPathComponent()
        guard stageURL.lastPathComponent == "dyld-stage", oldURL.lastPathComponent.hasPrefix("vphone-cfw."),
              oldURL.path != work.url.path else {
            throw ValidationError("Cache recovered. Retained recovery artifacts at \(stageURL.path); their work-folder name was not recognized.")
        }
        let oldDirectory = try VPhoneConfinedDirectory.pin(absolutePath: oldURL.path, requireOwner: 0)
        let oldParent = try VPhoneConfinedDirectory.pin(absolutePath: oldURL.deletingLastPathComponent().path, requireOwner: 0)
        let oldWork = WorkDirectory(name: oldURL.lastPathComponent, url: oldURL, directory: oldDirectory, parent: oldParent)
        try removeWorkDirectory(oldWork)
        print("[+] Removed the recovered host stage")
    }

    func runLinuxGuest(
        bundleDirectory: VPhoneConfinedDirectory,
        bundlePath: String,
        restore: VPhoneConfinedDirectory?,
        plan: VPhoneVirtualMachinePatchPlan?,
        receipt: VPhoneVirtualMachinePatchReceipt?,
        receiptGuest: Set<String>?,
        priorFallback: Set<String>,
        receiptKernel: Set<String>?,
        invokingUser: VPhoneInvokingUser?,
        callerUID: uid_t?,
    ) throws {
        _ = receipt
        let device = configuredGuestDevice(in: bundleDirectory) ?? guestDevice(of: restore)
        guard !device.hasPlainArm64Userland else {
            throw ValidationError("Linux tvOS CFW is blocked until standalone dyld and its cache share a recoverable transaction. No guest volumes were mounted or changed.")
        }
        let env = ProcessInfo.processInfo.environment
        let connection = try VPhoneLinuxGuestConnection(
            bundleConfiguration: bundleDirectory.readData("config.plist"), environment: env)
        // Refuse an unresolved earlier publication before creating a new work
        // folder, mounting, copying, or invoking any patcher.
        let pending = try VPhoneStagedDyldCache.PendingPublication(bundleDirectory: bundleDirectory, guestECID: connection.ecid)
        var work = try makeWorkDirectory()
        work.pendingDyldPublication = pending
        let completion = VPhoneStagedDyldCache.Completion()
        defer {
            if completion.shouldRemoveWork(pending: pending) {
                try? removeWorkDirectory(work)
            } else {
                fputs("CFW stopped before boot. Retained local cache recovery stage: \(work.file("dyld-stage").path)\n", stderr)
            }
        }
#if os(Windows)
        // vphone-windows: one SFTP session through ssh.exe and the usbmux
        // proxy carries all three volumes; it ends before the work folder goes.
        defer { windowsGuest.closeAll() }
        try openWindowsGuestVolumes(connection: connection, bundlePath: bundlePath, work: work, environment: env)
        #else
        let askpass = work.file("ssh-askpass.sh")
        try work.directory.writeFile(
            "ssh-askpass.sh", contents: Data("#!/bin/sh\necho alpine\n".utf8), mode: 0o700)
        let mountEnvironment = connection.environment(env, askpass: askpass.path)
        work.linuxGuestEnvironment = mountEnvironment

        let system = work.file("system")
        let xart = work.file("xart")
        let preboot = work.file("preboot")
        _ = try work.directory.directory("system", create: true, mode: 0o700)
        _ = try work.directory.directory("xart", create: true, mode: 0o700)
        _ = try work.directory.directory("preboot", create: true, mode: 0o700)
        // Register the unmounts before mounting anything: if the second or third
        // mount throws, a defer declared afterwards would never run and would
        // leave root-owned sshfs mounts behind for the next attempt.
        defer {
            // Unconditional: fusermount3 fails harmlessly when the path is not a
            // mountpoint, and stat() on a dead FUSE mount would block.
            for path in [preboot.path, xart.path, system.path] {
                _ = try? tool("/usr/bin/fusermount3", ["-u", path], quiet: true)
            }
        }
        // Where the ramdisk mounted each volume. The guest's mount_filesystems mounts by
        // role (System /mnt1, Preboot /mnt6, xART /mnt7 on the 2026-10-24 OpenAVB restore),
        // and the device numbers differ between restores, so they can be overridden.
        try mountRemote(system, guestPath: connection.system, environment: mountEnvironment)
        try mountRemote(xart, guestPath: connection.xart, environment: mountEnvironment)
        try mountRemote(preboot, guestPath: connection.preboot, environment: mountEnvironment)
        #endif

        print("[*] opening mounted volumes")
        let systemRoot = try guestVolumeRoot("system", in: work)
        print("[+] system volume open")
        let xartRoot = try guestVolumeRoot("xart", in: work)
        print("[+] xart volume open")
        let wasInstalled = try systemRoot.exists("System/Library/xpc/launchd.plist.bak")
        print("[*] wasInstalled=\(wasInstalled), mode=\(mode)")
        let priorGuest = VPhoneStagedDyldCache.priorGuestPatches(
            wasInstalled: wasInstalled, receipt: receiptGuest, priorFallback: priorFallback,
        )
        var liveGuest = Set<String>()
        // Filled by applyGuestPatches too (patches the guest has nothing for).
        var notApplicableGuest = Set<String>()
        switch mode {
        case .kernelUpdate:
            return
        case .full:
            guard let restore else {
                throw ValidationError("A full CFW install needs a prepared restore tree.")
            }
            liveGuest = try applyGuestPatches(
                guestDevice: device,
                system: systemRoot,
                xart: xartRoot,
                restore: restore,
                work: work,
                owner: callerUID,
                otaUserland: nil,
                homePodDisplay: nil,
                plan: plan,
                priorGuest: priorGuest,
                notApplicable: &notApplicableGuest,
                kernelPatches: receiptKernel,
                environmentOnly: false,
                freshDyldSeed: !wasInstalled && receiptGuest == nil && priorGuest.isEmpty,
            )
        case .environmentOnly:
            guard wasInstalled else {
                throw ValidationError(
                    "This VM has no CFW install to update. Run `vphone-cli cfw install` first.",
                )
            }
            // xART too: the SSH ramdisk step gave the gigalocker the UUID name its own seputil
            // asks for, and the installed system's seputil looks for AA.gl again.
            liveGuest = try applyGuestPatches(
                guestDevice: device,
                system: systemRoot,
                xart: xartRoot,
                restore: nil,
                work: work,
                owner: nil,
                otaUserland: nil,
                homePodDisplay: nil,
                plan: plan,
                priorGuest: priorGuest,
                notApplicable: &notApplicableGuest,
                kernelPatches: receiptKernel,
                environmentOnly: true,
            )
        }

        let buildVersion = plan?.parameters[FirmwareGuestSystemPatchSet.buildVersionParameter]
        let boardDeviceTree = try stageBoardDeviceTree(
            in: bundleDirectory,
            work: work,
            device: device,
        )
        liveGuest.formUnion(try patchPreboot(
            volumes: [
                ["DeviceIdentifier": "disk1s1", "Roles": ["System"]],
                ["DeviceIdentifier": "disk1s5", "Roles": ["Preboot"]],
                ["DeviceIdentifier": "disk1s4", "Roles": ["xART"]],
            ],
            work: work,
            plan: plan,
            priorGuest: priorGuest,
            guestDevice: device,
            includeIdentity: mode == .full
                || plan?.isEnabled(FirmwareGuestIdentityPatchSet.prebootDeviceTreeIdentity) == true,
            buildVersion: buildVersion,
            boardDeviceTree: boardDeviceTree,
        ))

        if !device.presentsBoard {
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.prebootBoardAudio)
        }
        // As the macOS path's list (VPhoneCustomFirmwareInstaller.swift).
        if device.family != .iPhone {
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.prebootIPhoneProduct)
        }
        if device.family != .homePod {
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.homePodAudioProduct)
        }
        if !Self.isFoldable(device) {
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.prebootFoldableVMSubtype)
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.prebootFoldableProductId)
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.prebootFoldableDisplays)
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.hinge)
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.foldGuard)
        }
        if Self.isFoldable(device) {
            // The display-node strip leaves a foldable's panels.
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.prebootDisplayNodes)
        }
        if !device.usesTVOS {
            notApplicableGuest.insert(FirmwareGuestSystemPatchSet.tvTPRO)
        }
        if buildVersion?.isEmpty ?? true {
            notApplicableGuest.insert("system-systemversion-cfw-build_version")
        }
        notApplicableGuest.subtract(liveGuest)

        // As the macOS path: a serial-only research selection can leave vphoned
        // off, and its host copy exists only after installVphoned staged it.
        if try work.directory.isRegularFile("vphoned") {
            try installSignedDaemonCopy(
                in: bundleDirectory,
                work: work,
                owner: invokingUser.map { ($0.uid, $0.gid) },
            )
        }
        try completion.recordReceipt(in: bundleDirectory, pending: pending, synchronizeGuest: {
            try synchronizeLinuxGuest(mountEnvironment)
        }) {
            try writeGuestReceipt(
                live: liveGuest,
                notApplicable: notApplicableGuest,
                in: bundleDirectory,
                owner: invokingUser.map { ($0.uid, $0.gid) },
            )
        }
        print("[+] Linux guest install complete")
    }

    /// Mount a guest path over sshfs with an absolute SFTP server command,
    /// since the SSH ramdisk's dropbear has no SFTP subsystem.
    ///
    /// sshfs -f stays in the foreground, so Process.run() returns without
    /// waiting; poll mountinfo for the kernel to publish the mount.  (Waiting
    /// on sshfs itself deadlocks: its daemon child never exits.)
    ///
    /// The guest is emulated and its dropbear is single-connection slow, so a
    /// mount that takes 0.1 s on localhost can take tens of seconds here.  We
    /// deliberately do *not* kill the wrapper on timeout: a late mount is still
    /// usable, and killing the shell orphans sshfs in a busy FUSE state.
    #if os(Linux)
    private func mountRemote(_ hostPath: URL, guestPath: String, environment: [String: String]) throws {
        // Launch through a shell, backgrounded, like the manual command that
        // does mount. Direct Process execution of sshfs has not mounted here.
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/sh")
        process.arguments = VPhoneLinuxGuestConnection.mountArguments(
            hostPath: hostPath.path, guestPath: guestPath,
            connector: "\(vphoneLinuxRoot())/tools/usbmux-connect.py")
        process.environment = environment
        // Inherit stderr: piping it from a daemonizing sshfs can block forever.
        print("[*] sshfs \(guestPath) -> \(hostPath.path)")
        try process.run()
        let start = Date()
        var announced = 0
        var attempts = 0
        while attempts < 600 {
            if Self.isMounted(hostPath.path) {
                let elapsed = Date().timeIntervalSince(start)
                print(String(format: "[+] mounted %@ after %.1fs", hostPath.path, elapsed))
                return
            }
            // Keep the user informed during the slow first mount (build/patches
            // otherwise look hung for up to a minute).
            if attempts > 0, attempts % 50 == 0, announced < 10 {
                announced += 1
                print(String(format: "[.] still waiting for %@ -> %@ (%.0fs)", guestPath, hostPath.path, Date().timeIntervalSince(start)))
            }
            usleep(100_000)
            attempts += 1
        }
        let table = (try? String(contentsOfFile: "/proc/self/mountinfo", encoding: .utf8)) ?? ""
        let matches = table.split(separator: "\n").filter { $0.contains(hostPath.path) }
        print("[!] mountinfo rows for \(hostPath.path): \(matches)")
        throw ValidationError("""
            sshfs did not mount \(guestPath) within 60s. Check the guest with \
            `tools/ssh-ramdisk.sh 'ls /mnt1 | head'` and look for stray mounts \
            (`findmnt -l | grep vphone-cfw`).
            """)
    }

    /// Two independent checks.  The mountinfo row is what the installer started
    /// with, but parsing that procfs table has proved unreliable here (it is
    /// re-read while it grows and it did not report a mount that `findmnt` showed
    /// from another shell).  `st_dev` always reflects the kernel's mount tree: a
    /// mountpoint's inode lives on the mounted filesystem, not on its parent's.
    private static func isMounted(_ path: String) -> Bool {
        if let table = try? String(contentsOfFile: "/proc/self/mountinfo", encoding: .utf8),
           table.split(separator: "\n").contains(where: { line in
               line.split(separator: " ").dropFirst(4).first.map(String.init) == path
           }) {
            return true
        }
        var mounted = stat()
        guard stat(path, &mounted) == 0 else { return false }
        var parent = stat()
        let parentPath = (path as NSString).deletingLastPathComponent
        guard stat(parentPath, &parent) == 0 else { return false }
        return mounted.st_dev != parent.st_dev
    }
    #endif
}
#endif
