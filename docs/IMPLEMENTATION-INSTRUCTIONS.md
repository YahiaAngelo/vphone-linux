# Hardware validation and implementation instructions

Use this guide to contribute a driver or hardware check when the maintainers cannot test your hardware. **A detected GPU, a working Vulkan device, and a verified Warwin setup path are three different results.** Report which one you observed.

## Current test coverage

| Test environment | Observed | Not yet verified |
|---|---|---|
| Windows 11 x64 VM with RTX 2060 passthrough | Windows reports an active NVIDIA driver; `vulkaninfo --summary` lists the RTX 2060 as a discrete Vulkan device. | Warwin’s proposed guided install, host-memory import on the selected device, and an iOS boot. |
| Linux x64 with Intel Arc (Meteor Lake) | `lspci` reports `i915`; `vulkaninfo --summary` lists the Intel Arc with Mesa. | Full Warwin launch and graphics acceptance. This does not validate an Intel Windows installer. |
| Windows x64 with AMD or Intel graphics | No matching Windows test device was inspected. | Installer launch and post-install Vulkan on real hardware. |
| Raspberry Pi 5 | Optional hardware, not exercised. [Raspberry Pi’s product brief](https://datasheets.raspberrypi.com/rpi5/raspberry-pi-5-product-brief.pdf) lists an Arm CPU and a VideoCore VII GPU. | Linux Arm64 doctor/build smoke, Vulkan extensions, and full emulation. Not a substitute for Windows GPU testing. |

The current [Linux setup guide](SETUP.md#1-what-you-need) documents an x86-64 baseline. Treat Raspberry Pi testing as an Arm64 portability experiment, not a supported runtime or FPS target.

## Implementation steps

1. **Collect a baseline.** Record the Warwin commit, OS version and architecture, GPU model, PCI vendor/device ID, driver version, and whether the machine is bare metal or uses passthrough. Run the probes below before changing the driver.
2. **Implement diagnosis first.** Add the check to the cross-platform Rust CLI, not to a second VM supervisor. Report distinct results for a missing vendor driver, missing Vulkan, software-only rendering, missing `VK_EXT_external_memory_host`, and a probe that cannot determine readiness. Test the structured report and recommended next action with sanitized fixtures. The same selected Vulkan device must satisfy the hardware and extension checks.
3. **Keep remediation platform-specific.** On Linux, print package names from the distribution’s supported repositories; do not install them. On Windows, resolve the exact GPU and OS from the vendor’s official source, with an official guidance link if the match is ambiguous. The planned installer flow must verify Authenticode and the expected publisher, obtain separate confirmation, and launch the vendor’s interactive installer. Fail closed if source, model, or signature cannot be verified.
4. **Enable installer launch per vendor only after a live pass.** Fixture tests may cover AMD and Intel before matching Windows hardware is available, but those vendors stay guidance-only. For a live pass, verify that declining the prompt changes nothing, then exercise the approved install on disposable hardware, complete any required restart, and rerun the probes. An existing working driver is useful baseline evidence, not proof that Warwin’s installer flow works.
5. **Open a focused PR.** Link this guide and include what changed, repro commands, before/after results, test output, and anything not run. A fixture-only contribution is welcome; it must not enable installer launch or claim hardware support. Keep unrelated fixes in a separate PR.

## Read-only hardware probes

Windows (PowerShell):

```powershell
Get-PnpDevice -PresentOnly -Class Display | Select-Object FriendlyName, Status
Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion
vulkaninfo --summary
```

Linux (including a potential 64-bit Raspberry Pi OS test):

```sh
uname -m
lspci -nnk -d ::0300
lspci -nnk -d ::0302
vulkaninfo --summary
```

On a Pi, the integrated GPU may not appear in `lspci`; use the Vulkan device report as the graphics probe. If `vulkaninfo` is missing, report that the probe was unavailable, not that Vulkan is unsupported. For rendering acceptance, inspect the full `vulkaninfo` device extension list for `VK_EXT_external_memory_host` on the **selected** device, then verify an actual Warwin render. See [troubleshooting](TROUBLESHOOTING.md) for why a Vulkan version alone is insufficient.

Share only the relevant lines. Remove hostnames, IP addresses, serial numbers, device UUIDs, guest identifiers, and credentials. Do not attach driver installers, guest files, Apple firmware, or VM images to the PR. Follow the [contributing rules](../CONTRIBUTING.md).
