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
