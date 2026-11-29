# Developing Objective-C iOS apps on Windows without Xcode

Build a UIKit app with native Windows LLVM and run it in a Warwin guest. This workflow
needs neither an Apple ID nor Apple headers: the linker uses `.tbd` stubs generated locally from
your guest, and vphoned installs and signs the IPA in the guest. This is a VM development loop,
not signing or distribution for physical devices.

Use the staged Python and CLANG64 LLVM tools from [Create the VM on Windows](CREATE-ON-WINDOWS.md).
Run the following in PowerShell from `D:\warwin\dev\warwin`, with the phone already running:

```powershell
$py = 'D:/warwin/dev/toolchain/python-3.14.10/python.exe'
$sim = 'tools/warwin-sim.py'
$vm = 'final-1'
& $py $sim --vm $vm status
```

## 1. Generate the link-only SDK

```powershell
& $py tools/ios-stubs/generate.py --vm $vm
```

This creates `D:/warwin/dev/cache/ios-stubs/<build>/SDK`. The build's `manifest.json` records
the iOS version, cache UUID and generated install names. Rerunning reuses the stubs for the
same cache. For the example only, add `--framework UIKit --framework Foundation`; a later full
run fills in the other frameworks. `--cache-dir` changes the cache root.

The generator reads the guest's cache mapping and image tables, each selected Mach-O's load
commands, and its dynamic export trie with bounded `files.read` requests. It does not copy the
full cache, executable sections, or the local/debug `.symbols` subcache. It emits TAPI v4 for
`arm64-ios` and `arm64e-ios` under the normal framework and library paths, including the private
or `libSystem` sublibraries required by whole-library reexports. Current and compatibility
versions, exported Objective-C class pairs, weak and thread-local symbols, and reexports come
from the guest binaries. The two targets describe the same observed device-cache exports, not
separately extracted arm64 and arm64e SDK slices.

The framework inventory is filesystem-based (`/System/Library/Frameworks`); it is **not** a list
of supported SDK APIs. A cache export can be private or only work on this guest OS. Do not
redistribute the generated SDK; regenerate it locally from the guest you intend to use.

## 2. Edit, build, install and launch

The [Tap Counter example](../examples/windows-objc-app) uses `-fobjc-arc`, a UIKit window scene,
and a button that updates a label and logs the count. `UIKitLite.h` declares only the Objective-C
interfaces and Darwin ABI types this example uses. `Info.plist` supplies the bundle identifier,
scene configuration, and minimum deployment version (iOS 17). Change the declarations when you
add APIs; the stubs know symbol names, **not** types, availability, or ownership annotations.

```powershell
& $py tools/ios-run.py --vm $vm --log-contains VPhoneObjC:
```

This selects the SDK for the running guest's build, compiles `main.m` as `arm64-apple-ios17.0`,
links with `ld64.lld`, and writes `D:/warwin/dev/build/windows-objc-app/VPhoneObjC.ipa`. Then
it installs or replaces the app, launches it, and follows the executable's unified log. Use
Ctrl+C to stop following logs (the app stays open), or pass `--log-seconds 15` to exit after
a bounded capture. Logs arrive in batches; there can be small gaps between captures, including
between the launch request and the first log window.

To build and drive each step separately (substitute the build number printed by `status`):

```powershell
$sdk = 'D:/warwin/dev/cache/ios-stubs/23G90/SDK'
$out = 'D:/warwin/dev/build/windows-objc-app'
$id = 'com.vphone.windows.objc'
& $py examples/windows-objc-app/build.py --sdk $sdk
& $py $sim --vm $vm install "$out/VPhoneObjC.ipa"
& $py $sim --vm $vm launch $id --wait-for-foreground
& $py $sim --vm $vm logs VPhoneObjC --follow --seconds 2 --contains VPhoneObjC:
```

To copy the example, pass `--project <directory>` to `ios-run.py`. That directory's `build.py`
must accept `--sdk`, `--llvm-bin` and `--output-dir` and write `<CFBundleExecutable>.ipa` under
`--output-dir`; `ios-run.py` reads the bundle ID and executable from its `Info.plist`.

## 3. Tap, inspect and uninstall

In a second terminal, use the VM window or `warwin-sim.py` to tap **Tap me** and see **Taps: 1**.
`ui tap` takes screen **points** (430×932 on this guest), not screenshot pixels. The sample's
views carry accessibility identifiers, so the agent-friendly way is to read the tree and tap
by identifier or label:

```powershell
& $py $sim --vm $vm ui describe
& $py $sim --vm $vm ui tap-element --id tap-button
& $py $sim --vm $vm ui wait 'Taps: 1'
& $py $sim --vm $vm io screenshot "$out/objc-after.jpg"
& $py $sim --vm $vm terminate $id
& $py $sim --vm $vm uninstall $id
```

`ui describe` printed, on 23G90:

```text
frontmost app pid 593: 2 visible elements; points: frame x,y wxh, tap x,y
[text] "Taps: 0" id=tap-count frame 75,404 280x48 tap 215,428
[button] "Tap me" id=tap-button frame 125,474 180x56 tap 215,502.2 clickable
```

The JPEG is the guest's screenshot. Use `.png` for conversion or `--desktop` for an additional
Windows desktop capture. Uninstall also removes the app's data. A coding agent can do all of
this through the MCP server, see [MCP](MCP.md).

## Window controls

The VM window (`REIMS_VGPU_WINDOW=1`) takes the mouse and keyboard like Xcode's Simulator. It
is on by default on Windows. Set `REIMS_VGPU_SIM_CONTROLS=0` for the plain pointer path (a
left drag is the touchscreen's finger, the wheel does nothing); `1` turns it on on Linux. Warwin's
launcher (`tools/run-warwin.py`) titles the window "Warwin for Windows" and gives it
Warwin's icon (`REIMS_VGPU_WINDOW_ICON`, a PNG, also the taskbar's); without
`REIMS_VGPU_SIM_TITLE_HINT=0`, which it sets, the title bar lists the shortcuts below.

| Input | Guest |
| --- | --- |
| left click / drag | one finger |
| wheel | a finger dragged from the pointer; a notch moves the list 1/24 of the screen's long side (39 points on the 932-point screen). The finger first runs 16 points the wheel's way (`SLOP`) and holds there 80 ms (`GRIP_NS`), then eases the wheel's distance (85 ms, `EASE_NS`): the emulated guest's scroll views follow only what a finger does after they have seen its drag begin, minus their ~12-point slop. A notched wheel never flings, however fast it turns |
| touchpad scroll (high-resolution deltas) | as the wheel, but a fast scroll lifts while moving, so the list flings on with iOS's own momentum |
| Shift+wheel, tilt wheel | horizontal scroll |
| Ctrl+wheel | two-finger pinch around the pointer (wheel up zooms in) |
| Alt+drag, Alt+Shift+drag | pinch mirrored about the screen centre; two-finger pan |
| right click | long press (held at least 650 ms, longer while the button is held; drag to move) |
| middle click | Home (as Ctrl+Shift+H) |
| Ctrl+Shift+H | Home button (Consumer Menu): goes Home, wakes and unlocks a guest without passcode, dismisses Siri |
| Ctrl+Shift+A | app switcher (Consumer Menu pressed twice) |
| Ctrl+L | lock button (Consumer AL Terminal Lock). The Ctrl press already wakes a dark guest, so wake with Ctrl+Shift+H |
| Ctrl+Up, Ctrl+Down | volume up, down (Consumer Volume Increment/Decrement) |
| Ctrl+S | PNG of the screen in `<run>/screenshots/` (`$VPHONE_SCREENSHOT_DIR` overrides), logged in `qemu.log` |
| Ctrl+1, Ctrl+2 | window at the guest's pixels 1:1, or fitted to the screen again (the default) |
| other Ctrl+key | the guest's Command+key: Ctrl+C/V/X/Z/A copy, paste, cut, undo, select all; Ctrl+H Home, Ctrl+Space Spotlight |
| Windows key | the guest's Control (where the shell lets it through) |

Other keys go to the guest's USB keyboard by position while the window has focus. A shortcut's
key never reaches the guest. On Windows the window swaps Control and Command on their way to the
guest (`REIMS_VGPU_SIM_CTRL_IS_CMD`, default on Windows, `0` off, `1` on Linux): Windows' own
editing keys are Ctrl's and the shell keeps the Windows key's chords, so iOS's Command shortcuts
were out of reach. The Simulator's shortcuts above still take the host's Ctrl. The window keeps
the screen's aspect ratio when resized and shows the host arrow over the image.

The Windows phone window's right sidebar groups the iOS buttons, screenshot, local IPA
installation, MCP controls, and session actions. The launcher must be open for the apps,
MCP, and session actions. Starting MCP reports its loopback URL in the launcher. Restart
headless reboots iOS without a window; Detach closes the launcher and keeps iOS running.

On Windows, minimizing the iPhone window after startup pauses iOS; restoring the window
resumes it. Minimizing the Warwin terminal or putting another window in front of the iPhone
doesn't pause it. While paused, guest downloads, timers and simulator commands cannot advance.
Restore the iPhone before using `warwin-sim.py`, or start the phone with
`WARWIN_PAUSE_ON_MINIMIZE=0` in the environment if it should run while minimized. Headless
and restore runs are unaffected. iOS's clock stands still while paused, and iOS's own time
sync left it up to 11 minutes behind, sometimes for longer than 10 minutes. On resume, the
supervisor therefore sends the host's time through vphoned (`time.clock`), as the Linux
window does every minute; `supervisor.log` in the run directory records "Moved the iOS clock N
s to the host's time".

The host clock relay is on by default (`WARWIN_HOST_CLOCK=0` disables it). It offers Windows time
when vphoned first comes up and at one-minute intervals, including on headless boots. It sends
the Windows time zone on first connection and when the host zone changes. The relay stays out of
the guest while it is paused and does not change an iOS clock set by hand. iOS's `time.timezone` pins the requested
IANA zone (and disables automatic zone selection); that choice persists in the phone.
Windows zone names are translated by the OS's ICU mapping, not by the current UTC offset.

With the relay disabled on a cold iOS 26.6.2 scratch boot, the guest clock was about 212 seconds
behind at first vphoned health and still 212 seconds behind ten seconds later, with automatic
time on. For Apple service diagnostics, check the guest clock before interpreting early DNS or TLS
errors. Synchronizing it does not provision an activation identity.

`WARWIN_HOST_BATTERY=1` enables the Apple Virtual Platform battery device on
Windows builds that include `vresearch-battery-pci`. It exposes the host charge
percentage and AC/charging state to iOS's native power-source driver. A Windows
desktop that reports no system battery is represented as full and charging.
The host samples every five seconds while running and interrupts iOS only when
the state changes; there is no guest poller.

A signed-out iOS 26.6.2 scratch guest played a two-second 880 Hz test tone
through CoreAudio and QEMU `virtio-sound-pci` into a WAV file. The recording
contained the expected tone. The DirectSound comparison used iOS's
`Null_Device` route and captured zero PCM frames. That was one boot per backend;
the guest log kept only the last 18 s, so whether the plugin failed to publish
`PuffinOutput` because of DirectSound or because of boot timing is not known.

`WARWIN_HOST_AUDIO` (off unless set) adds `virtio-sound-pci` with one output
stream on normal boots: `1` or `wasapi` plays through QEMU's WASAPI backend
(`-audiodev wasapi`, QEMU branch `agent-Sound`), `dsound` through DirectSound.
No input stream is offered, so the host microphone is never opened. The WASAPI
backend plays to the default output device in shared mode, keeps at most
`out.buffer-length` queued (50 ms by default; DirectSound keeps 93 ms), follows
default-device changes, and lets the queued tail play when the guest stops.
A QEMU build without it refuses `WARWIN_HOST_AUDIO=1`. Speaker playback from a
guest through it has not been verified yet, so it stays off by default.

Fingers reach the guest as QEMU multi-touch events on usb-touchscreen's four-finger report. The
buttons are a second HID interface on `usb-kbd` (`VPHONE_KBD_CONSUMER`, on by default on
Windows, `0` off) of consumer keys, which SpringBoard takes as built-in buttons. With it, usb-kbd
also keeps up to 256 scancodes behind HID's 16-entry queue instead of dropping them while the
guest polls slowly (a dropped release left a key held, repeating). The lock key is AL Terminal
Lock, not the side button (Consumer Power): SpringBoard takes a side-button press on the TCG
guest as held and opens Siri's setup sheet. iOS drops a Terminal Lock press shorter than about
0.1–0.2 s, so usb-kbd reports it held 300 ms. Volume keys reach SpringBoard, but it refuses the
change ("can change the volume only if the current route has volume control"): the VM has no
audio device yet; `warwin-sim.py ui button volume-up` sets the level through vphoned instead.
Rotation has no HID usage and stays with `warwin-sim.py` (`display.rotation`).

**Latency** (2026-11-27, final-1 at 1x): posted mouse messages reach QEMU's touch callback in
about 0.1 ms. Matching the callback's coordinates to the HID report, five 125 Hz drags had a
0.10 ms median and 0.13 ms p95 callback-to-report time, with one report per update. At 1000 Hz
the pending motion can be replaced by a newer position, with about 250 reports/s. The first guest
frame after a drag starts moving was reported 80–245 ms later, at 24–60 fps during a drag.
That trace marks a guest frame notification; it does not say when visibly changed pixels reached
the Windows desktop. For that distinction use `tools/window-touch-to-display.py`, which compares
desktop frames in the phone window on the same clock as the posted input and HID trace.
A single Settings wheel notch reached changed desktop pixels in 178 ms median, 231 ms p95 and
max (15 samples); the posted message reached the touch callback in 0.04 ms median. Different
phases of the wheel's synthetic drag and iOS rendering contribute to the rest. See
[Windows touch-to-display](PERFORMANCE.md#windows-touch-to-display) for the stages and caveats.

**Verified** by messages posted to the window: left click, left drag, wheel, horizontal wheel,
right click, middle click, Ctrl+Shift+H, Ctrl+Shift+A, Ctrl+L, Ctrl+S, typing with Shift
("Hello World 123" exact), Ctrl+H as Command+H. The wheel (2026-11-27, fresh boot,
`scripts/notch-check.py` in the workspace, middle of Settings' list): single notches moved the list
39, 38, 39, 38 points, two notches 78 and 77, three 116–117, five 194–195, none flung; at the
list's top, where the large title snaps a scroll that ends within its 52 points back to 0 or 52, a
notch moves it 52 and two notches 55. Before (the finger eased its line plus a 26-point run-up
from the touch at 50 ms): 11–22 points a notch and 39–55 for two in the middle, nothing at the
top; posted drags showed the drag's first ~50 ms was lost. Touchpad scrolls still fling (284–356
points in 4 of 6, 47 starting at the list's top, 0 once). Not verified: Shift+wheel in both directions
(one direction paged), Ctrl+wheel and Alt-drag pinch, Alt+Shift pan, Ctrl+1/Ctrl+2.
Evidence: `D:/warwin/dev/logs/controls/` and `D:/warwin/dev/logs/controls2/`.

`REIMS_VGPU_SIM_TEST_FOCUS=1` (Windows, a test switch, off by default) lets a test drive the
window with `PostMessage` without taking focus or the cursor: the window acts as focused, takes
keys SDL gives no window, and SDL is not told the pointer left. Posted Shift still drops after
each SDL pump (SDL checks `GetKeyState`), so post it with each wheel event.
`tools/window-controls-test.py TAG settings drag wheel touchpad` runs the scenarios;
`VPHONE_INPUT_TRACE=<file>` (QEMU) writes the trace `tools/input-latency.py` reads.

## Simulator commands

`tools/warwin-sim.py` mirrors `xcrun simctl` (and idb's UI commands) for the running VM.
Guest commands accept `--vm`; use `--json` for machine-readable results where available. What vphoned cannot do is left out
rather than faked: there is no remote-notification (`push` refuses), privacy (TCC) or
appearance (light/dark) method, and the guest has no `log` binary, so logs are collected from
the moment of the call on.

| simctl / idb | warwin-sim.py | Notes |
| --- | --- | --- |
| `boot`, `shutdown` | `boot [--no-unlock] [--no-window]`, `shutdown [--dry-run]` | wrap `setup/warwin.py`; `boot` on a running VM only unlocks it |
| `list`, `getenv`-like status | `list`, `status` | status: run, QEMU PID, iOS build, lock state, screen points, foreground app |
| — | `app-store-status` | Store/account launchd overrides and guest IPv4 DNS/TCP probes; no sign-in |
| — | `app-store-search TERM [--country US] [--limit N]` | Public Apple catalog from the Windows host; no guest or account |
| — | `unlock` | `screen.unlock`, then a swipe-up (see below) |
| `install`, `uninstall`, `launch`, `terminate`, `listapps` | same names | `launch --wait-for-foreground` waits for RunningBoard's confirmation |
| `get_app_container ID [app\|data]` | same | `apps.info`, `apps.data_dir` |
| `openurl` | `openurl URL` | |
| `io screenshot` | `io screenshot FILE\|- [--max-dimension N]` | `-` writes the guest JPEG to stdout |
| `io recordVideo` | `io recordVideo FILE.mp4 [--fps 4] [--seconds S]` | screenshots at up to `--fps`; mp4 when `ffmpeg` is on PATH or `$FFMPEG`, else `FILE-frames/` with an ffconcat list of real frame times |
| `spawn log stream` | `logs [PROCESS] [--bundle ID] [--follow] [--contains T]` | `logs.syslog`, ≤60 s per capture |
| crash logs | `crashes [ID]`, `crashes --show PATH [--out FILE]` | termination reason and crashed thread |
| — | `ui liquid-glass on\|off\|toggle\|status [--no-respring]` | iOS 26's Liquid Glass; see [Liquid Glass off](#liquid-glass-off) |
| — | `ui reduce-motion on\|off\|status` | iOS Accessibility › Motion › Reduce Motion; see [Reduce Motion](#reduce-motion) |
| `pbcopy`, `pbpaste`, `location` | same | |
| idb `ui describe-all`, `describe-point` | `ui describe [--clickable-only]`, `ui element-at X Y` | flat `ui.tree`: role, label, id, value, frame |
| idb `ui tap`, `swipe`, `text`, `key`, `button` | `ui tap`, `double-tap`, `long-press`, `swipe`, `type [--paste]`, `key`, `button` | buttons: home, lock, power, volume-up/down, mute, wake, app-switcher |
| tap by label | `ui tap-element TEXT\|--id ID [--role button]`, `ui wait TEXT [--gone]` | `ui.tap_element`, `ui.wait` |
| `file` push/pull | `file push\|pull\|ls\|rm PATH [--app ID]` | `--app` makes PATH relative to the data container; pushed files are chowned to mobile |
| port forward | `forward add\|remove\|list` | QEMU slirp host forwards |

`lock` checks that the screen really went off; on the TCG guest the side-button press is often
seen as held, so it fails (4 of 7 presses on normal-13) or leaves Siri's setup sheet over the
Lock Screen. `app-switcher` is a swipe up from the bottom edge that rests before lifting, sent
as vphoned edge touches: from the plain touchscreen SpringBoard starts no system gesture.
`screen.screenshot` reads black for a few seconds while the switcher animates.
Text typed before a field has focus is lost: tap the field, wait for it, then `ui type` (or
`--paste`). RunningBoard can report an app foregrounded before it answers accessibility queries.
`ui describe`, `ui tap-element` and `ui wait` retry the transient `AX element query failed`
(`-25215`/`-25216`) reply with a bounded backoff (`WARWIN_AX_RETRY=0` turns this off). A tap is
retried only when the guest reports that element lookup failed before it could tap; transport
timeouts are not retried. A failed query does not satisfy `ui wait --gone`.

### Unlock on Windows boots

Vphoned can answer before SpringBoard is ready. The Windows unlock helper briefly checks for
the Lock Screen or SpringBoard's startup notification. On a confirmed passcode-free Lock
Screen it gives a dark display a short chance to wake, then tries the guest's bottom-edge
swipe. The swipe does not need the oriented display geometry that `device.screen` and
`input.swipe` require. The helper checks that the screen is both lit and unlocked.

If that path does not work, `screen.unlock` still tries to wake the screen and press Home,
followed by the QMP touchscreen and guest edge swipes. Normal runs 59 and 81 show why the edge
gesture goes first when ready: Home timed out and the QMP swipe did not dismiss the Lock Screen,
but the guest edge swipe did.

### Liquid Glass off

`warwin-sim.py ui liquid-glass off` turns iOS 26's Liquid Glass into plain opaque fills, `on`
brings it back, `toggle` flips it and `status` prints `Liquid Glass on|off` (`--json`:
`{"liquid_glass": "off"}`). The MCP server's `liquid_glass` tool does the same. The setting is
the guest's own preference, so it survives reboots and new boots of the phone.

iOS 26.6 has no switch that removes the glass. Display & Brightness › Liquid Glass picks only
Clear or Tinted (more opaque glass, still blurred and refracted). Off is therefore **Reduce
Transparency** (Settings › Accessibility › Display & Text Size), which on iOS 26 draws the
glass as opaque fills without the blur and refraction passes: the Dock, the Home Screen search
pill, Control Center and Settings' search bar become solid. The command writes the key the
Settings switch writes (`EnhancedBackgroundContrastEnabled` = 1 in the mobile user's
`com.apple.Accessibility`, seen by diffing the plist around a tap on the switch; `on` deletes
it, iOS's default), posts libAccessibility's two Darwin notifications
(`com.apple.accessibility.cache.enhance.background.contrast`, `…enhance.background.contrast.status`)
so running apps restyle at once, then restarts SpringBoard and unlocks again (about a minute
on the TCG guest). Without the restart Control Center can stay half-restyled; `--no-respring`
skips it anyway. Increase Contrast, Reduce Motion and the Clear/Tinted choice are left alone.

Rejected: overriding the SwiftUI `Solarium` feature flag
(`/var/preferences/FeatureFlags/Domain/SwiftUI.plist`, `Solarium = {Enabled = false}`), which
libsystem_featureflags honors after a userspace reboot. Apps go back to the iOS 18 design
(Settings with its search field on top), but SpringBoard keeps glass shapes with nothing to
draw them: a white Dock and search pill, and Control Center as blank white circles without
icons. Screenshots of all three states: `D:/warwin/dev/logs/liquidglass/shots/`. Measured
effect at 1x (docs/PERFORMANCE.md, Windows host, arms I/J): GPU time per frame falls by a
quarter. Home paging runs faster but Settings scrolling slower, so off is not a speed switch.

### Reduce Motion

`warwin-sim.py ui reduce-motion on` enables iOS's **Reduce Motion** accessibility preference;
`off` restores normal motion and `status` prints the current setting. The preference takes
effect without a respring and persists across boots. It changes motion only: Liquid Glass
and **Prefer Cross-Fade Transitions** retain their own settings.

The command changes `ReduceMotionEnabled` in the mobile user's `com.apple.Accessibility`
domain, and posts the Darwin notifications `com.apple.accessibility.cache.reduce.motion`
and `com.apple.accessibility.reduce.motion.status`.
These names were read from `/usr/lib/libAccessibility.dylib` in the iOS 26.6.2
SystemOS cryptex (dyld cache UUID `f216d3f470643359884041c1d1a2a72e`).
Prefer Cross-Fade Transitions uses a separate key, `ReduceMotionReduceSlideTransitionsPreference`.

## Verified on iOS 26.6.2 (23G90)

```powershell
& $py -B -u tools/ios-stubs/generate.py --vm final-1 --framework UIKit --framework Foundation
& $py -B -u tools/ios-stubs/generate.py --vm final-1 --jobs 6
```

```text
51 link paths (51 generated), 2,637,590 raw bytes in 191 range requests
368 link paths (317 generated), 17,502,574 raw bytes in 778 range requests
```

The two passes transferred about 20 MB of raw cache data and produced 368 stubs (~30 MB).
LLVM successfully extracted the UIKit `arm64e` and SwiftUI `arm64` slices from generated
stubs. The app template links for `arm64` against the same SDK.

```powershell
$out = 'D:/warwin/dev/build/windows-objc-app'
# In the first terminal:
& $py -B -u tools/ios-run.py --vm final-1 --log-seconds 35 --log-contains VPhoneObjC:
# In a second terminal, after the launch PID appears:
& $py -B -u $sim --vm final-1 io screenshot "$out/counter-before-23G90.jpg"
& $py -B -u $sim --vm final-1 ui tap 215 502
& $py -B -u $sim --vm final-1 io screenshot "$out/counter-after-23G90.jpg"
```

The runner uploaded 6,822 bytes, installed in 14.2 s, and reported
`com.vphone.windows.objc: 745`. vphoned's `apps.foreground` independently returned PID 745,
`source: runningboard`, `verified: true`. The tap returned `{"x": 215, "y": 502}`; the two
1290×2796 screenshots showed **Taps: 0** and **Taps: 1**, respectively. The captured guest log
contained `20:17:49 notice : VPhoneObjC: tapped 1`.

### Local Secure Enclave keys

On the signed-out Windows scratch guest, a native test app generated a
persistent P-256 key with `kSecAttrTokenIDSecureEnclave`. It signed and
verified a local message and rejected verification with a different message.
After a clean VM shutdown and cold boot, it retrieved the key from Keychain,
matched the SHA-256 fingerprint of the public key, and signed again.
`SecItemDelete` succeeded; the probe app was then uninstalled.

The test used only an app-specific Keychain access group. For Windows
`rcodesign sign --entitlements-xml-file`, run from the signing directory and
pass a relative plist path; a drive-letter colon is parsed as a scope
separator. A build without the Keychain entitlement failed with
`errSecMissingEntitlement` before testing SEP. Successful local signing
does not establish Apple-issued device identity or App Store access.

### Third-party IPAs

On the same iOS build, with no Apple Account signed in:

| Publisher release | Observed result |
| --- | --- |
| [iSH 1.3.2 (494)](https://github.com/ish-app/ish/releases/tag/builds/494) | Installed in 12.2 s. RunningBoard confirmed it in the foreground; the initially blank terminal later showed the Alpine welcome message and shell prompt. |
| [PPSSPP 1.20.4](https://github.com/hrydgard/ppsspp/releases/tag/v1.20.4) | Installed in 10.9 s. Launch returned PID 0 without foreground confirmation, and the screen remained on Home. |

These were public publisher IPAs, not App Store downloads or builds from source.
Full guest captures and install logs are in `D:/warwin/dev/build/ish-build-494/`
and `D:/warwin/dev/build/ppsspp-v1.20.4/`.

## 4. Debug, network and services

- Debug the running app with LLDB from Windows: `tools/warwin-debug.py`, see
  [Debug with LLDB from Windows](TOOLS.md#debug-with-lldb-from-windows).
- Apps have internet access through the VM's NAT network (Safari and HTTPS verified); see
  [Guest network](CREATE-ON-WINDOWS.md#guest-network).
- Apple Account sign-in and App Store downloads are not supported. The App Store
  opened on iOS 26.6.2 but showed **Cannot Connect**. A captured control run had
  `appstored`, `itunesstored`, and `appstorecomponentsd` disabled by `trimmed`.
  Other guest logs showed Anisette `-45061` and Mescal context failures; neither
  observation establishes the only blocker. Use a real device for development
  that depends on these services.

### Diagnose App Store connectivity

On an already-running test phone, run `python tools/warwin-sim.py --vm PHONE app-store-status`
(`--json` for a capture). No launchd overrides, accounts, or settings are changed.
The command reads six Store/account overrides and checks guest IPv4 DNS and TCP
port 443 on three Apple hosts from [Apple's network requirements](https://support.apple.com/en-us/101555).
It tests the first IPv4 address only. TCP success does not establish TLS trust,
storefront availability, or download authorization. No override does not mean a
job is loaded or running.

The [upstream Store allowlist](https://github.com/Lakr233/vphone-cli/blob/main/Research/Guest/installd_and_store_download_repair.md#store-services-built-in-app-placeholder-downloads)
restored built-in Apple app downloads on iOS 27.1. That result did not establish
third-party downloads or Apple Account sign-in.

On the Windows iOS 26.6.2 scratch comparison, the same App Store product page
showed **Cannot Connect** both before and after restoring the three
profile-disabled Store jobs and rebooting. All three sampled Apple hosts
resolved and accepted guest TCP/443 in both boots. This rules out those
launchd overrides as a sufficient fix for that guest. No account was entered.

A follow-up trace with the Store jobs enabled saw the App Store complete TLS
and receive HTTP 200 over HTTP/3 for configuration from `bag.itunes.apple.com`.
The app also fetched its interface assets from Apple's CDN. Neither result
establishes why the product page failed. The guest clock agreed with the host
within one second at capture.

The standard guest also loads `libsigninfix.dylib`, which suppresses some
native sign-in sheets, including Media & Purchases. This is separate from
storefront connectivity. [Upstream made the hook optional](https://github.com/Lakr233/vphone-cli/pull/753)
under `system-apps-cfw-signin_sheets`; changing the selection alone does not
change an installed guest. On a fresh scratch phone installed with the hook
off, Settings → Apple Account → Sign in Manually opened Apple's email or phone
number form. The signed-out Store still showed **Cannot Connect** on the
product page after its first-launch prompts were dismissed. No account was
entered, so sign-in, authorization and downloads remain unverified.

A later signed-out trace on the untrimmed scratch phone reached Apple over
HTTPS. `fpinit.itunes.apple.com` returned HTTP 500 during Store session
setup, AppleMediaServices failed to prepare a media token, and a separate
recommendations request returned 401. Search suggestions returned 200;
that does not establish that product pages or full search results work.
An IPv4-only comparison reached TLS but did not display a product and
did not reproduce the same session exchange in the capture window.
These observations do not identify a kernel fault or isolate the cause.

A signed-out native probe requested the Signal App Store listing
(`874139669`) through `SKStoreProductViewController.loadProduct`. The
callback returned success in two runs, but the presented product sheet
showed **Cannot Connect** within 45 seconds; it never showed the listing
in the captured screens. An API success callback is not evidence that
the product rendered. No sign-in, purchase, or download was attempted.

A follow-up started AppleMediaServices capture before the product request.
`storekitd` and the sheet's `ProductPageExtension` both logged HTTP 500
during the `fpinit.itunes.apple.com` `signSapSetup` exchange. The extension
then logged a Mescal context failure and media-token encoding error before
the sheet displayed **Cannot Connect**. Other requests returned HTTP 200.
This was a completed HTTPS exchange, not a TLS or TCP timeout. The signed-out
reply carried `sign-sap-setup-buffer = Error` without a more specific reason.
AppleMediaServices has separate failure paths for its local hardware-info
lookup and SAP initialization. The HTTP 500 does not identify either of those
paths as the cause, report the status of the catalog request itself, or tie
the failure to device activation's local PCRT `-45000`.

In a separate run, the native App Store's Search tab showed the typed
Signal query but no results after Return. The bounded capture did not
verify a full search request; this is not evidence of server rejection.

[Provision](https://github.com/Dadoum/Provision) supplies Anisette/ADI
for separate host clients. Its documented workflow does not activate the
iOS guest or establish that the guest's native Store session works.

A read-only inventory of the installed iOS 26.6.2 ARM64e dyld cache
found AppleMediaServices, AuthKit, StoreServices, and the activation
collector. All 83 subcache headers matched their listed UUIDs. The
Android libraries used by Provision were not separate images in this
cache. This checks packaging presence, not full cache integrity, runtime
provisioning, or trust.

### Native activation and push

On the signed-out, untrimmed iOS 26.6.2 scratch guest, `apsd`,
`identityservicesd`, and the Apple Account services were enabled and running.
After the host clock relay brought the guest within 10 ms of the host at the
sample, guest IPv4 DNS and TCP connects to Apple's push courier succeeded on
[ports 5223 and 443](https://support.apple.com/en-us/102266). That was a
transport check, not a push registration.

`apsd` still could not obtain the guest's activation identity.
`mobileactivationd` reported `Failed to copy identity: -25300` (item not found);
`identityservicesd` reported a missing push token. The local activation patch
in the scratch phone's firmware receipt lets the guest reach the Home Screen;
it does not issue a server-backed identity. Neither reboot, an enabled
launchd job, nor an open Apple Account sign-in form proves native activation.
This trace does not prove that the missing identity alone caused the Store's
HTTP 500, or that other service failures have the same cause.

Do not use a personal Apple Account to diagnose this state. The next positive
control is an Apple-issued activation identity for the guest itself and a
successful native APNs registration. An Xcode development provisioning
profile signs an app; it does not activate the device. Apple's documented
[iCloud identity for VMs](https://developer.apple.com/documentation/virtualization/using-icloud-with-macos-virtual-machines)
applies to eligible macOS guests on Apple silicon, not an iOS guest on Windows.

A scratch-only launcher experiment attached the existing USB exporter and
loopback mux during a normal boot. The Windows client enumerated USB product
`0x12a8` and received `com.apple.mobile.lockdown` from a read-only `QueryType`
request. This verifies a local transport path. The stock launcher does not
expose it by default, and the experiment did not pair, send an activation
request to Apple, or obtain an identity.

A follow-up reached native USB pairing through iOS's **Trust This Computer?**
prompt on the disposable guest. The upstream activation client, built with TLS
verification enabled for the experiment, then called the guest's
`CreateTunnel1SessionInfoRequest`. `mobileactivationd` replied with an error
(`MOBILEACTIVATION_E_REQUEST_FAILED`, `-5`); the client did not obtain session
information or send an HTTP request to Apple. This narrows the failure to local
session generation, not an observed Apple rejection. The test pairing was
removed and the scratch phone shut down without entering an Apple Account.

A local-only diagnostic repeated that request and captured the nested error:
`Failed to copy ingest data` → `Failed to collect PCRT: -45000`. The daemon
returned no session value. This identifies the failing step in the guest; it
does not say why PCRT collection failed or prove that the Store's HTTP 500
has the same cause. Local Secure Enclave signing passed separately.

Read-only extraction from the scratch disk's dyld cache put the failure at
`/usr/lib/libInFieldCollection.dylib` → `vsPHbdGf`. The stock daemon resolves
that entry point, passes pointer and length out-parameters, and reports its
nonzero status before returning a session value. The library uses indirect
dispatch and contains multiple sites that materialize `-45000`; its IOKit and
MobileGestalt imports do not identify which operation failed during the
observed request. There is no evidence yet for changing a device-tree property
or emulated service.

Restoring the installer-created `mobileactivationd.bak` on an isolated
copy did **not** fix session generation. A cold boot verified the stock
daemon's SHA-256 on the guest root. Setup Assistant displayed **Unable to
Activate**, even though the guest could resolve `albert.apple.com` and
connect to TCP/443. After normal USB trust, the same local session request
returned `Failed to collect PCRT: -45000`, with no session value. This
rules out restoring that one daemon as a fix on the tested build; it
doesn't establish that Apple rejected the guest or that TCP reachability
is enough for activation. The test pairing was removed and the clone shut
down cleanly.

### Browse the public App Store without an account

Run `python tools/warwin-sim.py app-store-search "Signal" --country US` on the
host, even with Warwin off. It queries [Apple's public Search API](https://performance-partners.apple.com/search-api)
and prints app names, developers, storefront prices and official listing links.
Open a link in a Windows browser for screenshots and details, or use
[Apple's iPhone App Store search](https://apps.apple.com/us/iphone/search) directly.
This does not unlock downloads, install apps, or sign the guest in.

For supported Apple services on Windows, [iCloud.com](https://www.icloud.com/)
offers [web access to Photos, Drive, Mail, and more](https://support.apple.com/en-us/105119)
in a Windows browser. That does not sign the Warwin guest in or provision apps.
Developers can also use [App Store Connect](https://developer.apple.com/app-store-connect/)
in a Windows browser to manage listings and TestFlight. That is separate from
running the TestFlight app inside Warwin.

## SwiftUI with Apple's SDK

The link-only SDK above cannot compile SwiftUI. This workflow uses the staged Windows x64
Swift 6.4.1 launcher (`../toolchain/run-swift.py`), CLANG64's `ld64.lld` and `llvm-libtool-darwin`,
and `rcodesign` from the [Windows toolchain](CREATE-ON-WINDOWS.md#before-you-start).
Download your own `Xcode_27.1.xip` from [Apple Developer Downloads](https://developer.apple.com/download/all/?q=xcode)
(Apple Account required). Keep the SDK local; it is not part of this checkout.

From the checkout in PowerShell, stage the SDK once:

```powershell
$sdk = '../cache/apple27'
& $py -B tools/ios-sdk-from-xip.py 'D:/path/to/Xcode_27.1.xip' $sdk
```

The tool streams only into `iPhoneOS.sdk`, `swift/iphoneos` and `clang` on NTFS; it does not
write a full unpacked Xcode or CPIO. Re-run the same command to resume an interrupted
`<output>.partial`, or to verify a completed tree against its SHA-256 manifest. `--cpio`
accepts an already unpacked `Content.cpio` instead. An already staged SDK with that layout
can be used directly.

With the guest running and unlocked, build, sign, install, launch and follow logs in one command:

```powershell
& $py -B -u tools/swift-ios-build.py examples/windows-swiftui-app --sdk $sdk `
  --run --vm $vm --log-contains VPhoneSwiftUI:
```

Open **Northern Ridge** and tap **Mark visited** to see the state change and emit a log.
Ctrl+C stops the log stream without closing the app; `--log-seconds` bounds collection.
Omit `--run` to build without a VM. The default output is `../build/windows-swiftui-app/`
with `VPhoneSwiftUI.app`, `VPhoneSwiftUI.ipa` and reusable `swiftpm/` scratch data.
The host signs ad hoc and vphoned prepares the IPA for the guest; this does not provision
an app for a physical iPhone.

For your own package, use a SwiftPM executable product with a SwiftUI `App` entry point.
An optional `Info.plist` in the package root overrides bundle metadata; set a unique
`CFBundleIdentifier`, and keep `MinimumOSVersion` (default `17.0`) consistent with `Package.swift`.
Set `CFBundleExecutable` or pass `--product` if there is more than one executable.
SwiftPM copyable resources are included and can be read through `Bundle.module`.
Xcode projects, Apple host macro plugins and `.xcassets` compilation are not supported.
For state with SDK 27, use `ObservableObject` with `@StateObject`, as in the example:
the SDK's `@State` macro requires an Apple host plugin.

On this host the example's SwiftPM command took **112.97 s** with an empty scratch directory
and **1.60 s** on the immediate unchanged build; signing and IPA packaging took **0.20 s**
and **0.09 s**, respectively. The 65,796-byte IPA was installed and confirmed foreground on
iOS 26.6.2 (23G90). The 1290×2796 list screenshot is in
`D:/warwin/dev/logs/swift/field-guide.jpg`.

## Limits

- The linker stubs do not supply Apple headers, Clang or Swift modules, asset compilers,
  provisioning, simulator slices, or guarantees about running on older iOS releases.
- For the xtool workflow, see [iOS app development on Linux](APP-DEVELOPMENT.md).
