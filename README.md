<h1 align="center">
  <img src="assets/warwin-hero.webp" width="920" alt="Warwin — real iOS on Windows. No Mac, WSL, or administrator access required.">
</h1>

<p align="center">
  <strong><a href="../../releases/latest">Download for Windows</a></strong>
  &nbsp;·&nbsp; <a href="docs/README.md">Documentation</a>
  &nbsp;·&nbsp; <a href="CONTRIBUTING.md">Contributing</a>
</p>

<p align="center"><sub>Warwin on Windows 11 · Development preview</sub></p>

## Getting started

1. Download and extract `Warwin-windows-x64.zip` from [Releases](../../releases/latest).
2. Open `Warwin.exe` and choose an iOS version. iOS 26.6.2 on iPhone 16 is the tested Windows default.

Use a Windows 11 x64 PC with a Vulkan GPU, current drivers, 16 GB of RAM, and about 60 GB of free space. Eight CPU cores are recommended. First setup downloads iOS from Apple and can take 2–3 hours. You can close Warwin and resume later.

## Using Warwin

- Use the window controls to navigate, lock, or capture the iPhone. See [mouse and keyboard shortcuts](docs/APP-DEVELOPMENT-WINDOWS.md#window-controls).
- Install [local IPA files](docs/MCP.md#local-ipa-installation) or [build and run your own iOS apps on Windows](docs/APP-DEVELOPMENT-WINDOWS.md).
- Use [MCP](docs/MCP.md) from Claude Code, Codex, omp, or OpenCode. `Warwin.exe --headless` starts a phone without a window.

Native Apple Account sign-in and App Store downloads are not supported. Keep the `phones` folder to preserve your virtual iPhones when updating.

## Source

| Path | What belongs there |
|---|---|
| [`app/`](app) | Windows launcher |
| [`setup/`](setup), [`tools/`](tools) | Phone creation, build tooling, simulator commands, MCP |
| [`qemu/`](qemu), [`reims-vgpu/`](reims-vgpu), [`metal2vulkan/`](metal2vulkan) | Emulator and graphics |
| [`tests/`](tests), [`examples/`](examples) | Integration regressions and sample apps |

See [build and architecture guides](docs/README.md#developing-warwin), [licenses and credits](docs/LICENSING.md), and the [vphone-linux guide](README.vphone-linux.md).
