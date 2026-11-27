#!/usr/bin/env python3
"""Build a SwiftPM executable as an arm64 iOS app and optionally run it in Warwin."""

import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

TOOLS = Path(__file__).resolve().parent
WORKSPACE = TOOLS.parents[1]
TOOLCHAIN = WORKSPACE / "toolchain"


def run(*args, capture=False):
    result = subprocess.run([str(arg) for arg in args], check=True, text=True,
                            encoding="utf-8", stdout=subprocess.PIPE if capture else None)
    return result.stdout


def app_info(package, product, swift, output):
    path = package / "Info.plist"
    overrides = plistlib.loads(path.read_bytes()) if path.is_file() else {}
    if not isinstance(overrides, dict):
        raise ValueError("Info.plist must contain a dictionary")
    executable = product or overrides.get("CFBundleExecutable")
    if executable is None:
        description = json.loads(run(*swift, "package", "--package-path", package,
                                     "--scratch-path", output / "swiftpm" / "discovery",
                                     "describe", "--type", "json", capture=True))
        products = [p["name"] for p in description["products"] if "executable" in p["type"]]
        if len(products) != 1:
            raise ValueError(f"expected one executable product, found {products!r}; specify --product")
        executable = products[0]
    if not isinstance(executable, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", executable) or executable.endswith("."):
        raise ValueError(f"invalid executable product name: {executable!r}")
    info = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": executable,
        "CFBundleIdentifier": "com.vphone." + re.sub(r"[^a-z0-9-]", "-", executable.lower()),
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": executable,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleSupportedPlatforms": ["iPhoneOS"],
        "CFBundleVersion": "1",
        "LSRequiresIPhoneOS": True,
        "MinimumOSVersion": "17.0",
        "UIApplicationSceneManifest": {"UIApplicationSupportsMultipleScenes": False},
        "UIDeviceFamily": [1, 2],
        "UILaunchScreen": {},
        "UIRequiredDeviceCapabilities": ["arm64"],
    }
    info.update(overrides)
    info["CFBundleExecutable"] = executable
    if not isinstance(info["CFBundleIdentifier"], str) or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", info["CFBundleIdentifier"]):
        raise ValueError("CFBundleIdentifier must be a reverse-DNS identifier")
    if not isinstance(info["MinimumOSVersion"], str) or not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", info["MinimumOSVersion"]):
        raise ValueError("MinimumOSVersion must be a version string, e.g. 17.0")
    return info


def compile_app(args, package, output, swift, info):
    sdk = args.sdk.resolve()
    clang = sdk / "clang"
    runtime = clang / "lib/darwin/libclang_rt.ios.a"
    llvm = args.llvm_bin.resolve()
    linker, librarian = llvm / "ld64.lld.exe", llvm / "llvm-libtool-darwin.exe"
    for path in (sdk / "iPhoneOS.sdk/SDKSettings.json", sdk / "swift/iphoneos", runtime,
                 linker, librarian, args.signer):
        if not path.exists():
            raise ValueError(f"missing required input: {path}")
    executable = info["CFBundleExecutable"]
    triple = f"arm64-apple-ios{info['MinimumOSVersion']}"
    # Isolate packages, products and toolchains while retaining SwiftPM's incremental state.
    key = hashlib.sha256("\0".join(map(str, (package, executable, triple, sdk, llvm, args.swift_launcher.resolve()))).encode()).hexdigest()[:16]
    scratch = output / "swiftpm" / key
    scratch.mkdir(parents=True, exist_ok=True)
    toolset = scratch / "vphone-tools.json"
    if not toolset.exists():
        toolset.write_text(json.dumps({"schemaVersion": "1.0", "rootPath": llvm.as_posix(),
                                       "linker": {"path": linker.name}, "librarian": {"path": librarian.name}}),
                           encoding="utf-8")
    command = (*swift, "build", "--package-path", package, "--scratch-path", scratch, "--triple", triple,
               "--sdk", sdk / "iPhoneOS.sdk", "--toolset", toolset, "--build-system", "native",
               "-Xswiftc", "-resource-dir", "-Xswiftc", sdk / "swift",
               "-Xcc", "-resource-dir", "-Xcc", clang,
               "-Xswiftc", "-use-ld=lld", "-Xlinker", "-dead_strip_dylibs", "-Xlinker", runtime)
    start = time.perf_counter()
    run(*command, "--product", executable)
    print(f"SwiftPM build: {time.perf_counter() - start:.2f} s", flush=True)
    return Path(run(*command, "--show-bin-path", capture=True).strip())


def package_app(output, bin_dir, signer, info):
    executable = info["CFBundleExecutable"]
    binary = bin_dir / executable
    with binary.open("rb") as file:
        # 64-bit little-endian Mach-O, arm64, MH_EXECUTE.
        header = file.read(16)
        if (header[:8] != b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01"
                or header[12:16] != b"\x02\x00\x00\x00"):
            raise ValueError(f"not an arm64 Mach-O executable: {binary}")
    ipa = output / f"{executable}.ipa"
    with tempfile.TemporaryDirectory(prefix="staging-", dir=output) as tmp:
        staging = Path(tmp)
        app = staging / f"{executable}.app"
        app.mkdir()
        shutil.copyfile(binary, app / executable)
        for resources in sorted(bin_dir.iterdir()):
            if resources.is_dir() and resources.suffix in (".bundle", ".resources"):
                copied = app / resources.name
                shutil.copytree(resources, copied)
                if copied.suffix == ".bundle" and not (copied / "Info.plist").is_file():
                    # SwiftPM's unlocalized resource bundles can lack metadata needed by the signer.
                    bundle_name = re.sub(r"[^a-zA-Z0-9-]", "-", copied.stem)
                    (copied / "Info.plist").write_bytes(plistlib.dumps({
                        "CFBundleIdentifier": f"{info['CFBundleIdentifier']}.{bundle_name}",
                        "CFBundlePackageType": "BNDL",
                        "CFBundleVersion": "1",
                    }))
        (app / "Info.plist").write_bytes(plistlib.dumps(info))
        (app / "PkgInfo").write_bytes(b"APPL????")
        run(signer.resolve(), "sign", "--timestamp-url", "none", app)
        pending = staging / ipa.name
        with ZipFile(pending, "w", compression=ZIP_DEFLATED) as archive:
            for source in sorted(app.rglob("*")):
                if source.is_file():
                    entry = ZipInfo.from_file(source, f"Payload/{source.relative_to(staging).as_posix()}")
                    mode = 0o755 if source == app / executable else 0o644
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFREG | mode) << 16
                    entry.compress_type = ZIP_DEFLATED
                    with source.open("rb") as data, archive.open(entry, "w") as destination:
                        shutil.copyfileobj(data, destination)
        final_app = output / app.name
        if final_app.exists():
            shutil.rmtree(final_app)
        app.rename(final_app)
        pending.replace(ipa)
    return ipa


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, help="SwiftPM package directory containing Package.swift")
    parser.add_argument("--product", help="SwiftPM executable product (default: Info.plist or sole executable)")
    parser.add_argument("--sdk", type=Path, default=WORKSPACE / "cache/apple27", help="staged SDK root")
    parser.add_argument("--swift-launcher", type=Path, default=TOOLCHAIN / "run-swift.py")
    parser.add_argument("--llvm-bin", type=Path, default=TOOLCHAIN / "msys64/clang64/bin")
    parser.add_argument("--signer", type=Path, default=TOOLCHAIN / "rcodesign/bin/rcodesign.exe")
    parser.add_argument("--output-dir", type=Path, help="app, IPA and incremental SwiftPM scratch (default: workspace build/PKG)")
    parser.add_argument("--run", action="store_true", help="install, launch and follow guest logs")
    parser.add_argument("--vm", help="running VM name, bundle path or run directory")
    parser.add_argument("--vsock", help="vphoned socket or tcp:HOST:PORT")
    parser.add_argument("--cid", type=int)
    parser.add_argument("--log-seconds", type=int, help="collect this many seconds instead of following until Ctrl+C")
    parser.add_argument("--log-contains", help="only print guest log messages containing this text")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("this tool requires the staged Windows Swift toolchain")
    if args.log_seconds is not None and args.log_seconds <= 0:
        parser.error("--log-seconds must be positive")
    package = args.package.resolve()
    if not (package / "Package.swift").is_file():
        parser.error(f"no Package.swift in {package}")
    output = (args.output_dir or WORKSPACE / "build" / package.name).resolve()
    python = (sys.executable, "-B", "-u")
    swift = (*python, args.swift_launcher.resolve(), "swift")
    try:
        info = app_info(package, args.product, swift, output)
        bin_dir = compile_app(args, package, output, swift, info)
        start = time.perf_counter()
        ipa = package_app(output, bin_dir, args.signer, info)
        print(f"Signed and packaged: {time.perf_counter() - start:.2f} s\n{ipa}", flush=True)
        if args.run:
            sim = [*python, TOOLS / "warwin-sim.py"]
            for option in ("vm", "vsock", "cid"):
                if (value := getattr(args, option)) is not None:
                    sim.extend((f"--{option}", value))
            run(*sim, "install", ipa)
            run(*sim, "launch", info["CFBundleIdentifier"], "--wait-for-foreground")
            logs = ["logs", info["CFBundleExecutable"], "--seconds", args.log_seconds or 2]
            if args.log_seconds is None:
                logs.append("--follow")
            if args.log_contains:
                logs.extend(("--contains", args.log_contains))
            run(*sim, *logs)
    except KeyboardInterrupt:
        return 130
    except subprocess.CalledProcessError as exc:
        return exc.returncode
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException) as exc:
        parser.exit(1, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
