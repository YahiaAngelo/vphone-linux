# Contributing

Find where your change belongs before you start. See the [documentation index](docs/README.md).

| Change | Where |
|---|---|
| Launcher, tools, docs | this repository |
| Machine model, SEP, USB, vsock, TCG performance | `qemu/` (fork of [qemu-vphone](https://github.com/YahiaAngelo/qemu-vphone)) |
| GPU protocol, resources, IOSurfaces, window | `reims-vgpu/` (fork of [vphone-linux's reims-vgpu](https://github.com/YahiaAngelo/reims-vgpu)) |
| Metal → Vulkan translation | `metal2vulkan/` (fork of [vphone-linux's metal2vulkan](https://github.com/YahiaAngelo/metal2vulkan)) |
| VM creation, firmware patches, vphoned | upstream [vphone-cli](https://github.com/Lakr233/vphone-cli) |

Fixes that are not specific to iOS guests are better sent to the upstream projects (QEMU or ChefKissInc/QEMUAppleSilicon,
reims-vgpu, metal2vulkan). The forks then pick them up.

## Ground rules

- **Never commit Apple material**: no firmware, IPSWs, ROMs, kernelcaches, dyld shared caches, VM
  images, or files copied out of a guest. No device identifiers either (ECID, serial number, UDID).
  `.gitignore` covers `vms/`, `dsc/` and `runs*/`, but check your diff anyway.
- **Test on a copy of your VM.** Make reflink copies (`cp -a --reflink=always`) and never run two
  VMs on one `Disk.img`.
- **Performance claims need numbers.** Give the workload, the tool (`tools/perf-apps.sh`,
  `tools/tap-latency.py`, `tools/scroll-bench.sh`, ...), before and after, and the host.
- **New tuning switches** default to upstream behaviour in code. Enable them in the host launcher
  (`tools/run-warwin.py` on Windows or `run-vphone.sh` on Linux) and document them in
  `docs/PERFORMANCE.md`.
- **Diagnostics** stay off unless an environment variable turns them on, and must not write
  unbounded files to `/tmp`.
- Shell scripts pass `bash -n`; Python scripts run on the system `python3`.
- Keep regression tests with their component. Run the affected check from the [validation workflow](.github/workflows/validate.yml); setup smoke tests live in `setup/test/`.
- Keep ad captures, VM screenshots, logs, and release ZIPs outside the source tree. A screenshot used to explain a feature belongs in `docs/screenshots/`, linked from its guide.
- Contributions to this repository are accepted under its MIT license ([LICENSE](LICENSE)); changes to
  a fork fall under that fork's license ([docs/LICENSING.md](docs/LICENSING.md)).

## Bug reports

Include:

- the Warwin commit and, if your checkout has submodules, `git submodule status`;
- host OS, CPU, GPU and driver;
- iOS version and vphone-cli version;
- the launcher's environment;
- the tail of the serial log and of QEMU's stderr.

Remove your ECID, serial and UDID before posting logs.
