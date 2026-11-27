# VPhoneMarker

A small app for verifying IPA installation and launch on the Windows vPhone port.
It uses no Apple SDK or headers, Xcode, Mac, or Apple developer account. The
`.tbd` files are hand-written link-time stubs; the guest supplies the actual
system libraries. The plain C executable targets arm64 iOS 17.0. The `26.0`
SDK version in `LC_BUILD_VERSION` is linker metadata, not an SDK dependency.

## Build and inspect on Windows

In PowerShell, from `D:\vphone-windows`:

```powershell
.\toolchain\python-3.14.10\python.exe .\vphone-linux\examples\windows-marker-app\build.py
.\toolchain\msys64\clang64\bin\llvm-objdump.exe --macho --private-headers --dylibs-used --bind --lazy-bind --weak-bind --syms .\build\test-ipa\VPhoneMarker
.\toolchain\python-3.14.10\python.exe -m zipfile -t .\build\test-ipa\VPhoneMarker.ipa
```

Override the default tool and output directories with `--llvm-bin` and
`--output-dir`. The build emits `build/test-ipa/VPhoneMarker.ipa` and the
standalone Mach-O. The IPA contains `Payload/VPhoneMarker.app/` with the
executable, `Info.plist`, and `PkgInfo`. LLD adds an ad-hoc signature to the
executable; it is not a signing identity or provisioning profile. vphoned
signs the app in the guest during installation.

## Verify on the guest

Follow the [vphoned installation workflow](../../docs/APP-DEVELOPMENT.md#4-build-install-run).
Use `tools/install-ipa.py VPhoneMarker.ipa --launch com.vphone.windows.marker --cid 3`
on a host with Linux `AF_VSOCK`. On native Windows, use the VM's vphoned
transport to send the equivalent requests: upload the IPA with `PUT
/v1/files/content?path=/var/root/Library/Caches/VPhoneMarker.ipa`, call
`apps.install` with that path, then call `apps.launch` with `bundle_id` set to
`com.vphone.windows.marker`. The existing Python installer requires Linux
socket options and does not itself provide the native Windows transport.

Pass condition on the booted iPhone17,3 guest: vphoned installs and launches the
app and the display shows centered white **VPHONE-WINDOWS-OK** on a solid green
background. The app intentionally omits `UIApplicationSceneManifest` and uses
its app delegate to create the window. Only a guest run can confirm that iOS
accepts the scene-less launch and presents the UI without letterboxing.
