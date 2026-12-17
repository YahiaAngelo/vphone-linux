# linux-kcbuild: link iOS 18 kernelcaches on Linux

iOS 18 pairings are *kernel-first*: vphone-cli mixes the cloudOS kernel with the iPhone's kexts and
links the boot kernel collection with `kmutil create`. kmutil is macOS-only, so until now these
pairings needed a Mac (`VPHONE_KMUTIL_SSH`). `vphone-kcbuild` does that link on Linux.

It is Apple's open-source kernel collection builder, `cache-builder/kernel_collection_builder.cpp`
from dyld-1286.10 (the code of `libKernelCollectionBuilder.dylib` in macOS 15.4-15.6's kmutil),
built for Linux, with a `kmutil create` front end (`src/kcbuild.cpp`) that adds what kmutil adds
around the builder: the named bundles with their `OSBundleLibraries`, each kext's Info.plist keys,
and the volume path recorded in `_CodelessKextBundlePath`. The comments at the top of
`src/kcbuild.cpp` list each one.

## Build

```sh
./linux-kcbuild/build.sh        # -> linux-kcbuild/out/vphone-kcbuild
```

Needs git, curl, tar, patch, clang/clang++ with `-fblocks`, and the Swift toolchain vphone-linux
pins (`setup/lib/swift.sh` installs it if missing; Foundation and libdispatch come from it). The
script fetches, at pinned versions:

- `dyld-1286.10` from [apple-oss-distributions/dyld](https://github.com/apple-oss-distributions/dyld)
  (APSL-2.0), checked by sha256, then edited for Linux (the `sed` lines in `build.sh` and
  `src/dyld-1286-linux.patch`);
- [x86sim](https://github.com/x86sim/x86sim)'s POSIX shims for Apple's dyld (`linux/dsc-builder/`,
  GPL-3.0-or-later), built by x86sim's own `build/dsc-builder.sh`.

`setup/create-vm.sh` uses `linux-kcbuild/out/vphone-kcbuild`, or `VPHONE_KCBUILD=<path>`, or a
`vphone-kcbuild` on `PATH`. With `VPHONE_KMUTIL_SSH` set, the link still runs on that Mac instead.

## Checked

- iOS 18.6 (22G86) kernelcache for vresearch101: code and data identical to Apple's kernelcache;
  only `_InfoPlistDigest` differs (it digests inputs the mix does not reproduce exactly).
- iPhone11,6 / iOS 18.6 with cloudOS 18.6, created with `setup/create-vm.sh` on Linux alone:
  restore, CFW, first boot and the Home screen.

Kernel-last bases (iOS 26.4 and later) are linked by a newer kmutil and are out of scope; vphone-cli
says so and asks for a Mac on macOS 26.4 or later.

## License

GPL-3.0-or-later ([COPYING](COPYING)): the build links x86sim's GPL-3.0-or-later shims. The dyld
sources it compiles are APSL-2.0 and stay outside this repository; see
[docs/LICENSING.md](../docs/LICENSING.md).
