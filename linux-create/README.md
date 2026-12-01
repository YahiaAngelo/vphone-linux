# linux-create

vphone-cli's firmware tooling (`fw prepare`, `fw patch`, `restore`, `cfw install`, `sign`, ...) built
for Linux, so the VM can be created with no Mac. The steps are in
[docs/CREATE-ON-LINUX.md](../docs/CREATE-ON-LINUX.md).

`sync-sources.sh` populates `Sources/` from a vphone-cli checkout (`VPHONE_CLI`, default
`../vphone-cli`; tested with tag `2.17.1`) without changing the checkout. It uses symlinks on
Linux and copies on MSYS2, where symlinks can require Windows privileges. It omits the files
listed in `excludes/` and applies:

- `Shims/`: Linux stand-ins for Apple modules (Darwin, CryptoKit, Compression, MachO,
  AppleArchive, CommonCrypto, ...);
- `overlay/`: whole-file replacements and Linux-only files (the Linux `cfw install` path, the restore
  bridge, URLSession workarounds, `fw snapshot-flip`);
- `edits/`: one-line sed edits, one `path<TAB>expression` per line.
- `Vendor/Img4tool/`: libimg4-spm 0.1.1 (the version vphone-cli pins) adapted for Linux; see its README.

```sh
./build.sh                 # clone vphone-cli, install Swift if missing, sync-sources, build Release
./vphone-cli fw prepare …  # run the built Release tool; sudo ./vphone-cli … for root steps
# the binary: .build/out/out/Products/Release-linux-$(uname -m)/vphone-cli
```

`build.sh` uses the Swift version in `.swift-version` (6.4.1). If it's missing, the script installs it
with swiftly (Arch and other unsupported distros use swiftly's `ubi9` platform) and runs it by its full
path, so you don't need to source swiftly's `env.sh` and its `clang`/`lld` stay off your PATH. Extra
arguments go to `swift build`; use `./build.sh -c debug` to build the Debug product explicitly.
`VPHONE_CLI=DIR` builds against an existing vphone-cli checkout. The wrapper prefers Release and
warns before using an existing Debug product when Release is absent. It does not build or install
Swift during an invocation. If neither product exists, run `./build.sh --configuration release`.
To run Debug when both products exist, use its `.build/out/out/Products/Debug-linux-$(uname -m)/vphone-cli` path.

On Windows, MSYS2 can generate the sources for native SwiftPM. The `VPhonePatchKit`
target uses bundled patch definitions rather than loading external macOS bundles. When using a
portable Windows SDK and MSVC, pass their include directories after Clang's intrinsic headers
(`-Xcc -idirafter -Xcc DIR` for each directory). `vphone-cli` builds natively; see below for what
its restore and `cfw` commands do on Windows.

For the native compression dependencies, run `toolchain/stage-swift-codecs.py` with the portable
Python from the workspace root. It builds LZFSE for the MSVC ABI and stages the CLANG64 zlib and
liblzma import libraries and DLLs. `toolchain/run-swift.py swift-build` supplies the needed SDK and
codec include paths; use the same launcher for the executable's private runtime DLL path.

On Windows, `MachOKit` comes from a local fork at `../../vendor/MachOKit` (MachOKit 0.55.0,
`f0c6565`, plus one commit of Windows support on its `vphone-windows` branch). Resolving it rewrites
`Package.resolved` without the remote `machokit` pin; do not commit that change. `VPhoneSign`
replaces a signed file through a handle on its folder (WinSys), so it also replaces read-only
files. `windows-machosign-probe` is a Windows-only target for `tests/test_windows_machosign.py`. Set
`VPHONE_WINDOWS_MACHOSIGN_PROBE` to the built executable and `VPHONE_WINDOWS_MACHO_SAMPLE` to a
signed arm64 Mach-O. The test checks MachOKit's load commands and CodeDirectory page hashes. It
then ad hoc signs copies in a temporary folder in ldid and Apple styles and checks them the same way.

`bash ./build-ipsw-extract-windows.sh OUTPUT_DIRECTORY` builds `windows-ipsw-extract.exe`
against CLANG64 libarchive. With the CLANG64 DLL directory on `PATH`, run
`windows-ipsw-extract.exe IPSW ABSOLUTE-PARENT DESTINATION-NAME` to unpack a local IPSW.
It refuses links, unsafe member names, and existing destination trees. It publishes a new tree
only after extraction succeeds. An error after staging starts leaves a named, unpublished
`.vphone-ipsw-*` directory for inspection. This step does not merge or patch the firmware.

For the native recovery transport, run `bash ./sync-sources.sh` and
`bash ./build-recovery-windows.sh OUTPUT_DIRECTORY` in MSYS2 CLANG64 with
`libimobiledevice-glue-1.0` installed. This builds `irecovery.dll` and its import
library. Set `VPHONE_USBIP_PORT` to the loopback `vusb-usbip.py` export port.
This build of libirecovery never enumerates physical USB devices; it verifies
a requested ECID against the selected VM. The integration probe in
`tests/windows-recovery-probe.c` exercises DFU attach, descriptor reads, and detach.

`bash ./build-restore-windows.sh OUTPUT_DIRECTORY RECOVERY_DIRECTORY` builds the
standalone `idevicerestore.exe` against that recovery DLL. Supply libimobiledevice
1.4.0 or newer, libtatsu, libzip, OpenSSL, curl, and the compression libraries
through the CLANG64 environment. Put the recovery and dependency DLL directories
on `PATH` before invoking it. See [Windows host bring-up](../docs/TOOLS.md#windows-host-bring-up)
for the separate loopback usbmuxd adapter used when the guest reaches RestoreOS.

On Windows, `vphone-cli` has no in-process restore engine (no `VPhoneRestore`, `MobileRestoreCore`
or `MobileRecoveryCore`). `restore` runs that standalone `idevicerestore.exe` with the options the
in-process bridge sets: `--ecid 0x<ECID>`, `--udid`, `--erase`, `--no-restore` for
`--boot-ramdisk`, `--shsh` for `--get-shsh`, `--debug` from `-vv`, then `--no-input
--cache-path <bundle> --logfile=NONE <iPhone*_Restore>`, with the bundle as working directory.
`VPHONE_IDEVICERESTORE` names the executable (default: `idevicerestore.exe` beside
`vphone-cli.exe`), `VPHONE_IDEVICERESTORE_PATH` lists `;`-separated DLL directories to put in
front of its `PATH`, and `VPHONE_RESTORE_DRY_RUN=1` prints the command line without running it.
The child inherits `VPHONE_RESTORE_TIMEOUT_SCALE`, `VPHONE_RESTORE_BOOT_ARGS_EXTRA`,
`VPHONE_USBIP_PORT` and `USBMUXD_SOCKET_ADDRESS`. `restore --offline` and `recovery-probe` are
refused: the standalone engine cannot restore from a saved full TSS response, and has no probe
mode. A Windows process is never root, so `fw patch` takes the non-root path. `cfw install`
runs as the user against the booted SSH ramdisk over SFTP (`VPHONE_WINDOWS_RUN` or
`VPHONE_MUX_ADDRESS`), with cryptex images served by `apfs-sftp-server`; `cfw update-kernel` is refused.
Over SFTP every request costs a guest round trip, so a tree copy with a remote side works on
`VPHONE_SFTP_TREE_COPIES` entries at once (default 32) and pipelines each file's requests
(the destination's FSETSTATs and CLOSE travel with its last WRITEs). Modes, owners and links come
out as with one entry at a time in name order; after a failure, copies already under way finish,
none start, and the first failure in name order is reported. The guest's dropbear and sftp-server
each serve one connection on one processor, so tree copies into the guest also spread over
`VPHONE_SFTP_SESSIONS` ssh connections (default 4, opened one at a time when a copy first needs
them; if the guest refuses one, the install says so and continues on those already open).
The `cfw patch-dsc-*` verbs patch a local mirror of the guest's dyld cache folder, pulled over those
connections. When the same run copied the OS cryptex into the guest, the mirror takes each cache
file from the still-served image instead, if the image's file has the guest file's name and size and
sampled 64 KiB blocks (first, last and six spread between) read the same on both sides; otherwise
that file is pulled from the guest. A same-size difference only between the samples goes unseen:
the seed is offered only for the tree the run itself just copied from it.
`windows-sftp-probe SFTP-SERVER MSYS-USR-BIN SCRATCH` checks the SFTP backend against MSYS2's
`sftp-server.exe`, session pools and seeded fetches included; `windows-sftp-probe bench …` (usage in
`tests/windows-sftp-probe/Bench.swift`) times `copyTree` from `apfs-sftp-server` and from a generated
local tree into a pool of such servers, each behind `tests/windows-sftp-latency-relay.py`, which adds
a fixed latency each way and can model a server that handles one request at a time, verifies
contents, links, modes and owners, and times fetching the copied image files back with and without
the image as seed.

`VPHONE_CLI_REPO` selects the source repository and `VPHONE_CLI_REF` selects its tag, branch or full
commit. They default to the upstream repository and `VPHONE_CLI_VERSION` (`2.17.1`).
`VPHONE_CLI_PUBLIC` selects the public guest-resource release independently.

The managed source directory is `../cpu-tree/vphone-cli-$VPHONE_CLI_VERSION`. Changing the repository
or ref does not select a different directory. If that checkout already exists, clone the desired
source into a new directory and use `VPHONE_CLI` instead. From `linux-create/`, replace the example
repository URL and full commit below with your selection:

```sh
git clone --no-checkout 'https://github.com/example/vphone-cli.git' '../vphone-cli-custom' &&
  git -C '../vphone-cli-custom' checkout --detach '0123456789abcdef0123456789abcdef01234567' &&
  VPHONE_CLI='../vphone-cli-custom' ./build.sh
```

Choose a new directory for each repository/ref. The commands stop if cloning or checkout fails, so
an existing source checkout is not changed by a failed clone.

Managed source checkouts must have the selected origin and commit and no local changes. Origin
comparison ignores a trailing `.git` and `/`. A mismatch stops the build and preserves the checkout.
An already fetched full commit or a locally resolved tag can be rebuilt without contacting its remote.
Fetching a missing ref does not make an existing full clone shallow.

`VPHONE_CLI=DIR` instead uses that existing source directory as supplied, including a fork or local
edits. Setup and `build.sh` skip repository, ref and cleanliness checks for this explicit override.
Neither mode resets an existing checkout or replaces its files.

Re-run `build.sh` after changing anything in `overlay/`, `edits/` or `excludes/`, or after moving
the vphone-cli checkout to another tag.

Patch-set manifests come from that selected CLI checkout. The sync edits expose their original
values, and `FirmwareLinuxDisplayPatchSets.swift` adds the Linux secondary-display declarations
and repair mapping. This keeps new upstream catalog references and manifest members together
without replacing the selected CLI's declarations with an older copy.

Linux CFW connections use the selected bundle's `config.plist` machine identifier to set
`VPHONE_ECID` for each SSHFS connection. A missing identity or a conflicting `VPHONE_ECID`
override is refused before any volume is mounted. This requires the connector's strict ECID
selection: it must reject an absent or ambiguous match rather than try another attached device.
`VPHONE_GUEST_SYSTEM`, `VPHONE_GUEST_XART`, and `VPHONE_GUEST_PREBOOT` select absolute guest
mount paths, passed as literal arguments. Askpass helpers are private to each run.

## Cache publication and recovery

This transaction covers iOS and iPadOS cache families. Linux tvOS CFW stops before mounting or changing guest volumes: its standalone `usr/lib/dyld` and cached dyld form a boot-critical pair, and both need one recoverable transaction. Cache-only rollback also refuses plain-arm64 tvOS targets. This does not affect kernel-only updates.

Reserve four times the total size of the selected cache family and its existing undo files plus 1 GiB on the `--work-parent` filesystem. An optional pristine seed needs five times the family size plus 1 GiB. The installer checks this budget before copying the OS cryptex into the guest and again before local cache staging. Firmware images and other CFW work need additional space. If only the optional seed does not fit, the installer uses the guest as its staging source.

Before downloading or restoring firmware, `setup/create-vm.sh` checks the filesystem selected by `VPHONE_CFW_WORK_PARENT` (default `/var/tmp`). It refuses 1 GiB or less free and warns below 25 GiB, the planning estimate for a 6 GiB family. This is an early minimum, not the measured cache budget. Smaller families can need less than 25 GiB. Set `VPHONE_CFW_WORK_PARENT=/path/on/a/larger/filesystem` before creation, or pass `--work-parent` to a direct `cfw` command.

Cache publication keeps verified `before/` and `after/` copies in a private host work directory. It creates and synchronizes `.vphone-dsc-pending.json` before the first guest cache write. Ordinary boot refuses any pending entry. Once the complete family is verified and guest `sync` succeeds, the cache journal is cleared. The later CFW patch receipt still requires the rest of the installer to succeed. A pre-write failure removes its scratch directory. A failed publication retains the directory named by its journal.

Publication writes and reads back only changed family members. If patching leaves the complete family unchanged, the verified guest preimages and guest sync allow the installer to continue without creating a journal or writing cache files. Rollback does not rewrite files already matching their original hashes. Complete local staging, layout audits, and guest preimage checks still apply, including on an unchanged run. These checks still need the full scratch budget and can read the whole family over SSHFS.

Retained stages have no permanent storage guarantee. A host tmpfiles policy can remove `/var/tmp` content after 30 days or another configured age. Inspect the host policy with `systemd-tmpfiles --cat-config` and recover promptly. Recovery needs both retained copies. If they expire, keep the boot fence and use a stopped, verified whole-VM snapshot or a fresh restore instead of cache rollback.

To recover an interrupted publication, stop the failed CFW command and repeat [the SSH ramdisk procedure](../docs/CREATE-ON-LINUX.md#4-boot-the-ssh-ramdisk) for the same VM. `tools/dfu-up.sh` can start this repair path while a journal remains. The launcher requires `auto-boot=false` preparation to succeed before permitting that recovery boot. Once the ramdisk has mounted its filesystems:

```sh
sudo linux-create/vphone-cli cfw recover-cache -l vms myphone --work-parent /var/tmp
```

Recovery checks the selected guest ECID against the publisher's journal before contacting the guest, then checks it again before writes. It also verifies the VM and disk identity, the private recovery copies, and the current cache bytes before restoring the original family. Cache files keep their existing inodes. The original undo files (`.vphone-dsc-undo.json` and `.vphone-dsc-undo.words`) are restored, and new undo files are removed. Guest sync must succeed before the boot fence is removed. A failed recovery keeps the journal and can be retried. A changed ECID, replaced disk, symlink, changed copy, or unrelated guest bytes cause recovery to stop without clearing the fence.

Version 2 journals bind the publisher's normalized ECID and immutable recovery plan, and hold a publisher lock while cache writes or recovery run. A complete journal is synchronized before an atomic, exclusive publication, so a torn journal write cannot strand a boot fence. Version 1 journals predate the lock, ECID binding, and plan digest. Before using `--legacy-journal`, confirm that the original command has exited and the selected bundle still contains that command's original guest ECID. The remaining identity, copy, and guest-byte checks still apply. Keep an unresolved journal in place unless a completed fresh restore has made its recovery plan obsolete, as described below.

### After a fresh DFU restore

A completed fresh restore can replace the cache with bytes unrelated to a pending publication. `recover-cache` must refuse those bytes. This case requires an explicit operator decision to archive the obsolete journal:

1. Confirm the fresh DFU restore completed successfully for this exact VM and ECID. Verify the journal is a private, single-link regular file owned by the expected CFW account. Record the canonical bundle path, selected ECID, journal SHA-256, journal device/inode, and its bound bundle/disk identities. An interrupted or unverified restore is not sufficient.
2. Stop the failed installer and all VMs. Verify their helpers have exited, their mounts are gone, and no process has the selected backing files or journal open. Preserve a stopped snapshot of the freshly restored Disk.img, NVRAM, and SEP state.
3. Inspect the journal's exact recovery stage and preserve it for diagnosis. Verify its canonical path, private ownership, and recovery-plan digest before archiving it outside any expiring temporary directory. Do not use an unchecked journal path in a removal command.
4. Archive only this VM's obsolete journal, retaining its bytes and identity. For the example VM below, run the following only after the checks above:

   ```sh
   VM=$(realpath -- vms/myphone)
   archive="$VM/.vphone-dsc-pending.re-restored-$(date -u +%Y%m%dT%H%M%SZ).json"
   sudo mv -T --no-clobber -- "$VM/.vphone-dsc-pending.json" "$archive"
   ```

5. Verify the archived journal has the recorded SHA-256 and device/inode, and the active `.vphone-dsc-pending.json` path is absent. If any check fails, stop. Rerun CFW against the freshly restored VM. Its cache audit and any new publication must succeed before ordinary boot. The archived recovery plan must never be applied to the new restore.

Recovery restores only the cache transaction. Rerun the interrupted `cfw install` or `cfw update-environment` command before treating the CFW installation as complete. Neither rollback nor cache publication writes a successful whole-installer receipt.

To run the cache suite without the restore stack's native dependencies:

```sh
cd linux-create
VPHONE_CLI=/path/to/vphone-cli ./sync-sources.sh
./test-staged-cache.sh
```

The harness compiles the production confinement, audit, publication, and recovery files with the existing cache suite. It uses Swift 6.4.1 and the same Crypto shim as the full package. It covers injected write, sync, ownership, and recovery failures; it does not boot a guest. The full `swift test --filter VPhoneStagedDyldCacheTests` also compiles the CLI integration and requires the native dependency prefix from `build.sh`.

## Guest-free transport checks

Guest-free transport checks need Swift 6.4.1, Python 3.12 or later with `uv`, OpenSSH,
and the FUSE 3 userspace library:

```sh
uv run linux-create/tests/test_guest_connection.py  # SWIFTC may select a compiler by absolute path
uv run linux-create/tests/test_ssh_wrappers.py
```

These checks compile the installer's connection helper and run the wrappers against local
stubs. The copied SSHFS wrapper substitutes only its absolute SSH executable with an owned
stub; the production wrapper keeps `/usr/bin/ssh`. The connection check also passes a literal
connector path through the real FUSE option parser and OpenSSH to a local stub that exits
without network or USB access. These checks do not create mounts or verify a guest installation.

Native restore-TXM admission uses the shared signature-classification and missing-profile matchers
of the pinned CLI (`2.17.1`). The extra TXM site follows the restore kernel's resolved AMFI
trust-cache policy; disabled profile waivers remain disabled, and incomplete native admission is
refused before writing. The CLI's opt-in `txm-exp-precheck_admission` patch is for the guest's TXM:
the restore-TXM helper does not apply it. iOS 18 restore-TXM and native validation are still pending.

The release-TXM regression uses a private, pristine `txm.iphoneos.release.im4p` from TXM
`187.100.3`. Only its identity metadata is tracked. With Swift 6.4.1 and synchronized sources:

```sh
VPHONE_RESTORE_TXM_187_100_3=/private/firmware/txm.iphoneos.release.im4p \
  swift test --package-path linux-create --filter RestoreTXMTests
```

The fixture checks are skipped when the variable is unset. They exercise the actual Swift
patcher and container writer on private copies, including refusal without writes for changed
cache/classifier/profile or incomplete selector-24 sites. SSH ramdisk boot, normal guest boot, and
touchscreen input remain separate native checks.

Unsupported restore-TXM layouts fail before writing. The error includes the embedded
`TrustedExecutionMonitor` build label when available, or `unknown build`, and the original
matcher failure. A different build label does not bypass the native-layout checks.
