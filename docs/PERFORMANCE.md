# Performance

The guest's arm64e code runs under QEMU's TCG, so speed comes down to three things:

- how fast translated code runs and finds its next block;
- how much work the guest asks for;
- how quickly the host GPU answers the guest's frames.

This page lists what was measured, what changed, every switch, and how to profile.

All numbers are from one host (i7-14700K, RTX 4080 SUPER, Fedora 44) with an iOS 26.6.2 guest on
8 vCPUs, measured during development. Other VMs and agents were often running on the host at the same
time, so treat them as indications, not benchmarks.

## Where the time goes

- **Indirect-branch lookups.** arm64e calls and returns are indirect branches (`BLRAA`, `RETAB`, ...).
  Every one of them ends a translated block in a lookup of the next one. Before the work below, these
  lookups took about a third of vCPU time (about 27 million per second during app launches).
  `VPHONE_LOOKUP_STATS=1` splits them by cause. In an app workload: returns 38.5%, direct branches to
  another page 34.8%, `BRAA`/`BR` 21%, `BLRAA` and similar 5%.
- **Softmmu TLB refills and page walks.** These took 15-25% of vCPU time. XNU issues ranged and
  broadcast TLB invalidations constantly (about 6-7 thousand TLB flushes per second at context
  switches), and QEMU turned most range flushes into full flushes.
- **Translation** took about 5-10%. It is quiet at idle. With QEMU's default 1 GiB code cache, normal
  use filled the cache and flushed it every few minutes (hence `TB_SIZE=2048`).
- **Guest work.** With iOS's default services, all 8 vCPUs were about 80% busy at rest. A split taken
  while paging the home screen: QEMU itself 60%, the guest kernel 15%, guest user code 24% (mostly
  SpringBoard and backboardd).
- **Serial app launches.** An app launch keeps only 2-3 of the 8 vCPUs busy: it is a serial chain
  running at TCG's single-thread speed.

## What was changed

### TCG (qemu-vphone, branch `vphone`)

Most changes have a switch, so each can be turned off for an A/B comparison.

| Change | Switch | Measured effect |
|---|---|---|
| Keep the jump cache across TLB flushes, and make it larger (from the upstream base) | | |
| **16 KiB target pages** and a **page-count range-flush check** | `VPHONE_TARGET_PAGE_BITS=14`, `VPHONE_TLB_RANGE_PAGES=1` | TLB fill/walk share of boot CPU 18% → 9.6%. Fills to unlock 1.3 → 0.59 billion. Range flushes escalated to full flushes 70M → 1.8M. Boot to vphoned 15-25 s faster, warm app switches 10-20% faster |
| Jump cache indexed by instruction within a page (A64's 4-byte alignment had left 16 of 64 slots per page usable) | | Conflict misses 13.5% → 4.9%, hash-table lookups 13.8% → 5.1% |
| Jump cache entries hold the TB's keys and code pointer: one cache line per hit | | Lookup group 36% → 33% |
| Lookup statistics (diagnostic) | `VPHONE_LOOKUP_STATS` | |
| **Checked cross-page links**: a direct `B`/`BL` to another page chains directly while the destination still maps to the same host address in the vCPU's softmmu TLB | `VPHONE_XPAGE_LINKS` | Lookups −34%. Guest code 29.6% → 34.8% of vCPU time |
| TB lookup state passed by pointer (a 16-byte copy stalled store forwarding) | | `helper_lookup_tb_ptr` 5.7% → 3.1% |
| A flushed page's jump cache entries are marked stale (an older generation), not emptied | | `qht_lookup_custom` 3.9% → 2.4% |
| USB HID: no unchanged reports at the guest's 24 ms idle rate | | About 1/5 vCPU less at rest (backboardd and the HID driver) |
| Range flushes past 4 pages bump the jump cache generation instead of marking each page | `VPHONE_JC_RANGE_PAGES` (default 4) | Marking loop 4.1% → 1.2% of vCPU time |
| `apple-gxf` no longer advertises BTI (no Apple core has it) | | Guarded-page checks (about 1.3%) gone |
| **Jump cache lookup at `BR`/`BLR`/`RET`** without the generic lookup helper: `1` inline in the generated code, `2` the same check in `helper_vphone_lookup_fast` with the TB's flags as constants (smaller code: 322 instead of 346 host bytes per TB) | `VPHONE_INLINE_LOOKUP` (default 2) | Guest code 42% → 50% of vCPU time; `tb_lookup_ptr` 10.2% → 3.4%; `helper_lookup_tb_ptr` 4.3% → 1.0% |
| **Return-address prefetch**: at each call, the generated code loads the return address's jump cache entry, so the return's lookup does not stall on a cache miss (38% of that lookup's time had been this miss). `2` inline, `1` through a helper, `0` off | `VPHONE_RET_PREFETCH` (launcher default 2) | QEMU's share of vCPU time while paging the home screen 47.8% → 44.6% |
| **Return-address stack**: each call pushes its return address and the block that call site last returned to on a 32-entry ring per vCPU; a `RET`/`RETAA`/`RETAB` whose target is the top entry jumps straight to that block, without the jump cache lookup, when the block is still valid (a per-vCPU stamp that every jump-cache generation, epoch, ASID switch and flush changes; not invalidated; same flags). Any other return takes the lookup. Checked by `tests/tcg/vphone-ras/` in the QEMU fork | `VPHONE_RAS` (default on, `0` off; `VPHONE_RAS_STATS=1` logs hit rates) | iOS 27 Duo, boot to unlock: 98.6% of returns hit. Under guestbench, QEMU's share of vCPU time 44.4% → 35.0% (`helper_vphone_lookup_fast` 9.6% → 5.4%, qht 2.5% → 0.5%); guestbench 4-9% faster at equal guest load; app switches and unlock (155-160 vs 159-166 s) no slower |
| **Cross-page link refill**: when a checked cross-page link misses because an address-space switch emptied the destination's code TLB entry, the slow way refills that entry from the jump cache, so the link hits again next time | `VPHONE_XPAGE_REFILL` (default on) | Cross-page slow ways 6.5% → 1.3% of lookups (guestbench), 10.3% → 2.3% (app switching) |
| **Indirect-branch cache**: each `BR`/`BLR`/`BRAA`/`BLRAA` (and zero-modifier forms) site keeps the block it last went to and jumps there when the target's code TLB entry still maps to that block's host address, the block is valid and its keys match; a valid slot is replaced only on every 8th miss to another target. Not used on cores with BTI. Checked by `tests/tcg/vphone-ibc/` | `VPHONE_IBC` (default on), `VPHONE_IBC_REPLACE` | 83-88% hit rate. With the refill: host cycles −2.7% ±1.2 at equal guest load (branchy phase −13%), lookup functions 11.3% → 6.1% of vCPU time |
| **DC ZVA in generated code**: the iOS kernel zero-fills every new page with `DC ZVA` (about 4.4M/s); it now writes the zeros through the normal store fast path instead of two C helpers, with the same fault address. Checked by `tests/tcg/vphone-zva/` | `VPHONE_INLINE_ZVA` (default on) | Host cycles −3.7% ±0.8, mmap phase −14% |
| **Acquire/release fences on x86 hosts**: upstream puts a fence before every release store and after every acquire load, which still lets `STLR;LDAR` reorder (a 2-vCPU litmus test saw forbidden outcomes in 1-6% of runs). Now one fence after each release store: about 20× fewer fences and no forbidden outcome. Checked by `tests/tcg/vphone-fence/` | `VPHONE_FENCE` (default 1, `0` upstream) | Correctness fix; speed within noise (−0.9% ±1.1) |
| **Larger minimum TLB size**: `CPU_TLB_DYN_MIN_BITS` raised from 6 to 10 (compile time). The softmmu TLBs no longer shrink to 64 entries under iOS's constant flushes. 12 made boot 13% slower | | QEMU's share of vCPU time 44.6% → 43.0% |
| **2 GiB code cache** (x86-64's maximum). iOS's boot alone generates about 5 GB of translated code. With 1 GiB the cache filled every ~3.5 minutes of use (14 full flushes in 49 minutes), and each flush retranslates everything the guest runs next | `TB_SIZE` (launcher, MiB, default 2048) | |
| **Neon float32 on the host's SIMD**: `FADD`/`FSUB`/`FMUL`/`FMLA`/`FMLS` (vector and by element) compute all lanes with SSE/FMA when the result is exactly softfloat's (inexact already raised, round to nearest, inputs zero or normal, results finite and not tiny); any other vector takes the per-lane path. Checked against softfloat by `tests/fp/vphone-f32-fast.c` in the QEMU fork | `VPHONE_FAST_F32` (default on, `0` off) | iOS 27 (iPhone Duo), app switching: floating point 11.1% → 5.7% of QEMU's time |
| **Native A64 floating point and Neon** (ported from Inferno `2eed395`): FP and Neon float instructions are emitted as host SSE/AVX/FMA instructions in the generated code, with the host's MXCSR following FPCR (rounding, flags folded into FPSR). Each op falls back to the helper where x86 and Arm can differ (NaN results, minimum-normal results, unordered min/max, out-of-range conversions), and the whole path is off while FPCR.FZ/AH/FIZ/NEP are set. Checked against the helper path by `tests/fp/vphone-native-fp` in the QEMU fork (644 forms × 22 FPCR settings, results and FPSR) | `VPHONE_NATIVE_FP` (default on, `0` off) | iOS 27 app switching: FP helpers 7.6% → 0.6% of QEMU's time; a mixed FP/Neon guest loop 5.7× faster |
| **No TLB flush on unchanged SPRR writes**: iOS 27 writes the Apple SPRR permission registers thousands of times a second, mostly with the value already held, and each write flushed every TLB of the vCPU (about 30% of all TLB flushes). Only a change of permissions needs the flush | | iPhone Duo guest benchmark (`tools/guestbench`, fresh boots): 6.62 s → 5.85 s |
| **Tile functions over extended-range attachments** (metal2vulkan): a tile function may now read and write a `BGR10_XR`, `BGRA10_XR` or `RGB10A8_2P_XR10` attachment, which its staging decodes to the `half` values Metal's tile memory holds and encodes back. iOS 27's lock-screen poster renderer (`MercuryPosterExt`) downsamples its wallpaper this way; its refused pipeline made it retry about 20 times a second | | `MercuryPosterExt` from about 92% of a guest CPU to none; an idle iPhone Duo guest from about 3 busy CPUs to about 1.1 |
| **Jump cache generations per address space and per bucket**: every TLB flush used to mark the whole jump cache stale, so each entry had to be checked against the TLB again, and an ASID switch (about 550 a second per vCPU) is such a flush. Now an ASID switch only changes the address space: entries filled under an ASID are current again when it returns, unless a TLB invalidation came in between. A page flush starts a new generation of the page's bucket (one store) instead of marking its entries, so range flushes up to 512 pages no longer reset the cache | `VPHONE_JC_RANGE_PAGES` (default now 512) | Stale rechecks 52% → 37% of slow lookups. iPhone Duo guest benchmark: 5.87 s → 4.76 s (−19%); boot to unlock about 205 s → 182 s |
| **Broadcast TLB flushes as a barrier**: XNU broadcasts TLB invalidations (`TLBI ...IS`) thousands of times a second, and QEMU synchronized each one with an exclusive section, which stops every vCPU (43-74 ms of every second under load, invisible to CPU profiles). Now each vCPU flushes its own TLB from its work queue and the source waits for them; only when one is late (1 ms) or another exclusive section is pending does it fall back on the exclusive section. The old barrier mode gave up instead of falling back, and on iOS 27 that let vCPUs run with stale TLB entries (a boot that never drew its UI) | `QEMU_TLB_UNSYNCED` (launcher default 2; 0 = an exclusive section per flush), `VPHONE_TLB_BARRIER_US` | iPhone Duo guest benchmark: 5.38 s → 4.81 s; boot to unlock 189-197 s → 171-187 s |
| The barrier waits only for vCPUs that are running guest code: a halted or stopped vCPU runs its queued flush before it runs guest code again, so waking it and waiting for it only cost time (at rest, 7% of backboardd's time was this wait) | | Barrier wait at rest 3.6% → 0.95% of QEMU's time; guest benchmark unchanged at low load, up to 15% faster with a busy guest |
| **Invalidating code no longer empties every jump cache**: ARM64 translations are position-independent, so when the guest reused memory that held code, QEMU emptied every vCPU's whole jump cache (131,072 entries each) to drop the stale translation: 8.3% of QEMU's time while switching apps. Now each vCPU starts a new jump cache epoch at its next lookup, and an older entry is used again only after its translation has been checked to be still valid | `VPHONE_JC_LAZY_INVAL` (default on; 0 = empty the caches) | iPhone Duo app switching, 3 fresh boots each: first Calendar launch 22.6 / 42.9 / timed out s → 12.7 / 19.6 / 17.4 s; time over the switches 258-374 s → 238 s |

Tried, and left off by default:

- **WFE that waits** (Inferno `a5620ce`, ported on the fork's `vphone-wfe` branch): WFE halts the vCPU until
  SEV, an interrupt, the event stream or a store to the monitored address. On this 28-thread host with 8
  vCPUs it saved nothing: idle QEMU CPU 731 s vs 684 s per 120 s with it off, 60% more context switches.
  The guest's busy vCPUs are background work, not lock spinning. Its statistics (`VPHONE_WFE_STATS=1`,
  fork branch `vphone-wfe2`) say why: an iOS 27 guest runs ~14,000 WFEs a second, 40% return at once,
  and the rest wait about 11 us on average. XNU's timer event stream fires every few microseconds,
  and even without it (`VPHONE_WFE_EVSTREAM=0`) the store that releases the lock comes within
  microseconds. A vCPU thread's sleep and wakeup cost about as much as that spin. It may help on a
  host with fewer cores than vCPUs.

- **`QEMU_TLB_UNSYNCED`** (relaxed broadcast TLB flushes). Six app-switch sweeps per mode gave the same
  latencies within noise. Settings scrolling: 31.4 vs 30.5 frames/s. The synced flush is not the
  bottleneck.
- **Pinning to P-cores** (`VPHONE_CPUS`): no measurable change in an A/B. It stays on, because a TCG
  thread on an E-core is slower.
- **Pinning each thread** (`tools/pin-threads.sh`: one vCPU per physical P-core, GPU threads on the
  siblings, the rest on E-cores): no difference on the Settings scroll. It is kept for experiments.

All four rows above together: host cycles −6.8% ±0.8 and host instructions −11.0% ±0.7 for the
same guestbench work (`VPHONE_MARK` metric, vCPU threads pinned, 27 runs per arm, equal guest load);
guestbench 3.73 s vs 4.00 s. Boot to unlock unchanged (151-158 s); app switching not yet remeasured.
Pinning the vCPU threads (`tools/pin-threads.sh`) alone brought guestbench from 4.4-4.9 s to 4.0-4.2 s;
the launcher does not pin yet.

Next candidates, from the profiles: CAS and LSE atomics inline (now C helpers, about 2.5% of vCPU
time); an ASID-tagged softmmu TLB, so a context switch costs no full flush.

### Guest settings

See [ADVANCED.md](ADVANCED.md#background-services):

- **Disabling background services** cut idle guest CPU from 92-104 to 32 CPU-seconds per 20 s.
  Before that, SpringBoard was starved: 0 frames during swipes, and widget renderers killed by
  FrontBoard's watchdog.
- **Display scale** ([ADVANCED.md](ADVANCED.md#display-scale)): 2x needs 2.25x fewer pixels than 3x,
  and 1x about 9x fewer. In Settings scrolling the frame rate barely changed (36.6 → 37.9 frames/s
  average, 56 → 66 peak), but vCPU load fell from 50-60% to 40%.
- **A 1x width that is a multiple of 32** (`448x932`, not `430x932`; `ALIGN32=1 tools/set-scale.sh`), at the cost of the device's own layout: iOS picks it by the exact point size (see [ADVANCED.md](ADVANCED.md#display-scale)). NVIDIA's linear images need
  128-byte rows. At 430 pixels (1720-byte rows) iOS's full-screen surfaces were shadow-copied in and
  out, about 10 screens per frame; at 448 they are aliased. Copies fell from about 246 million to
  1.3 million texels per 30 s at idle.
- **Reduce Motion** and **Reduce Transparency**.
  On Windows at 1x (final-1, iOS 26.6.2), one pass each with Reduce Motion off and on
  (`warwin-sim.py ui reduce-motion`) showed no speed gain. Settings launched in 8.6 s with it off
  and 12.3 s with it on, with 147 and 170 guest frames. The app switcher took 48 and 55 frames.
  Evidence: `D:/warwin/dev/logs/idle-smart3/motion.log`.

#### Windows guest service follow-up

Keep the existing `trimmed` profile as the starting point, not the untrimmed
guest. It already disables analytics reporting, most Siri/intelligence jobs,
and Photos background analysis. More overrides are not automatically cheaper:
[upstream's service tests](https://github.com/Lakr233/vphone-cli/blob/main/Research/Guest/service_trimming.md)
found that removing `siriactionsd` breaks App Intent widgets and Control Center
controls; disabling `sleepd` or `generativeexperiencesd` starts a retry loop;
disabling CommCenter prevents the screen from sleeping; and disabling `cloudd`
increases retry writes. `audioclocksyncd` was already tested on trimmed iOS 26
upstream: stopping it saved no measurable host CPU.

Do not infer Store compatibility from the app reaching the foreground.
The [Windows control guest](APP-DEVELOPMENT-WINDOWS.md#diagnose-app-store-connectivity)
reported Cannot Connect with three Store daemons disabled by `trimmed`.
Upstream's `app_store` group is meant for templates that remove those apps.
Its [Store service allowlist](https://github.com/Lakr233/vphone-cli/blob/main/Research/Guest/installd_and_store_download_repair.md#store-services-built-in-app-placeholder-downloads)
repaired built-in app downloads on iOS 27.1, not Apple Account sign-in or
third-party storefront use on this iOS 26.6.2 guest.

Do not bypass `setup.status`'s `data_migration_done` check to make first-run setup
look faster. Setup Assistant is skipped after migration, and `launchctl disable`
overrides take effect at the next boot; moving the existing `trimmed` request
earlier within that setup boot would not remove the work from that boot.
Upstream [avoided the Setup Assistant respring](https://github.com/Lakr233/vphone-cli/blob/main/Research/Guest/setup_assistant_skip.md#the-first-boot-after-a-restore)
by calling `setup.skip` *during* data migration, then waiting for migration to
finish. That would skip a restart, not migration itself. Treat it as a
first-boot experiment on a fresh restore, not a normal-boot optimization;
the Windows creator's current ordering stays unchanged without that A/B.

Writing `serial=0` to the stopped phone's NVRAM is not a stock Windows A/B:
`tools/windows_vm.py` runs `nvram-autoboot.py --auto-boot true` before starting
QEMU, which clears the saved `boot-args`; the installed LLB still supplies
`serial=3 -v debug=0x2014e`. Discarding the host's serial output would not stop
the guest from emitting it and would remove the normal panic diagnostic.

On a fresh stock `final-1` boot (iOS 26.6.2, `trimmed`, 448×932), vphoned
answered at 68.65 s and the guest was unlocked at 152.28 s. Three warmed
5-second idle windows used 0.56 / 0.61 / 0.44 host QEMU cores. In vphoned's
process deltas, `backboardd` used 0.15–0.19 guest cores and SpringBoard
0.06–0.09. The `vphoned` counters (0.26–0.28) include the work of the
`processes.list` calls themselves. `launchd` was at 0.01 core when in the
top six. In Settings, `siriactionsd` used 0.15–0.32 guest cores; that does
not make it safe to remove. During Home paging, the largest counts were
SpringBoard (1.42–1.57) and `backboardd` (0.63–0.69), not optional services.
The boot log between the end of iBoot's own serial output and the first
launchd message was 27,414 bytes (348 lines).

| Stock sweep | Settings / Home (fps) | Settings / Home gap95 (ms) | Other host CPU, Settings / Home (cores) |
|---|---|---|---|
| 1 | 16.1 / 25.1 | 1553 / 711 | 4.08 / 3.98 |
| 2 | 35.8 / 26.1 | 645 / 889 | 3.86 / 3.94 |
| 3 | 38.6 / 25.9 | 5240 / 1324 | 3.71 / 3.93 |

This is a loaded-host reference, not a quiet baseline or proof of a regression.
Build processes, including Swift, were suspended immediately before the
sweeps, but Windows was still busy. Raw per-run guest and host counters, host
process CPU samples, build suspensions and the executable SHA-256 are in
`D:/warwin/dev/logs/perf/baseline-tune2/clean-*`. The preceding `recovered-*`
run encountered competing disk I/O at boot and is not a cold-boot measurement.

A disposable copy-on-write clone (same QEMU, 1×, Liquid Glass on, Reduce
Motion off) answered at 56.56 s and unlocked at 156.60 s. After unlock,
`services.list` reported 544 launchd entries, 173 with a PID; the
`trimmed` profile owned 131 disabled entries and none were still running.
Over the next 32.5 seconds, sampled guest CPU was 7.46 cores; `dasd`
(0.59), `modelcatalogd` (0.57), `momentsd` (0.46), `healthd` (0.44),
`audiomxd` (0.43), and `mobileassetd` (0.42) were the largest named users.
At 600 s after vphoned startup, three 20-second idle windows used
0.48 / 2.04 / 1.99 host QEMU cores; guest activity rose from 0.30 to
1.70 and 1.87 sampled cores as scheduled work and widgets ran.
No launchd job with a PID in both inventories changed PID, and the
12-second idle unified log had 290 lines with no `launchd` rows. This
does not exclude short-lived work between the snapshots.

| Scratch stock sweep | Settings / Home (fps) | Settings / Home gap95 (ms) | Other host CPU, Settings / Home (cores) | Guestbench (s) |
|---|---|---|---|---|
| 1 | 24.9 / 23.7 | 849 / 989 | 1.04 / 0.88 | 8.496 |
| 2 | 51.8 / 38.9 | 4589 / 557 | 0.81 / 0.88 | 8.146 |
| 3 | 52.5 / 36.2 | 4539 / 856 | 0.90 / 0.94 | 8.222 |

Screenshots verified Settings, Safari loading `example.com`, Photos'
library, and the Home Calendar widget. Home Weather rendered a
**Weather Unavailable** tile with `weatherd` disabled. The Today-view
gesture did not leave Home, so its widgets were not verified. The App Store
opened, but the requested product page showed **Cannot Connect**.

Evidence: `D:/warwin/dev/logs/guestlean/A-*`. These are control runs only,
not an A/B. No further service or preference is enabled by default.

### Host GPU

- **Lock the GPU and memory clocks** ([ADVANCED.md](ADVANCED.md#host-gpu-clocks)), again after every
  host reboot. The bursty load otherwise keeps the GPU at idle clocks (210 MHz). Guest GPU work went
  from 420 µs to 140 µs (median), and the window's draw from about 3 ms (2960 µs) to 388 µs.
- The metal2vulkan fork keeps 256 released pipeline variants instead of 16 (`M2V_KEPT_PIPELINES`).
  With 16, paging between two home-screen pages created 231 `VkPipeline`s and 244 shader modules in
  26 s.

Open on the GPU side:

- **Icon churn.** SpringBoard deletes and recreates about 300 GPU resources per home-page swipe. Each
  delete waits behind the task queue's encodes (p90 3.4 ms).
- **Shadowed textures.** IOSurfaces whose rows are not a multiple of 128 bytes are still shadow-copied
  in and out on each use. At 1x with a 448-pixel width, the full-screen surfaces no longer are.
- **Shader compiles.** iOS's Metal binary archives have no AIR slice for the paravirtual GPU, so
  shaders are compiled on first use in each boot: 12-113 ms each. They are cached within a boot.

On a Windows host (RTX 3060, driver 610.88, measured 2026-11-26):

- metal2vulkan's in-place check of textures over host pages had no Windows path, so every such
  texture was a shadow (copied in and out on each use), whatever its row pitch. The check now maps
  its pages with `VirtualAlloc`; it passes for pages imported by pointer (reads, renders, shader
  writes) in 0.26 s. NVIDIA's Windows linear images lay rows 128 bytes apart and Windows has no
  DRM-modifier images: at 3x, the guest's 1290-pixel `RGBA16Float` surfaces (rows 10368 bytes, seen in
  the log) go in place, and `BGRA8` ones padded as those are (5184 bytes) stay shadows: the
  driver's rows are 5248. A width that is a multiple of 32 pixels (`1344x2796`, 448 points) puts
  both in place.
- Without locked clocks the GPU stays at P5 (300-870 MHz graphics, 810 MHz memory, PCIe gen 2)
  while the guest draws 10 frames/s. `REIMS_VGPU_LOW_LATENCY_BOOST=1` asks the driver for higher
  clocks without admin rights (below).
- The shader cache and pipeline records live under `$HOME/.cache`, or `%LOCALAPPDATA%` where `HOME`
  is unset: launch from one environment, or each boot starts with a cold cache.

### Current state

Settings scrolling now runs at about 60-68 frames/s on average (about 37 before the TCG work above),
with occasional 50-110 ms stalls: guest CPU work at emulated speed.

Where vCPU time goes while scrolling Settings (per guest process, from the recipe in
[Per-process profiles](#per-process-profiles)): the Settings app about 35%, backboardd about 23%,
SpringBoard about 6%, MTLCompilerService about 4%. In every process roughly half of the time is QEMU
overhead (lookups, TLB refills, helpers) rather than translated guest code.

### Windows host (2026-11-27)

Ryzen 7 5800X (8 cores, 16 threads), RTX 3060 (driver 610.88), Windows 11, iPhone17,3 on iOS
26.6.2 with 8 vCPUs and the `trimmed` service profile. One fresh boot per arm, measured with
`tools/warwin-bench.py --runs 3 --ready-after 600 --guestbench 3` after 10 minutes, the window
visible, and every build process on the host suspended. Medians of 3 runs; single runs vary by up
to 2.5x (the first Settings scroll of a boot is the slowest), so read small differences as noise.

| Arm | Settings scroll (frames/s) | Home paging (frames/s) | guestbench (s) | vCPU cores, scrolling |
|---|---|---|---|---|
| A. Old Windows launcher, 3x | 8.8 | 6.3 | 13.7 | 5.8 |
| B. + the TCG switches `run-vphone.sh` sets (they had never reached QEMU on Windows), 3x | 29.5 | 21.9 | 10.7 | 3.7 |
| C. + Windows fixes below + metal2vulkan in-place textures on Windows, 3x | 23.1 | 19.1 | 7.9 | 2.3 |
| D. C + `REIMS_VGPU_LOW_LATENCY_BOOST=1`, 3x | 24.4 | 24.5 | 7.6 | 2.5 |
| E. D on a `-march=x86-64-v3` ThinLTO build | 24.5 | 23.5 | 7.7 (1 clean run) | 2.3 |
| G. D at 2x (860x1864) | 40.6 | 28.4 | 8.1 | 2.6 |
| H. D at 1x, width rounded to 32 (448x932) | **50.7** | **31.5** | 8.0 | 2.9 |
| I. H, Liquid Glass on (the default), 2026-11-27 | 47.5 | 23.0 | 7.9 | 2.6 |
| J. I with Liquid Glass off (`warwin-sim.py ui liquid-glass off`) | 31.6 | 30.9 | 7.7 | 2.3 |

- **Liquid Glass off** (I/J: one fresh boot each, back to back on the same build; logs and the
  per-run tables in `D:/warwin/dev/logs/liquidglass/ab/`). Off is Reduce Transparency
  (docs/APP-DEVELOPMENT-WINDOWS.md). It does not make the guest faster overall. GPU time per frame
  falls by a quarter (0.75 to 0.57 ms scrolling Settings, 0.79 to 0.59 ms paging Home), but the
  GPU is not the limit at 1x. Home paging rose from 23 to 31 frames/s (gap p95 857 to 666 ms).
  Settings scrolling fell from 47.5 to 31.6 frames/s in both later runs (50.9/47.5 on, 32.5/31.6
  off), with less vCPU time (2.25 against 2.6 cores) and guest busy time (1.1 against 1.5). Its
  gap p95 was 974 against 1149 ms. QEMU used 2.5 against 3.1 cores scrolling and 4.0 against 3.7
  paging; guestbench is unchanged. This is one pair only, so read it as noise-level except the
  GPU time and the Settings drop, which held in every run.
- **The TCG switches** were exported only by `run-vphone.sh`; the Windows launcher and its
  supervisor (`tools/windows_vm.py`) now share `qemu_env()` from `tools/run-warwin.py`, which sets them.
- **Windows fixes in QEMU:** the stdio chardev's input thread retried zero-byte reads of `NUL`
  forever (0.4-0.8 of a host core; `chardev/char-win-stdio.c`); `os-win32.c` opts the **process**
  out of execution-speed and timer-resolution throttling. It also raises the main-loop thread
  above normal priority (a 1 ms wait overshot by 12 ms on average under load, 0.4 ms after;
  `VPHONE_MAIN_LOOP_PRIORITY=0` reverts only the priority change). `get_clock()`
  multiplies instead of a 128-bit division on QPC's 10 MHz (`include/qemu/timer.h`). Idle QEMU
  CPU fell from about 3 cores (A) to 0.3-0.5.
- **No separate efficiency tier on the Ryzen 7 5800X:** `GetSystemCpuSetInformation` returned
  `EfficiencyClass=0` on all 16 logical processors (eight physical cores). Preferred-core
  scheduling ranks differ, but they are not separate performance/efficiency cores.
  Evidence: `D:/warwin/dev/logs/idle-smart/topology.json`.
- **A minimized iPhone window pauses the VM** (`tools/windows_vm.py`, QMP `stop`/`cont`). On final-1
  at 1x, idle QEMU used 0.56-0.78 of a core over 60 s windows while shown, and 0.001-0.002 while
  minimized. After 10 min 55 s paused, the guest rendered and vphoned answered with no panic, and
  the guest clock was 654 s behind until the supervisor's `time.clock` offer, added after this run.
  A later 2-minute pause was corrected within 4 s of restore.
  Evidence: `D:/warwin/dev/logs/idle-smart3/` (`pause.log`, `restore3.log`, `clockfix.log`).
- **From 3x on, the frame rate was bound by the GPU reading guest memory.** A trace
  (`REIMS_VGPU_TRACE`, `tools/vgpu-trace-analyze.py`) of a warm Settings scroll at 3x: about 10
  command buffers per frame on one serial queue, busy 70% of the time, while every present imports
  the 28.9 MB 1290x2796 RGBA16F frame surface from guest memory; `nvidia-smi dmon` showed the SMs
  66% busy with device memory at 5-9% and 6.7 GB/s of PCIe reads. Host thread wakes (1-40 µs) and
  the BQL (1.7 µs average wait) were not the limit. Fewer pixels moved it: 2x and 1x above.
- **The `-march=x86-64-v3` ThinLTO build did not help:** E matched D. The remaining 0.5-0.7 s
  gaps in those runs are guest-side (the host was idle for most of each gap).
- **Guest surfaces in VRAM under TCG.** The guest sends almost no PVG coherence commands, so
  QEMU now feeds its TCG dirty-page log to reims-vgpu's dirty source, as KVM's is
  (`hw/display/apple-gfx-dirty.c`; `VPHONE_TCG_DIRTY=0` turns it off, `VPHONE_TCG_DIRTY_STATS=1`
  counts). With `REIMS_VGPU_EXACT=host_page_textures` reims-vgpu then keeps textures in VRAM and
  recopies only the pages the guest wrote. Each present also samples the texture the guest drew
  into instead of importing the frame surface again (`REIMS_VGPU_PRESENT_SHARE`, on by default on
  Windows). Same method as the table, medians of 3:

  | Arm | Settings (frames/s) | Home (frames/s) | gap95 Settings / Home (ms) | window GPU (ms/frame) | idle QEMU cores |
  |---|---|---|---|---|---|
  | 3x, dirty log only | 25.6 | 24.5 | 1307 / – | – | – |
  | 3x, + `host_page_textures` | 40.3 | 26.7 | 606 / 647 | 1.65 | 0.49 |
  | 3x, + present sharing (one traced diagnostic run) | – | – | – | 0.10 | – |
  | 2x, + `host_page_textures` | 47.2 | 44.5 | 1395 / 817 | 0.83 | 0.33 |
  | 1x, default | 55.4 | 43.1 | 708 / 617 | 0.62 | 0.41 |
  | 1x, + `host_page_textures` | 51.5 | 33.1 | 938 / 912 | 0.40 | 0.38 |

  At 1x the host is mostly idle and the guest is the limit, so the page harvests (up to ~300/s,
  0.4-0.5 ms each) only add latency. `tools/run-warwin.py` therefore sets `host_page_textures`
  only when the phone's display is 2x or 3x. With present sharing, a traced 3x Settings scroll
  spent 11.4 ms of GPU time per guest frame (24.9 ms before) and the host was idle 63% of the
  time: at 3x the guest is now the limit too.

The Windows launcher now defaults to everything in arm H except the scale, which belongs to the VM:
`setup/warwin.py VM --scale 1 --align32` (or `--scale 2`, sharper text in the window at
about 47 frames/s) changes it.

**QEMU profile-guided optimization (PGO).** A separate 1x A/B with a fresh boot per arm,
the same GPU archive, builds suspended, and 600 s of vphoned warmup gave:

| Build | guestbench median (s, 5 runs) | Settings scroll (frames/s) | Home paging (frames/s) | QEMU cores, idle |
|---|---:|---:|---:|---:|
| Stock | 7.842 | 49.6 | 32.0 | 1.01 |
| Clang IR PGO | 6.993 | 59.1 | 39.6 | 0.32 |

Settings and Home are medians of three sweeps. All ten guestbench checksums matched and
both builds reached unlock. Settings' p95 of the per-second worst frame gap increased from
626 to 982 ms, so higher throughput did not eliminate stalls. The guest and other host work
were lighter in the PGO UI runs; the idle and UI deltas are observations from single boots,
not attributable solely to PGO. Median guestbench background load was 0.35 → 0.41 guest cores.
In a separate 15 s winprof sample at rest after the sweeps, QEMU used 0.50 cores in both builds.

A second A/B on the merged tree (input and GPU residency work in, same method, `scripts/ab.py`
in the workspace) confirmed the CPU gain but not the UI one:

| Build | guestbench (s) | Settings (frames/s, runs) | Home (frames/s, runs) | Settings gap95 (ms, runs) |
|---|---:|---|---|---|
| Stock | 8.17 | **57.3** (30.2 / 57.4 / 57.3) | **40.4** (34.8 / 40.4 / 44.2) | 599 (1318 / 449 / 599) |
| Clang IR PGO | **6.74** | 53.6 (36.3 / 56.5 / 53.6) | 35.9 (34.6 / 42.8 / 35.9) | 875 (875 / 632 / 979) |

PGO made guest CPU work 10-17% faster in both A/Bs, but scrolling was no faster, and Settings'
median worst gap was higher both times (626 → 982, 599 → 875 ms; the runs overlap). Warwin.exe
therefore ships the stock build; `tools/package-app.py --qemu OUT/qemu-pvg-pgo-use/qemu-system-aarch64.exe`
packages the PGO one.

For a controlled comparison, use one source checkout and one output root (`--tree TREE --out OUT`)
for the stock, training (`--pgo gen`) and optimized (`--pgo use`) builds. Link all three against
the same reims-vgpu archive. For a fresh output root, build `rvg` there first or point
`OUT/pkgconfig/reims-vgpu.pc` at a fixed copy of the archive and the matching headers.

Launch `OUT/qemu-pvg-pgo-gen/qemu-system-aarch64.exe` through `WARWIN_QEMU` with `LLVM_PROFILE_FILE`
set to an absolute `qemu-%p.profraw` path. Exercise boot, unlock, Settings, Home and guestbench,
then shut down through the guest (`setup/warwin.py VM --stop`) so QEMU writes its counters. Merge
with the same Clang toolchain's `llvm-profdata merge -o OUT/qemu.profdata <raw profiles>`, then
build `--pgo use` for `OUT/qemu-pvg-pgo-use/`. LLVM identifies static functions by source path
as well as name, so keep the checkout at the same path between training and rebuilding. Retrain
after changing the compiler, checkout layout or hot TCG code; do not suppress mismatch diagnostics.

**TCG translation arena (Windows/x86-64).** The graphics launcher already sets `TB_SIZE=2048`
MiB. Larger values are silently clamped: x86-64 chains TBs with a signed 32-bit relative jump.
Ordinary guest TLB invalidations and ASID switches do not flush this arena. They change address
translations and jump-cache validity. Full flushes come from arena exhaustion, restoring RAM
from a snapshot, or the SEP boot-monitor handoff. Keep the latter two correctness flushes.
`info jit` separates TB flushes, physical TB invalidations, and TLB flushes. Its TB count is
the current region tree, not a lifetime generation count or a count of still-executable TBs.

An archived Windows training run (`final-1`, `normal-35`) recorded 11.59 million translation
calls, three capacity flushes and 500 physical TB removals across boot and the warmed workload.
These are lifetime counts, not time measurements. Raw counter extraction:
`D:/warwin/dev/logs/perf/tbcache/archived-counts.txt`.

**Windows capacity A/B (`final-1`, 1x, Liquid Glass on).** One fresh boot per size,
same instrumented QEMU, builds suspended, 600 s warmup from vphoned startup. UI and
guestbench figures are medians of three runs per boot; boot times are from QEMU process
start. Counts are cumulative through the stated checkpoint.

| Checkpoint or metric | 2048 MiB (default, `normal-90`) | 1024 MiB (`normal-91`) |
|---|---:|---:|
| vphoned healthy / unlocked | 82.95 / 124.76 s | 71.84 / 147.58 s |
| Capacity flushes / overflow requests at unlock | 1 / 1 | 6 / 6 |
| Capacity flushes / overflow requests at workload end | 3 / 3 | 14 / 14 |
| Physical TB removals / translation calls at workload end | 144 / 11.53M | 68 / 22.99M |
| Translation share of QEMU process cycles through unlock | 9.5% | 13.6% |
| Settings scroll / Home paging | 43.3 / 28.2 fps | 45.4 / 28.2 fps |
| guestbench total | 7.771 s | 8.344 s |

Keep 2048 MiB. The smaller arena flushed more in this pair and made nearly twice
as many translation calls. It reached vphoned sooner, but needed two unlock
fallbacks that the default arm did not. The Settings difference was within the
spread of passes at either size. One boot per arm does not establish a repeatable
timing difference.

**Persistent translation caching: no-go.** At the default size, translation used
9.5% of QEMU process cycles through unlock and 1.9% in the subsequent UI/guestbench
interval after Calendar foregrounding. These shares include probe overhead and do
not measure critical-path time or cross-boot reuse. Calendar was already running
in both arms, so its foregrounding did not measure cold app launch. A guest page
hash alone cannot identify reusable host code: translation flags, page permissions,
write invalidation and process-local helpers/chaining relocations still matter.
Do not load executable cache records or bypass invalidation. Revisit only if a
non-executing cross-boot hit-rate study on the startup path shows enough recoverable
time to cover lookup, validation and relocation. Raw phase and workload JSON:
`D:/warwin/dev/logs/perf/tbcache/ab-2048-1024/`.

**Restore USB/IP (not the normal boot path).** In a 64 MiB loopback mux transfer paced at
12.1 MiB/s, both exporters sustained that rate; Python used 31.7% of one host core, Rust 11.3%.
This rules out a throughput gain from the exporter alone at that tested mux rate, not a CPU
savings. In a separate earlier real-guest comparison, sending the 232.8 MB restore ramdisk took
305 s with Python and 175 s with Rust. That Rust run stopped waiting for RestoreOS USB to enumerate,
so the ramdisk result was not a completed-restore speedup. Raw timing records:
`dev/logs/perf/rustport/rustport-mux-ab.txt` and `dev/logs/perf/rustport/rustport-restore-ab.txt`.
After the reset-acknowledgement and stage-rediscovery fixes, the native exporter took a scratch
phone through DFU → recovery → recovery → RestoreOS (05ac:12ac) to `Restore Finished` in 24 min 9 s
(ramdisk 173 s); it is now the Windows default (logs `dev/logs/UsbVerify-evidence/`).

#### Windows startup and fast resume

The normal app has a six-second display-selection countdown (Enter skips it), then calls
`setup/warwin.py`. In six packaged logs (`normal-59/60/72/76/80/81`), the supervisor opened
`qemu.log` 0.67–0.79 s after creating `launch.json`; neither supervisor setup nor the app's
progress polling explains a minute-long wait. The launcher waits for vphoned, unlocks, then
checks the persisted app-launch watchdog and guest network settings. Ordinary boots with these
already set do not restart SpringBoard or run network setup. App session logs do not timestamp
individual lines, so use a timed start to split guest boot from unlock.

On runs `normal-59` and `normal-81` repeated Home presses in `screen.unlock` timed out and
the QMP touchscreen swipe did not dismiss the Lock Screen. Vphoned's bottom-edge swipe then
worked. The Windows path now tries that gesture as soon as the passcode-free Lock Screen is
lit and keeps Home and the other input paths as fallbacks. The existing optional `trimmed`
profile reduces writes and idle load; upstream's iOS 26.6.2 measurements did not establish a
boot-time gain. Do not disable more jobs by default: the
[upstream service measurements](https://github.com/Lakr233/vphone-cli/blob/main/Research/Guest/service_trimming.md)
document launchd retry storms, broken widgets, and failed app launches after disabling some
dependencies.

Measured 2026-11-27, packaged QEMU, final-1 at 1x, three cold starts per arm, interleaved
(script and logs in `dev/logs/perf/bootfast/`):

| Arm | vphoned up (s) | unlock (s) | whole launcher (s) |
|---|---|---|---|
| Home presses first (before) | 73.7 / 70.1 / 70.8 | 66.8 / 42.8 / 88.1 | 143.8 / 114.7 / 343.1 |
| Edge swipe first (after) | 82.9 / 65.7 / 58.2 | 34.5 / 64.5 / 74.5 | 119.1 / 131.9 / 134.6 |

The change did not measurably shorten unlocking (medians 66.8 vs 64.5 s): the minute after
vphoned is up is SpringBoard still starting inside the guest, not the launcher's input path.
One "before" start spent 182 s in the network check (an outlier not seen again). A start
takes about 2 min either way, half of it booting iOS to vphoned.

**Do not attempt `savevm` or migration on a normal phone.** QEMU's `apple-gfx.c` registers an
explicit migration blocker for the reims-vgpu display; the live renderer and guest GPU object
state have no checkpoint here. `virtio-vsock-uds.c` marks userspace vsock unmigratable because
its active connections are host sockets. These prevent both an internal snapshot and migration
to a file. The launcher also uses raw NVRAM, disk and SEP storage, not block devices that can
store an internal snapshot. An external migration stream would need the exact matching state
of all these writable backing files.

The machine's mutable Apple AES, BDIF and underlying vUSB state do not have VMState definitions;
the VirtIO vUSB wrapper's VMState is not a substitute. SEP mailbox, SEP storage and the AVP RTC
do have VMState, as do the normal xHCI controller and HID devices, but restoration of the whole
machine remains untested. `x-ignore-shared` omits RAM from the stream, not devices. It requires
the same RAM contents at restore; QEMU's current `memory-backend-file` rejects native Windows
(`backends/hostmem-file.c`). Safe fast resume needs device state and renderer restoration,
vsock reconnect/reset semantics, and matching, atomic disk state before testing on a scratch phone.

Keeping the original QEMU process live (optionally pausing its guest CPUs) retains that state
without serialization and avoids a cold boot when reopening Warwin. A background launch at
login would move the boot off the interactive path, not make it faster. Either approach retains
host memory and GPU resources, and neither survives process exit or a host reboot.

#### Phone creation time (2026-11-27)

`setup/create-phone.py` now prints each step's wall time and appends it to `VM/.create-times`.
Scratch phone `fs1` on this host (logs `dev/logs/fastsetup-logs/`), Python USB/IP exporter:

| Step | Before | After | What changed |
|---|---|---|---|
| firmware + gpu-driver | IPSW verify ~30 s + stock cloudOS restore in a VM ~6 min | 3 min 22 s with both IPSWs present; hidden behind the 11 GB iOS download on a fresh install | GPU driver read from the cloudOS System image (AEA with an embedded key) on the host, while the iOS IPSW downloads/verifies on a thread; downloads hash as they arrive |
| prepare / patch | | 32 s / 1 min 54 s | |
| restore | 34.5 min (final-1 dfu-3) | 30 min 40 s (fs1 dfu-4), same path; the difference is the RestoreRamDisk send (185 s vs 305 s, host load). Native exporter (scratch `uv` dfu-1, 2026-11-27): 24 min 9 s, RestoreRamDisk 173 s, filesystem send 9 min 12 s; one run per exporter on a shared host, so not a controlled A/B | Also decrypts the SystemOS cryptex in the background (~7-10 min of Debug vphone-cli) so that `cfw install` skips it: a `cfw` saving, at no restore cost |
| cfw | about 1 h 25 min (inline cryptex decryption ~10 min + the rest) | 1 h 15 min (fs1 recovery-1; the cryptex was already plain) | The SSH ramdisk's RestoreRamDisk send took 179 s; the SFTP copy of the cryptex trees is most of the rest |
| booted | not measured in this run (the lock went to the next agent) | | |

Where the restore goes (fs1 dfu-4): RestoreRamDisk 232 MB over recovery-mode USB 185 s (0.76 MB/s
with Python in final-1's 305 s run), kernel + restored start ~2 min, ASR 8.19 GB image 11 min
(12.5 MB/s), then guest-side work: `seal_system_volume` (canonical metadata ~9 min + sealing ~4
min) and the system key bag (~1.5 min) are guest CPU under TCG and cannot be skipped without
changing what restored installs.

In `cfw`, copying the cryptex trees into the guest over SFTP (dropbear in the SSH ramdisk offers
only aes128/256-ctr with hmac-sha2, done in software in the guest under TCG) is the largest part:
~35 min at ~2.6 MB/s with QEMU at ~230% CPU and the USB/IP exporter at 25-40%, so it is bound by
the guest, not the host relay. The recorded run already opened four parallel SSH sessions.
Cipher choice cannot help with this server (no cheaper cipher was offered); stage + build of
the SSH ramdisk took 6 s combined.

**Offline cryptex injection rejected on Windows.** In `cfw-1.log` the SSH ramdisk mounted
sealed `/dev/disk1s1` at `/mnt1` and Preboot `/dev/disk1s5` at `/mnt6`. `installCryptexes`
removes the stock `System/Cryptexes/{OS,App}` symlinks and extracts both **trees** into those
paths on the live System volume. It does not upload the DMGs as files or write through the
links to Preboot or Data. The subsequent dyld-cache work opens a directory on System; the
SFTP backend refuses symlink and cross-volume traversal. Staging the trees on Preboot
therefore is not a drop-in substitute, even if Preboot itself can be written.

The pinned winapfs engine explicitly rejects read-write mounts with the volume's sealed
feature set and mounts named snapshots read-only. On a scratch copy of the actual 23G90
AppOS input (`094-96441-094.dmg`), `apfs-inject.exe` exited 1 with `writes to sealed volumes
are not yet supported`; the image SHA-256 was unchanged. The post-CFW snapshot flip only
renames the boot snapshot and fixes its metadata-block checksums. It does not make the
sealed live volume writable by winapfs. On an **unsealed** scratch ramdisk copy, the same
engine wrote four 4 KiB blocks at the start, immediately below 4 GiB, at 4 GiB, and at
5 GiB. `apfsck -c -w` passed, and libfsapfs independently read back the sentinels, holes
and 5 GiB + 4 KiB logical size. That proves large offsets on the supported volume, not a
dense 5 GiB write or writes to a sealed iOS volume. The injector also buffers its entire
tar and applies ramdisk-specific deletes and recursive ownership changes; it is not a CFW
tree writer. No offline write was attempted on a guest disk.

**Other transfer costs.** The 5,986 MiB dyld mirror was seeded locally in the baseline;
39,140 KiB of guest samples and 1,168 KiB of logged changed-block writes crossed SFTP,
not a second multi-GiB round trip. The staged GPU bundle and compiler plug-in total under
1 MiB. Windows already pipelines a file's SFTP requests and copies 32 tree entries at a
time across the four sessions, so copying the much smaller AppOS in parallel with SystemOS
does not remove a second large serialized transfer. The CFW client does not request SSH
compression; the staged Dropbear binary contains `zlib@openssh.com`. A host-only zlib-1
probe of the decompressed AppOS regular files reduced 12,175,619 bytes to 7,946,602 bytes
(35%). On SystemOS, eight evenly spaced 256 KiB windows in each of 74 numbered dyld
chunks reduced 146,800,640 bytes to 66,110,550 bytes (55%). These byte ratios are not
guest decode cost or SSH timings. Host probe logs: `dev/logs/perf/cfwfast-probe/`
(`sealed-and-transfer.log`, `sparse-readback.log`, `compression.log`,
`systemos-compression.log`).

**Windows dyld mirror hashing.** The Windows mirror uses a reusable SHA-256 context from
Windows CNG instead of the staged Swift Crypto backend. A warm-cache scan of four saved dyld
cache slices (16 MiB total, on the same `D:` drive) took **0.716 s** with the old Debug loop
and **0.714 s** with that loop compiled using `-O` against the same crypto library. The
reusable CNG probe took **0.022 s**. Every scan produced the same ordered 16-byte SHA-256
prefixes per 64 KiB block. The mirror still reads every byte and writes back only changed
runs; guest transfer, patch order, and checks are unchanged. This was a host scan benchmark,
not a measured reduction in time to finish setup.

**SSH compression was slower on the scratch phone.** The 5,253,365,760-byte SystemOS
image expands to 6,372,213,920 bytes of regular-file contents, 6,277,206,907 bytes of
which are dyld cache files (`dev/logs/perf/cfwfast-probe/systemos-inventory.log`). On
scratch `uv` in the SSH ramdisk with native USB/IP, four parallel SFTP sessions uploaded
the same four 16 MiB dyld slices into a temporary directory on `/mnt1` each round. Each
session used 32 KiB writes with up to 32 requests outstanding. Only writes and close were
timed; SHA-256 was checked on complete readback of all four files after every round.
Uncompressed / `zlib@openssh.com` / `zlib@openssh.com` / uncompressed took **17.839 /
19.716 / 19.295 / 17.787 s** respectively. Compression was about **9.5% slower** in this
upload probe despite shrinking the data on the host. Keep the uncompressed default.
This was not a full CFW or Home Screen boot test. Logs: `ssh-ab-retry.log` (transfer,
SHA-256 and guest stop), `ssh-ab-samples.log` (source offsets and hashes), and
`ssh-{round}-{lane}.log` (negotiated SSH algorithms) under the same probe directory.

**Setup experiments (2026-11-28).** On Windows, an ABBA test of the actual
creator's download and hashing path used a local HTTP server capped at 4 MiB/s
per connection, 8 MiB cloudOS, and 20 MiB iOS remaining from an interrupted
24 MiB iOS image. Serial took **7.023 / 7.008 s**, concurrent took
**5.004 / 5.005 s** (median **−28.7%**). All four runs resumed from the
same offset and verified both outputs. This isolates request overlap; it is
not a whole-device creation or an Apple CDN speed claim. Warm caches keep the
original order; prepare and patch still consume the same verified artifacts.
See `dev/tmp/FirstRun-host.log`.
An independent ABBA of the first 8 MiB of cloudOS and 32 MiB of iOS on
the live Apple CDN gave **1.249 / 1.244 s** serial and **1.208 / 1.379 s**
parallel. Per-file range hashes agreed. The small same-CDN sample shows no
reliable gain (median 1.246 → 1.294 s); keep this off by default. Raw timings:
`dev/tmp/FirstRun-cdn-ranges.log`.

The restore UI uses the native client's reported ASR upload fraction, not
an hour-long timer as a percentage. Guest work after the upload is shown as
named checkpoints. Progress replay reached the filesystem send, seal, and
unmount checkpoints in a retained native-restore log. A live Rio demo rendered
a loopback fixture's measured bytes, percent, and ETA (`dev/tmp/FirstRun-rio.png`);
it never booted a guest. CFW reuses the existing pipelined SFTP transport; an
SFTP server that advertises `limits@openssh.com` already negotiates a larger
payload, so raising the window without checking that limit is not a new
transport. No CFW throughput or first-boot timing improvement is claimed here.

**Read-only APFS source lanes for CFW.** The host's cryptex APFS SFTP server
was single-process even though the guest side and its dyld mirror work in
parallel. `WARWIN_SETUP_APFS_LANES=4` lets the existing SFTP pool start four
independent processes reading the same pinned image. On the host, using
the actual native server with warm-up, 72 MiB across 24 SSH ramdisk files
took **0.426 / 0.449 s** with one server and **0.165 / 0.154 s** with
four (2.74× at the median). On **7.05 MiB** across 14 sealed iOS 26.6.2
AppOS files, it took **0.064 / 0.051 s** and **0.019 / 0.019 s**.
Per-file SHA-256 matched in every arm; process startup was outside that
timing. These are host read A/Bs, not end-to-end cryptex copy. Seek a gain
in the **114 s** historical dyld mirror, which mostly reads local APFS, not in
the guest-bound SSH write. Keep this off until measured on the actual
SystemOS mirror and a complete CFW run has passed. Logs:
`dev/tmp/FirstRun-apfs-warm.log`, `dev/tmp/FirstRun-appos-abba.log`.

### Guest kernel, GXF monitors and the host hypervisor (2026-11-27)

Findings from reading the `apple-gxf` CPU, the GXF/SPRR emulation and the boot chain, plus
host probes. None of the QEMU changes below has a paired final-1 A/B yet: the VM queue did not
reach this work in its session. They are on the QEMU fork's `agent-KernelDeep` branch, every
behaviour change behind a switch whose default is the old behaviour.

- **Pointer authentication already costs nothing.** `apple-gxf` sets `pauth-noop`
  (`target/arm/cpu64.c`): ID_AA64ISAR1.API reads 0xF and `PAUTH_ACTIVE` never enters the TB flags
  (`tcg/hflags.c`), so `PAC*`/`AUT*` translate to nothing and `BRAA`/`RETAB`/`BLRAA` branch to the
  register unchanged (`auth_branch_target`); only `XPAC*` strips. No QARMA runs, so QARMA3 or
  `pauth-impdef` cannot gain anything. iOS boots with it because `APSTS_EL1.MKEYVld` reads 1
  (`vresearch101.c`) and a no-op `AUT` accepts every pointer, including any signed off-VM.
- **A GEXIT on vCPU 0 read guest memory for a log line it rarely prints.** `HELPER(gexit)` read
  255 bytes at `x1` through `cpu_memory_rw_debug` (a software page walk) on every GEXIT of
  cpu0, with or without `-d guest_errors`, to log a handful of them. `VPHONE_GXF_EXIT_READ=0`
  reads only when guest errors are logged. Not measured.
- **Apple's unknown system registers took the BQL.** vresearch101's sink for the
  implementation-defined `S3_<op1>_C15_*` registers is per-vCPU storage, but it was
  `ARM_CP_IO`: each access took the BQL and ended the TB. `VPHONE_IMPDEF_IO=0` drops both. The
  sink's first-use bitmap is now read before its atomic, and the SPRR write handlers' shared log
  counters count only when guest errors are logged (both pure logging bookkeeping). Which of
  these registers XNU touches per exception is what `VPHONE_SYSREG_STATS` with
  `VPHONE_KSTATS` (below) shows; not measured yet.
- **ERET and exception entry take the BQL.** `HELPER(exception_return)` locks it twice per ERET
  for the EL-change hooks (the PMU's, and the GICv3 CPU interface's, which every TCG CPU
  registers though it only matters with EL2/EL3), and `cpu_handle_exception` locks it for every
  synchronous exception (SVC, aborts, GENTER). Handed to the TCG work (accel/tcg owner).
- **Windows x64 `longjmp` restores MXCSR.** QEMU's `siglongjmp` on Windows is UCRT
  `longjmp(_setjmp(env, NULL))`; a probe (`D:/warwin/dev/tmp/KernelDeep/ljmxcsr.c`, CLANG64)
  set round-toward-zero plus inexact (MXCSR `0x7fa0`) and read `0x1f80` after the jump. With
  `VPHONE_NATIVE_FP` the host MXCSR holds the guest's rounding mode and its not-yet-folded FPSR
  flags, so every `cpu_loop_exit` (each syscall, abort, GENTER) dropped those flags and reverted
  the rounding mode to the one at `cpu_exec` entry. Linux's `siglongjmp` leaves MXCSR alone.
  Handed to the TCG work, which now saves MXCSR before the jump.
- **GENTER through a helper** (`VPHONE_GENTER_FAST=1`, default off): SPTM/TXM calls enter GL1
  in `HELPER(genter)` with `arm_cpu_do_interrupt()`'s own entry code instead of raising an
  exception (no longjmp, no `cpu_handle_exception`). This is the hottest security path; before
  any default change it needs equal guestbench checksums, boot to unlock, Settings/Home sweeps,
  an app install and launch, and a 15-minute session with no panic. Not measured.
- **`VPHONE_KSTATS=<seconds>`** (diagnostic, `target/arm/tcg/vphone-kstats.c`): each vCPU stamps
  the host TSC at every level change, and a thread prints per vCPU the cores spent in EL0, EL1,
  GL0 (TXM), GL1 (SPTM) and halted in WFI, the rates of exceptions by kind and source level,
  ERETs, GEXITs and WFI halts, the TLB flushes the GXF/SPRR emulation causes (eret into or out of
  GL0, SPRR permission changes, and same-value SPRR writes it skips), the busiest GENTER
  selectors (`x16`) with the time until their GEXIT, and the `VPHONE_SYSREG_STATS` table when
  that is on. `D:/warwin/dev/tmp/KernelDeep/kstats-summary.py QEMU_LOG [BENCH_JSON] [IDLE_JSON]`
  averages it per warwin-bench window; `kdab.py` and `hold1.sh` there run the diagnostic boot
  and the paired A/B with a settled 150 s idle window per arm.
- **Kernel serial output costs nothing after boot.** The patched iBEC's boot-args are
  `serial=3 -v debug=0x2014e` (vphone-cli `IBootPatcher.bootArgs`; DB_PRT and DB_KPRT send
  kernel printf to the PL011, which the launcher writes to `qemu.log`). Six final-1 runs logged
  91-109 KB of guest console text over 4.5-14.6 minutes, 91 KB of it by the end of boot: about
  25 bytes/s afterwards, one MMIO write per byte.
- **The Windows host runs under Hyper-V (reported, not changed).** Virtualization-Based Security
  is running (`Win32_DeviceGuard.VirtualizationBasedSecurityStatus = 2`) with Memory Integrity
  (HVCI: `SecurityServicesRunning = {2}`, `HypervisorEnforcedCodeIntegrity\Enabled = 1`), so
  Windows is Hyper-V's root partition (`HypervisorPresent = True`). Mode-based execution control
  is available (`AvailableSecurityProperties` includes 7: AMD GMET on Zen 3), which keeps HVCI's
  own overhead low. TCG does not use the hypervisor, but under VBS host memory goes through
  nested paging and cross-core wakeups through the hypervisor. Measuring the cost needs Memory
  Integrity off and a reboot (admin, a system setting), so it was not measured. Probe:
  `D:/warwin/dev/tmp/KernelDeep/hostvirt.ps1`.

### GPU stack vphone-next4 (release check, 2026-11-09)

The release's GPU stack (reims-vgpu `310da07`, metal2vulkan `8279756`) against v0.4's (reims-vgpu
`960bf4b`, metal2vulkan `f359ce2`), both linked into the same QEMU (`108e142`). Guest: iPhone 16
(iPhone17,3), iOS 26.6.2, as `create-vm.sh` makes it (1x, 430x932), 8 vCPUs, RTX 4080 SUPER, the
disk image on a USB SSD. Each boot measured boot to unlock, then home-screen paging (12 swipes) and a
Settings scroll (12 swipes), with reims-vgpu's frame statistics (`REIMS_VGPU_STATS=1`). Warm runs
reuse the first boot's shader and pipeline caches.

| | New stack | v0.4 stack |
|---|---|---|
| Boot to unlock, cold caches | 65 s | 63 s |
| Boot to unlock, warm (3 boots) | 62, 62, 86 s | 155, 121, 72 s |
| Settings scroll, warm (frames/s, average) | 51, 71, 58 | 13, 35, 60 |
| Home-screen paging, warm (frames/s, average) | 30, 24, 38 | 8 (then a 24 s stall), no frames, 26 |
| Either, cold caches (frames/s) | about 20 | about 20 |

On its good boot the v0.4 stack scrolls and pages as fast as the new one. The new stack's gain here
is consistency: every boot unlocked in about a minute and drew every swipe, where two of three v0.4
boots unlocked late and stalled on the home screen. With cold caches both are held to about
20 frames/s by first-use shader compiles. Single boots vary a lot (other work on the host, iOS's
background activity), so treat these as indications.

### Earlier end-to-end measurements

Taken before the latest TCG changes:

- Boot: vphoned up after 66-107 s, unlocked after 186-282 s.
- App switch, from vphoned's `apps.launch` with a URL to the first screen change: Calendar 13.6 s cold
  and 4.8 s warm; Maps 7.1 s cold and 1.7 s warm.
- App open from a tap: about 19-20 s cold (Calendar, Photos), 4-8 s warm.

Not yet measured on the pinned commits: boot and app-launch times (`tools/perf-apps.sh`,
`tools/tap-latency.py`).

## Launcher switches

Environment variables read by `run-vphone.sh`:

| Variable | Default | What it does |
|---|---|---|
| `QEMU` | `./qemu/build/qemu-system-aarch64` | QEMU binary |
| `SMP` | `8` | AP vCPUs. The launcher passes `maxcpus=SMP+1` for the SEP core |
| `MEM` | `8G` | Guest RAM |
| `TB_SIZE` | `2048` | TCG code cache in MiB (`-accel tcg,tb-size=`). 2048 is x86-64's maximum; QEMU's default 1 GiB flushed every few minutes |
| `GFX` | `0` | `1` attaches the paravirtual GPU (`apple-gfx-mmio` on reims-vgpu) |
| `WINDOW` | `0` | `1` opens reims-vgpu's window (sets `REIMS_VGPU_WINDOW`) |
| `GFX_RES` | the VM's `gfx-res` file, else `1290x2796` | Framebuffer size (`apple-gfx-mmio.resolution`). At 1x `430x932` (`448x932` with the width a multiple of 32: fewer GPU copies, generic layout) |
| `GFX_MODES` | `$GFX_RES@60` | Display modes offered to the guest (machine `gfx-modes`, `/`-separated) |
| `GFX_PPI` | unset | Optional explicit physical display density (`apple-gfx-mmio.pixels-per-inch`), an integer from 1 to 65535. The launcher does not read this value from `config.plist`. It needs qemu-vphone `74a7cda` or later (qemu-vphone#3); an older QEMU refuses to start when it is set. When unset or empty, QEMU keeps its default physical size. When set, the first `GFX_MODES` mode must describe the native physical panel |
| `GFX_ISOLATION` | `on` | `apple-gfx-mmio.process-isolation`: per-task GPU processes. Keep it on |
| `REIMS_VGPU_WINDOW_TITLE` | `vphone-linux` | Title of reims-vgpu's window |
| `VK_DRIVER_FILES` | NVIDIA's ICD if present | Vulkan ICD for QEMU and every GPU task process |
| `REIMS_VGPU_CENSUS_DIR` | `runs/census` | Census mode (see below). Empty restores fatal degradations |
| `VPHONE_TARGET_PAGE_BITS` | `14` | QEMU's target page size, 12..16. 14 = 16 KiB, iOS's granule |
| `VPHONE_TLB_RANGE_PAGES` | `1` | Range flushes compare page count with TLB entry count. `0` = upstream |
| `VPHONE_XPAGE_LINKS` | `1` | Checked cross-page direct-branch links |
| `VPHONE_RET_PREFETCH` | `2` | Return-address jump cache prefetch at calls: `2` inline, `1` through a helper, `0` off |
| `VPHONE_XHCI_NONREMOVABLE` | `0x1fe` | Bit n marks xHCI root port n non-removable. Needed for touch |
| `VPHONE_CPUS` | `/sys/devices/cpu_core/cpus` (Intel P-cores), else the largest-L3 CCD on asymmetric AMD 3D V-Cache hosts, if present | `taskset` CPU list for QEMU. Empty = no pinning. Falls back to unpinned with a warning if `taskset` cannot apply the CPU list (for example inside a restricted container cpuset) |
| `CID` | `3` | vsock guest CID, unique per running VM. `0` = no vsock |
| `VSOCK` | `vhost` | `vhost` (kernel vhost-vsock), `uds` (`virtio-vsock-uds-pci`, branch `vsock-uds`), `auto` |
| `VSOCK_DIR` | `/tmp/vphone-vsock` | Directory of the `uds` sockets (`$CID.sock`) |
| `LOG` | | QEMU log file (`-D`) |
| `DFLAGS` | | QEMU log items (`-d`), e.g. `guest_errors,unimp` |
| `TRACE` | | QEMU trace pattern (`-trace`) |
| `GDB` | | Port: start halted and wait for gdb |

## Build switches

Environment variables read by `build.sh` and `setup/setup.sh`. All default to `0`, keeping QEMU debug info, asserts, and hardening flags unchanged from upstream. `qemu/build/.vphone-build-flags` records both the active build switches and the SHA-256 hash of `reims-vgpu/target/dist-vulkan/include/reims_vgpu.h`; when either changes, `qemu/build` is removed and configured from scratch so Meson's cached header checks do not go stale.

| Variable | Default | What it does |
|---|---|---|
| `VPHONE_NATIVE_OPT` | `0` | `1` adds `-O3 -march=native` to QEMU `--extra-cflags` (keeping debug info and asserts on) and `-C target-cpu=native` to `RUSTFLAGS` for `reims-vgpu` (unless `target-cpu=` is already set). Builds are tuned for the build host CPU; copying or sharing the build tree onto a host with an older CPU can fail with `SIGILL` |
| `VPHONE_LTO` | `0` | `1` passes `--enable-lto` to QEMU configure. Every rebuild relinks against the ~800 MB `libreims_vgpu.a` with LTO, which slows link times and increases memory usage (can OOM on 16 GB or WSL2 hosts) |
| `VPHONE_NDEBUG` | `0` | `1` adds `-DNDEBUG -DG_DISABLE_ASSERT` to QEMU `--extra-cflags` while keeping debug info intact. Disables `assert()` and `g_assert()`; avoid when reproducing or reporting bugs |

## QEMU switches (fork, environment)

Each switch is read once per process. "Code default" is what QEMU does when the variable is unset;
the launcher overrides some of them (above).

| Variable | Code default | What it does | Source |
|---|---|---|---|
| `VPHONE_TARGET_PAGE_BITS` | 12 | Target page size of `vresearch101` (12..16). Fixed before machine options are parsed, hence an env var | `hw/vmapple/vresearch101.c` |
| `VPHONE_TLB_RANGE_PAGES` | off | Page-count range-flush check | `accel/tcg/cputlb.c` |
| `VPHONE_JC_RANGE_PAGES` | 512 | Range flushes of this many pages or more start a new jump cache epoch instead of a new generation per page bucket | `accel/tcg/cputlb.c` |
| `VPHONE_JC_LAZY_INVAL` | on | Invalidating a position-independent translation makes each vCPU start a new jump cache epoch at its next lookup; `0` empties every vCPU's jump cache instead (QEMU's) | `accel/tcg/tb-maint.c`, `tb-jmp-cache.h` |
| `QEMU_TLB_UNSYNCED` | 2 (launcher) | How a broadcast TLB flush synchronizes: 0 an exclusive section per flush (QEMU's), 2 a barrier that falls back on one when a vCPU is late, 1 unsynchronized (not safe) |
| `QEMU_TLB_UNSYNCED` | 0 | Broadcast TLB flush mode: 0 synced (upstream), 1 fully async, 2 barrier (flush, then wait up to 1 ms for the others). Relaxed modes are experimental | `accel/tcg/cputlb.c` |
| `VPHONE_XPAGE_LINKS` | off | Checked cross-page links | `target/arm/tcg/translate-a64.c` |
| `VPHONE_RET_PREFETCH` | off | Return-address prefetch at calls: `2` inline, `1` through a helper, `0` off (the launcher sets 2) | `target/arm/tcg/translate-a64.c` |
| `VPHONE_RAS` | on | Return-address stack checked at `RET`/`RETAA`/`RETAB`; `0` = the jump cache lookup for every return. `VPHONE_RAS_STATS=1` (with `-d guest_errors`) logs hits and miss causes | `target/arm/tcg/translate-a64.c`, `accel/tcg/tb-jmp-cache.h` |
| `VPHONE_XPAGE_REFILL` | on | Cross-page link slow way refills the code TLB entry; `0` = old slow way | `accel/tcg/cpu-exec.c`, `accel/tcg/cputlb.c`, `target/arm/tcg/translate-a64.c` |
| `VPHONE_IBC` | on | Per-site indirect-branch cache; `0` = jump cache lookup. `VPHONE_IBC_REPLACE` sets how many other-target misses replace a valid slot (default 8) | `target/arm/tcg/translate-a64.c`, `accel/tcg/cpu-exec.c` |
| `VPHONE_INLINE_ZVA` | on | `DC ZVA` in generated code; `0` = helpers | `target/arm/tcg/translate-a64.c` |
| `VPHONE_FENCE` | 1 | Acquire/release on a TSO host: one fence per release store; `0` = upstream mapping | `target/arm/tcg/translate-a64.c` |
| `VPHONE_FAST_CNT` | off | Counter reads without the BQL or a TB exit (no measured effect on iOS) | `target/arm/helper.c`, `target/arm/tcg/translate-a64.c` |
| `VPHONE_MARK` | off | Diagnostic: `hint #0x7e` phase markers log host instructions/cycles/CPU time per guest phase; `VPHONE_INSN_STATS`, `VPHONE_SYSREG_STATS` count instruction classes and system registers | `target/arm/tcg/translate-a64.c` |
| `VPHONE_NATIVE_FP` | on | A64 FP/Neon as host SSE/AVX instructions; `0` = helpers (and softfloat's hardfloat) as before | `target/arm/tcg/host-fpcr.h`, `translate-a64.c` |
| `VPHONE_FAST_F32` | on | Neon float32 add/sub/mul/fused multiply-add on the host's SIMD; `0` = softfloat lane by lane | `target/arm/tcg/vec-f32-fast.h` |
| `VPHONE_INLINE_LOOKUP` | **2** | Jump cache lookup at `BR`/`BLR`/`RET`: `0` off (generic lookup), `1` inline check in generated code, `2` the same check in `helper_vphone_lookup_fast` with the TB's flags as constants (smaller code) | `target/arm/tcg/translate-a64.c` |
| `VPHONE_LOOKUP_STATS` | off | Diagnostic: counts why A64 code ends in a TB lookup | `target/arm/tcg/translate-a64.c` |
| `VPHONE_ASID_TRACE` | unset | Diagnostic: file that receives one line per TTBR0 ASID change on each vCPU (`CLOCK_MONOTONIC` ns, cpu, asid, ttbr0), to attribute host `perf` samples to guest processes ([Per-process profiles](#per-process-profiles)) | `target/arm/helper.c` |
| `VPHONE_EXCL_STATS` | off | Diagnostic: exclusive sections per second and their wall time (temporary) | `cpu-common.c` |
| `VPHONE_XHCI_NONREMOVABLE` | 0 | Non-removable root ports (bit mask) | `hw/usb/hcd-xhci.c` |
| `VPHONE_TOUCH_HOME` | on | Bottom-edge swipe or middle click sends Cmd+H. `0` disables | `hw/usb/dev-hid.c` |
| `VPHONE_TOUCH_TRACE` | off | Diagnostic: each touch report with a `CLOCK_BOOTTIME` stamp on stderr (temporary) | `hw/usb/dev-hid.c` |
| `VPHONE_VSOCK_DEBUG` | off | Branch `vsock-uds` only: `1` logs vsock control packets, `2` also data packets | `hw/virtio/virtio-vsock-uds.c` |

Compile-time change: `CPU_TLB_DYN_MIN_BITS` is 10 instead of QEMU's 6, so a vCPU's softmmu TLB never
shrinks below 1024 entries.

QEMU device and machine properties: `-M vresearch101,ecid=,serial=,sep-rom=,gfx-device=,gfx-modes=,memory-backend=`;
`apple-gfx-mmio.resolution`, `apple-gfx-mmio.process-isolation`; `virtio-vsock-uds-pci.credit-request`
(default on); `usb-hub.nonremovable` (bit mask).

## reims-vgpu switches

| Variable | Default | What it does |
|---|---|---|
| `REIMS_VGPU_LOG` | unset (silent) | Log to stderr: a level (`off`, `error`, `warn`, `info`, `debug`, `trace`), optionally followed by `,target=level` pairs |
| `REIMS_VGPU_STATS` | off | Every second, per display: guest frames/s and longest gap, window frames/s, window GPU time (`reims-vgpu stats: ...` on stderr) |
| `REIMS_VGPU_TRACE` | unset | File for a timeline of the device's work (`<ns> <thread> <kind> <values>`): doorbells, FIFO commands and barriers, command-buffer commit and completion (`cbdone`: commit, submit start and end, GPU start and end), stamps, interrupts, presents. `tools/vgpu-trace-analyze.py` reads it. On Windows `ls`/Explorer show the file as 0 bytes while QEMU holds it open; the data is there |
| `REIMS_VGPU_TRACE_DEGRADE` | off | With `REIMS_VGPU_TRACE`: write every occurrence of every degradation to the trace |
| `REIMS_VGPU_WORK_COUNTS` | off | vphone diagnostic: each second, the metal2vulkan work counters that changed, per device (`reims-vgpu work ...`) |
| `REIMS_VGPU_CENSUS_DIR` | unset (launcher: `runs/census`) | Census mode: degradations on reims-vgpu's fatal list are recorded in `<dir>/census-<pid>.json` and relayed instead of killing the process. The run is then not faithful to Metal |
| `REIMS_VGPU_STRICT` | off | `1`: die at any difference from Metal's answer instead of relaying it |
| `REIMS_VGPU_EXACT` | unset | Comma-separated device policies to make exact (`sampling`, `ycbcr_filter`, `float_maths`, `texel_conversion`, `half_rounding`, `nan_and_min_max`, ..., or `all`). Costs speed |
| `REIMS_VGPU_DUMP_IR` | unset | Directory: write refused shader IR there |
| `REIMS_VGPU_WINDOW` | on, when QEMU has `-display none` (the launcher sets `0` unless `WINDOW=1`) | Read by QEMU's `apple-gfx`: open reims-vgpu's window |
| `REIMS_VGPU_WINDOW_TITLE` | `Reims vGPU` (Linux launcher: `vphone-linux`; Warwin: `Warwin – <phone>`) | Window title |
| `REIMS_VGPU_WINDOW_BORDERLESS` | off | Borderless window that fills its screen |
| `REIMS_VGPU_WINDOW_SCREENS` | display i on screen i | Comma-separated host screen indices |
| `REIMS_VGPU_WINDOW_REFRESH` | screen's highest | Refresh rate (Hz) of the modes offered to the guest |
| `REIMS_VGPU_LOW_LATENCY_BOOST` | off | Windows only, NVIDIA: `1` asks the driver to keep the GPU's clocks up for the window's swapchain (`VK_NV_low_latency2`'s `lowLatencyBoost`, no low-latency mode). Without admin rights, unlike locking clocks |
| `REIMS_VGPU_GPU_TIMESTAMPS` | off | vphone diagnostic: `1` writes GPU timestamps, so `cbdone`'s GPU start/end and the stats' window GPU time are the GPU's own execution time. Off: they are the host's (submission end to completion seen), which includes the completion's latency |
| `VPHONE_GPU_THREAD_PRIORITY` | on (Windows) | Windows only: reims-vgpu's threads and metal2vulkan's commit-to-handler threads run at `THREAD_PRIORITY_ABOVE_NORMAL`; `0` keeps NORMAL |

reims-vgpu's own documentation (`reims-vgpu/docs/`) describes its other variables, which are used by
its tests and by `reims-ctl`.

## metal2vulkan switches

| Variable | Default | What it does |
|---|---|---|
| `M2V_KEPT_PIPELINES` | 256 (vphone; upstream 16) | Released pipeline variant instances kept for reuse |
| `M2V_VALIDATION_BACKTRACE` | unset | File: a backtrace for each Vulkan validation message from the runtime's debug messenger (used by `tools/validate-run.sh`) |

The other `M2V_*` variables in metal2vulkan are for its test harness.

## Profiling

### perf on QEMU

Profile one VM, attaching to the QEMU process itself (not to a `timeout` wrapper), during a fixed
workload. Name the threads so that vCPU threads can be separated:

```sh
GFX=1 ./run-vphone.sh vms/myphone -name vphone,debug-threads=on -qmp unix:$PWD/runs/qmp.sock,server,nowait
perf record -F 999 -g -p $(pgrep -x qemu-system-aar) -o qemu.perf -- sleep 40
perf report -i qemu.perf --no-children --comms "CPU 0/TCG,CPU 1/TCG,..." --sort symbol
```

`tools/perf-apps.sh RUN CID` does this end to end: it boots, records 40 s while opening Calendar,
Settings, Maps and Photos, then prints the top DSOs (translated guest code is its own DSO, which gives the guest-code share) and the top symbols.
`tools/perf-tlb-share.sh perf.data` sums the TLB fill/walk, flush and memory-slowpath shares. It adds up
both PMUs of a hybrid CPU.

### Guest code: perfmap and the shared cache

To attribute samples inside translated code to guest addresses, boot with QEMU's `-perfmap`. QEMU
writes `/tmp/perf-<pid>.map` (gigabytes: delete it afterwards), and `perf report -n --sort sym` then
shows `guest-0x...` symbols. Guest **user** PCs can then be named with `tools/dsc-symbolize.py`:

1. Copy the guest's dyld shared cache into `dsc/` (for example with `tools/guest-read.py`, or
   `tools/guest-get.py` on a `VSOCK=uds` VM). `dsc/` holds Apple binaries: it is in `.gitignore`;
   never publish it. Not yet documented: the guest path of the cache on iOS 26.
2. Find the cache's load address in this boot: make a process crash with a report (for example
   `processes.kill {"pid": ..., "signal": "QUIT", "force": true}` on weatherd) and read
   `sharedCache.base` from `logs.crashes`.
3. Write the samples one per line as `<time> U<hex pc> ...` (the format `tools/cpu-sample.py`
   prints) and run `tools/dsc-symbolize.py SAMPLES CACHE_BASE [TOP]`.

`tools/cpu-sample.py SOCK SECONDS` samples each vCPU's PC and exception level over QMP. It is quick,
but biased: TCG updates the PC only at helper calls. Prefer perfmap for real profiles.

### Per-process profiles

`VPHONE_ASID_TRACE` logs which guest address space (TTBR0 ASID) each vCPU runs, with
`CLOCK_MONOTONIC` timestamps, so host `perf` samples can be attributed to guest processes:

1. Boot with `-perfmap` and the trace, with named threads:

   ```sh
   VPHONE_ASID_TRACE=runs/asid.log GFX=1 ./run-vphone.sh vms/myphone \
     -perfmap -name vphone,debug-threads=on -qmp unix:$PWD/runs/qmp.sock,server,nowait
   ```

2. Record with the same clock during the workload:
   `perf record -k mono -F 999 -p $(pgrep -x qemu-system-aar) -o qemu.perf -- sleep 30`.
3. Dump the samples: `perf script -i qemu.perf -F tid,comm,time,ip,sym --ns`.
4. Tag each `CPU n/TCG` sample with the last ASID that vCPU switched to before the sample's time in
   the trace.
5. Symbolize the user PCs (the `guest-0x...` symbols of perfmap) with `tools/dsc-symbolize.py`, as
   above.

`/tmp/perf-<pid>.map` can grow to several GB over a long run: delete it afterwards.

### Timeline and frame tools

- `REIMS_VGPU_STATS=1`: per-second frame rate and longest gap, guest and window.
  `tools/scroll-bench.sh` and `tools/scroll-measure.sh` use it on a fixed Settings scroll.
- `REIMS_VGPU_TRACE=<file>`: commit, submit and GPU start/end per command buffer. Use it to see whether
  frames wait for the GPU.
- `REIMS_VGPU_WORK_COUNTS=1`: what metal2vulkan did each second (pipelines made, imports, copies).
- `VPHONE_EXCL_STATS=1`: how often all vCPUs are stopped for an exclusive section (about 9-14 thousand
  per second even at idle, from broadcast TLB invalidations).
- `VPHONE_TOUCH_TRACE=1` together with `tools/swipe-film.py`: input-to-photon timing of a swipe.
- `tools/thread-cpu.py PID SECONDS`: CPU per thread (vCPUs and the busiest others).
- `tools/jit-stats.py SOCK SECONDS`: rates of QEMU's JIT counters (translations, flushes).
- `tools/tap-latency.py` and `tools/switch-latency.sh`: time from a tap or an `apps.launch` to the first
  screen change and to a settled screen.

Measurement tips:

- Screenshots taken during timing must be PPM: QMP `screendump` runs under QEMU's global lock, and PNG
  compression there throttles every vCPU.
- Wait a few minutes after boot before measuring. Post-boot work (indexing, first-launch daemons) runs
  for minutes.
- Use one VM at a time, and note the host load.

### Benchmarking on Windows

Both tools drive the guest through vphoned (the run's `v.sock`) and QMP only; neither moves the host
mouse or takes keyboard focus. Python is `D:\warwin\dev\toolchain\python-3.14.10\python.exe -B`.

- `tools/guestbench/build.py` builds guestbench without a POSIX shell: MSYS2 CLANG64 `clang` and
  `ld64.lld` against `nosdk/` (default) or `--sdk <iPhoneOS.sdk>` (e.g.
  `D:\warwin\dev\cache\apple27\iPhoneOS.sdk`); `ld64.lld -adhoc_codesign` signs it, which the
  guest runs as a root launchd job. `tools/guestbench/run.py --vm final-1 --runs 5` then runs it as
  on Linux, over the vsock UDS instead of `AF_VSOCK`, and first prints the run, QEMU PID and minutes
  since QEMU started.
- `tools/warwin-bench.py --vm final-1 [--runs 3] [--ready-after 720] [--guestbench 5]` is the whole
  protocol in one command: it waits until the guest's vphoned has been up `--ready-after` seconds
  (the first boot after a service-profile change is busy for ~10 min), then per run measures a 5 s
  idle window on the Home Screen, 4 Settings swipes down and 4 up, and 3 Home Screen page-right/left
  pairs, then optionally guestbench. Per window it reports guest frames/s (mean, median over the
  `REIMS_VGPU_STATS` seconds inside the window, stamped as they appear in `qemu.log`), the p95 and
  max of the per-second longest frame gap, window GPU ms, QEMU and vCPU-thread CPU (Win32 thread
  times; vCPUs = the cpuCount+1 busiest threads, APs plus SEP, as QEMU on Windows names no threads
  without `-name debug-threads=on`), the `info jit` change (TB flushes), the host's other processes'
  CPU (`host_other_cores`, GetSystemTimes minus QEMU: builds beside the VM contaminate a run) and
  the guest's (`guest_busy_cores`, top processes, from `processes.list`). A window with no guest
  frame, or a Settings window without Settings in front, is `valid: false` and left out of the
  medians. JSON goes to `<run>\warwin-bench-<time>.json`; a table to stdout.
- vphoned point input (`input.swipe`, `input.tap`, `device.screen`) answers "Active point geometry is
  unavailable" when `display.layout`'s fresh FrontBoard monitor gets no initial layout within its
  1.2 s limit (`observation.state: initial_layout_deadline`): seen ~5 min after boot on the busy
  guest; at 20 min `input.swipe` worked. Normalized `input.touch_sequence` (`normalized: true`, 0..1)
  is not bound to that geometry; warwin-bench.py falls back to it, then to QMP `input-send-event`
  (abs 0..0x7fff and `btn left` on the usb-touchscreen). Lock state comes from `device.info`'s `lock`.
- A cold Settings launch can exceed FrontBoard's ~16 s scene-create watchdog on a busy guest and be
  killed (`0x8BADF00D` in `logs.crashes`); warwin-bench.py brings Settings forward warm unless `--cold`.

### Windows touch-to-display

`tools/input-latency.py` stops at QEMU's guest frame notification. To measure the
first **changed Windows desktop presentation** instead, start the phone with
`VPHONE_INPUT_TRACE` pointing to a fresh absolute file and `REIMS_VGPU_SIM_TEST_FOCUS=1`.
Keep the phone window restored and uncovered on one non-rotated monitor. From the checkout,
using the CLANG64 and Python paths from [Windows setup](CREATE-ON-WINDOWS.md):

```powershell
$clang = '../toolchain/msys64/clang64/bin/clang.exe'
$out = '../build/touch-to-display'
New-Item -ItemType Directory -Force $out | Out-Null
& $clang -O2 tools/window-present-capture.c -o "$out/window-present-capture.exe" -ld3d11 -ldxgi -ldxguid -luser32
python -B tools/window-touch-to-display.py --capture "$out/window-present-capture.exe" `
  --trace "$env:VPHONE_INPUT_TRACE" --out "$out/touch-to-display.json" --prepare-settings --samples 20
```

The default posts alternating 300 ms Settings drags at 125 Hz, timestamps the first
position change, and hashes only a configurable rectangle inside the phone image.
DXGI Desktop Duplication reports the desktop presentation's QPC timestamp, not when the
helper reads it back. This measures compositor-visible pixels, not physical scan-out or
panel response. Trials with no response, an already changing image, a missing input report
or accumulated desktop presentations before the first change are listed separately.
The JSON keeps each trial's posts, input trace, desktop hashes and other-host CPU load.
Compare fresh-boot arms from the same session and exclude materially different host loads.
The p95 of per-trial maximum changed-desktop frame gaps is not `warwin-bench.py`'s p95 of
per-second longest guest-frame gaps. For notched wheel choose
`--workload wheel`; for keyboard, focus a guest text field and choose `--workload keys`
with a region containing the field instead of running `--prepare-settings`. The keyboard
workload also traces a 15-character burst at 12 ms per character, separately from display timing.

In QEMU, `touch-cb` is the window thread, `touch-sync` is HID enqueue, and `touch-rep`
is when the device makes the report available to the xHCI transfer. A subsequent
`frame` marks a guest frame notification, not a unique image or swapchain present ID.
The interval from that notification to a changed desktop frame is therefore a
correlation, not an independently attributed swapchain delay. The HID-to-frame
interval can include guest event handling, guest rendering and GPU work. QEMU
stores the guest's xHCI `IMOD` writes, but its interrupt-raise path does not consult
that register; setting it lower would not make this virtual controller notify faster.
`info usb` on final-1 showed usb-touchscreen on the controller's full-speed hub (12 Mb/s,
`bInterval=4` means 4 ms), and usb-kbd attached directly at high speed (480 Mb/s,
`bInterval=7` means 8 ms on its boot interface). `bInterval=1` requests 1 ms and 125 µs
respectively; those are advertised periods, not measurements of guest service time.

Re-matching the earlier 1x controls traces (`D:/warwin/dev/logs/controls2/`) with the
window-pixel-to-HID coordinate conversion: five 125 Hz drags delivered all 200 callbacks,
with callback-to-report median/p95/max **0.10/0.13/3.50 ms**. Two 1000 Hz drags delivered
203 reports from 544 callbacks (about 250/s), **0.10/2.01/3.20 ms** for the moves that
survived coalescing. The keyboard is different: the earlier 12 ms `Hello World 123`
burst delivered all 15 presses but the median/p95/max to the press report was
**61.72/89.48/89.48 ms** (`new-keys.trace`). Queued key-down and key-up reports cannot
be coalesced the way touch positions can.

The first instrumented final-1 control boot (448×932) yielded:

| Posts | n | Post → first touch callback, median/p95/max (ms) | Callback → HID report, median/p95/max (ms) | Post → first changed desktop frame, median/p95/max (ms) |
| --- | ---: | ---: | ---: | ---: |
| 125 Hz drag | 20 | 0.11 / 0.14 / 0.16 | 0.10 / 0.16 / 0.18 | 359.02 / 507.91 / 507.91 (2 valid) |
| 1000 Hz drag | 20 | 0.05 / 0.07 / 0.32 | 0.37 / 0.92 / 0.97 | 191.41 (1 valid) |
| Single wheel notch | 15 | 0.04 / 0.06 / 0.06 | 0.09 / 13.60 / 13.60 | 178.29 / 231.03 / 231.03 (15 valid) |

All 125 Hz callbacks made it into reports (40 per gesture); the 1000 Hz gestures had a
median of 272 callbacks and 75 reports. The 18/20 and 19/20 rejected drag trials already
had changing desktop pixels before the measured move, so their display samples are not
a reliable A/B baseline. The wheel's p95 of the longest changed-frame gap per gesture
was 99.20 ms. The single 13.60 ms wheel delivery outlier spent 13.56 ms before HID enqueue,
not waiting for the advertised endpoint interval. Evidence:
`D:/warwin/dev/logs/perf/inputlag-tune2/control-{drag125,drag1000,wheel}.json`.

The `bInterval=1` arm (touchscreen and keyboard) had 20 quiet 125 Hz drags:
post → changed desktop **131.32/244.28/283.59 ms** median/p95/max,
HID report → first guest graphics notification **106.07/147.96/218.95 ms**, and
callback → report **0.10/0.12/1.89 ms**. The nearest notification preceding changed
pixels was **4.29/6.58/6.95 ms** earlier, with two candidate notifications per trial at
the median. That is not a frame-ID match or a measurement of swapchain delay.
The data locate the large delay downstream of HID, often before even the first notification,
without dividing guest input dispatch, render and host presentation exactly.

Wheel post → desktop fell from 178.29/231.03 to 153.07/162.36 ms median/p95, and p95
of the longest changed-frame gap fell from 99.20 to 77.00 ms. The wheel already spent
0.03 ms median from enqueue to report in both arms; other-host load fell from 4.83 to
1.74 cores, so this is **not** a win for faster touchscreen polling. In the control wheel
samples alone, latency medians split at 4.83 other-host cores were 166.67 ms (at/below)
and 187.24 ms (above); the Pearson correlation was 0.82, descriptive of that run only.
Raw data: `D:/warwin/dev/logs/perf/inputlag-tune2/fast-hid-{drag125,wheel}.json`.

The standard Settings scroll benchmark's gap95 was not lower in the fast HID arm:
control 568.8/979.0/433.3 ms (other-host cores 1.24/1.04/4.69), fast
533.6/605.9/913.9 ms (2.19/1.97/1.82). Those are all three runs in recording order,
not percentiles; the run-to-run spread and differing host loads preclude a useful claim.

The keyboard measured a clear change even at higher competing host load. Three
independent 15-character bursts at 12 ms per character, posted after unlock
(no touch input during the test), yielded:

| High-speed boot keyboard interval | Callback → press report, per-burst median / p95 (ms) | Other-host cores |
| --- | --- | --- |
| 8 ms (stock keyboard interval, keep-moves boot) | 57.36 / 86.14; 63.12 / 91.31; 59.55 / 87.91 | 3.13; 2.71; 3.18 |
| 125 µs (fast HID boot) | 0.10 / 28.26; 0.08 / 0.13; 0.08 / 0.46 | 4.00; 4.51; 3.67 |

All six bursts delivered all 15 presses without overflow and ended with the all-keys-up
report. With 15 observations per burst, nearest-rank p95 is also the maximum. These
measure HID reports, not changed text pixels; Settings' accessibility search field
query failed during the campaign. Raw data:
`D:/warwin/dev/logs/perf/inputlag-tune2/{fast-hid,keep-moves}-keyboard-hid-only.json`.

### Windows gesture experiments

All three switches default off. `REIMS_VGPU_PRECISION_WHEEL=1` treats fractional Windows wheel
deltas as offsets, with a short trailing filter and a bounded step after a timer stall. It drains
the requested distance before lifting instead of asking iOS to invent another fling; the stream may
already contain Windows inertia. Whole notches retain their existing trajectory. This is not a
precision touchpad protocol: the pinned SDL Windows driver forwards `WM_MOUSEWHEEL` / `WM_MOUSEHWHEEL`
without source identity or gesture phases. Ctrl+wheel and Alt+drag remain synthesized pinches.

`REIMS_VGPU_DIRECT_TOUCH=1` consumes SDL's physical Windows touchscreen events rather than their
compatibility mouse events. Contacts keep their HID slots until lift; losing focus releases them.
This covers direct touchscreens, not an indirect precision touchpad. `VPHONE_TOUCH_PRESERVE_EDGES=1`
keeps the actual first sample of a contact set, plus its latest move if the guest polls late. It
doesn't replay a stale movement backlog or change the USB interval. The existing bottom-edge Home
shortcut still sends Cmd+H; in this arm only a single-finger mostly vertical swipe triggers it.

Host replay at 448×932 (8 ms ticks, no guest): a 20×¼-line burst first moved beyond the run-up at
98 → 74 ms, delivered 158 → 210 px including the 16 px run-up, and lifted at 234 → 354 ms.
With a scripted 100 ms tick stall, the largest step was 88 → 28 px and 172 → 210 px arrived before
lift. Three whole notches were unchanged (132 px, 39 reports). These are trajectory outputs, not
iOS scroll distances or frame timings. A source-backed HID replay held the poller through 22
callbacks: stock gave 2 reports with the first y already at 24000/32767; the arm gave 3 and preserved
the actual 32700/32767 edge start. In that replay only the arm emitted the expected Home shortcut;
the reverse check, adding a second contact, emitted a false Home only in stock.

For guest A/B, use the same executable, fresh normal 1× boots, `VPHONE_INPUT_TRACE` on both and
the posted-input test focus switch. `window-controls-test.py --screens` records guest action
evidence and counts coalesced movements, overflow, and unmatched/possibly duplicated reports
separately. Compare gesture-span frame intervals (`frames_touch_active`); the next guest frame after
input is only a notification. `window-touch-to-display.py --workload touchpad` sends fractional
wheel deltas, not physical precision touchpad contacts, and checks for changed desktop pixels.
The display trace records the final host post, HID lift and final changed pixels separately.
A still-changing or dropped-present tail is censored, not counted as settled. Pair these times
with settled Settings row displacement from accessibility; pixel-change timing alone does not
measure scroll velocity. The two-contact bottom-edge test independently checks for false Home.

Fresh A/B/A/B at 1× on one executable (`D:/warwin/dev/logs/perf/gestures-round3-capped/`):
the two-finger bottom-edge swipe falsely returned to Home in both A boots and neither B boot;
both arms sent `[3,0]` with 40 reports/trial, and the single-finger Home swipe succeeded in
all four boots. Screenshots verified Control Center in one A and both B boots, and a left-edge
Back from General in one valid boot per arm; unavailable or late accessibility observations
prevent comparing the other trials. The long-press setup did not resolve SpringBoard's Settings
icon; it was not posted, and the synthetic pinch verified HID contact shape but not guest zoom.

Fractional-wheel DXGI first-change median/p95, in boot order: 162.48/173.20,
148.71/203.45, 154.21/174.03, 164.36/217.95 ms (other-host cores 0.81/0.54/0.80/2.38).
Final post → HID lift medians were 39.53/161.78/39.90/160.96 ms; desktop motion settled before
the cutoff in 1/6, 6/6, 1/6 and 5/6 trials. Under two extra CPU workers the treatment's signed
Settings displacement was 195/194 points in both boots, stock 176/622 then 484/0. The precision
mode traded later lift and worse first-change/gap p95 for predictable distance and less visible
inertia; this does not justify enabling it by default. The HID edge fix is a separate change.

## Windows package size

`llvm-objdump -p` found each of the 65 staged creation PE images reachable from the
creation tools' executables or the explicitly loaded `7z.dll` (the APFS handler).
In particular `Foundation.dll` imports the 36.5 MiB `_FoundationICU.dll`; its size is
not evidence that it can be left out. Removing restore or codec DLLs would leave an
incomplete import graph. Keep the per-tool DLL search folders, including the supported
cache-miss creation path.

The unmodified Swift build's `vphone-cli.exe` was 143,191,040 bytes; shipping a copy
with `llvm-strip --strip-debug` reduced it to 87,132,672 bytes. The original and
stripped PE import table dumps were identical. `package-app.py --compress-create`
optionally uses transparent filesystem compression, rather than changing how Windows
or the creation scripts load those binaries.

## Native Windows launcher

Warwin.exe starts an existing phone at its saved display scale through a Rust launcher
worker and a detached Rust supervisor (`Warwin.exe --supervise`). QEMU is the only child the
supervisor owns. The normal-boot arguments and environment follow the Python launcher's.
`WARWIN_PYTHON=1` (or `WARWIN_NATIVE=0`) uses the Python launcher and supervisor instead. Paired
starts measured no meaningful difference in time to ready (Rust 117–133 s, Python 127–131 s) with
3 instead of 5 processes and a 9–14 MB instead of 24 MB supervisor. First setup,
restore and changing the saved display scale use Python in either mode. Shut down the current
run before switching backends: attaching to a running phone keeps its original supervisor.

The supervisor still publishes `launch.json` and `state.json`, serves QMP on loopback, and uses
the existing `v.sock`, `stop`, `stopped` and `pause-on-minimize` files. Python tools do not need
to know which supervisor started the phone. Keeping the supervisor detached retains the ability
to close Warwin's terminal without stopping the guest.

The host-only launch comparison matched the Python QEMU argument vector, effective environment
and NVRAM bytes on binary-plist 1x/NAT/windowed and XML-plist 2x/no-NIC/headless test bundles.
The transport test also confirms the Windows AF_UNIX Firecracker greeting and fixed-length
HTTP response survive more than one cancellation-poll interval without a reconnect.
The host-only check also verified the Python byte-range lock refuses to open a bundle held by
the native supervisor, and `tools/windows_vm.py stop` can stop a native run through its marker
and the supervisor's QMP quit.

On the packaged iOS 26.6.2 test phone the opt-in path booted, unlocked using the edge-swipe
fallback, accepted the existing simulator status call, saved a PNG screenshot, paused and resumed
the same QEMU window, switched Liquid Glass off and back on, detached and reattached without
rebooting, then restarted and shut down. The disposable marker IPA uploaded and registered; the
guest refused to launch that copy while SpringBoard was respringing. The copy was removed after
restart; the previously installed marker was not changed.

## Windows frame pacing diagnostics

Measure the guest and the window separately. `warwin-bench.py`'s guest `gap95` is the p95 of
the **per-second longest gaps** in the Settings sweep, not the p95 of every frame interval.
Window stats count committed draws, not pixels displayed by DWM. At 1x, the earlier stock run
(`logs/perf/merged/S-stock.json` in the workspace) measured Settings guest gaps of 1318.2,
448.6 and 598.9 ms; the corresponding window gaps were 1318.1, 448.5 and 598.7 ms, at matched
guest/window FPS (30.2, 57.4 and 57.3). Window GPU time averaged 0.57, 0.56 and 0.55 ms/frame.
The reported stalls were already present at the guest-frame boundary. That does not distinguish
guest computation from interrupt delivery or scheduling of the vCPU threads.

The later stock sanity run (`logs/perf/baseline-tune2/clean-bench.json`) likewise showed matched
guest/window rates of 16.1, 35.8 and 38.6 FPS, and guest/window gaps of 1553.0/1552.8,
644.6/644.6 and 5239.7/5239.8 ms. Other host activity used 4.08, 3.86 and 3.71 cores during
those runs; do not use either historical boot as a speed A/B control.

The older 3x Vulkan trace (`logs/traces/vgpu-D.trace`, arm D above) has 729.8, 598.0 and
555.6 ms guest gaps with only 19.4, 49.5 and 51.8 ms of host GPU-path work outstanding
respectively, despite the higher GPU cost at 3x. In five archived 1x posted drags
(`logs/controls2/new-drag-*`), the post-to-touch-callback p90 was 0.11–0.15 ms and the
callback-to-guest-USB-report p90 was 0.11–0.15 ms after normalizing the coordinates. The time
from the first movement report to the next guest frame ranged from 8 to 169 ms; this is not
a touch-to-photon measurement.

Use `REIMS_VGPU_TRACE` and `tools/vgpu-trace-analyze.py --bench` in a separate diagnostic boot:
compare long guest gaps with outstanding FIFO, submit and GPU work. `VPHONE_INPUT_TRACE` with
`tools/input-latency.py` measures posted window input through the USB report to the next guest
frame (which need not contain the input's visual effect). Do not compare trace and non-trace
arms as a speed A/B. For Windows scheduler variants, hold all other inputs and GPU clocks
constant, interleave same-session control and variant boots, and run three sweeps per fresh,
settled 1x boot. Record other-host cores per sweep and discard mismatched-load comparisons.

- A hidden Win32 Vulkan surface on the RTX 3060 advertised FIFO, FIFO_RELAXED, MAILBOX,
  IMMEDIATE and FIFO_LATEST_READY, with an image-count range of 2–8. The stock policy requests
  at least four in MAILBOX; a requested minimum and the actual image count are not necessarily
  equal. The current presenter is Vulkan, not DXGI: a DXGI frame-latency waitable object
  cannot pace this swapchain. Vulkan image acquisition already has a bounded fence wait;
  the swapchain-maintenance present fence is a resource-reuse signal, not proof of scanout.
- MMCSS registrations for both `Games` and `Pro Audio` succeeded and reverted on this host.
  This is evidence of API availability only, not a smoothness result.
- QEMU and SDL3 independently request the process timer period. A scoped-timer experiment
  must turn off both persistent requests (`SDL_TIMER_RESOLUTION=0` disables SDL's); merely
  adding `timeBeginPeriod` to rendering cannot test a shorter lease. The API affects the
  process's timer resolution even if only the render thread owns the request.

For a priority-shielding comparison, make `NORMAL_PRIORITY_CLASS` and
`ABOVE_NORMAL_PRIORITY_CLASS` separate boots on the same QEMU binary. Set the process class
rather than raising the vCPUs past the UI/render threads: the existing relative priorities
then stay the same. Keep the NVIDIA clock hint constant. In each boot, collect ambient and
matched-load Settings sweeps and repeat the wheel gesture with desktop duplication
(`tools/window-touch-to-display.py --workload wheel`). If adding CPU contention, use a fixed
number of normal-priority workers only during the loaded phase, and record the measured
other-host cores anyway. Compare post-to-HID and HID-to-changed-pixels separately within
overlapping other-host load ranges; otherwise the priority comparison is confounded.

## Older iOS guests on Windows

Do not substitute a retail cloudOS or the phone's stock kernelcache to try an earlier
userland. The retail 26.4–26.6 cloudOS images omit the virtual iPhone components and
need a mixed kernel collection linked by macOS; a physical iPhone cache has the wrong
drivers. The Windows compatibility list uses prelinked cloudOS 26.1–26.4 beta builds.
iOS 18.6 also needs an older Metal driver and the matching ABI adapter; iOS 17.7's
upstream desktop experiment has no compatible Metal driver. See
[Earlier iOS versions](CREATE-ON-WINDOWS.md#earlier-ios-versions).

## v0.7.0 release benchmark (Windows)

The saved v0.6.0 QEMU (`build/stock-baseline`) against the packaged v0.7.0 QEMU, same phone (`final-1`, 1x), same
launcher defaults, one hold in the order stock, v0.7.0, v0.7.0, stock (`logs/perf/v070-final`), fresh boot per arm,
`--ready-after 840`, other host load 0.6–0.9 cores, guestbench checksum equal in all 12 runs:

| | stock 1 | v0.7.0 1 | v0.7.0 2 | stock 2 |
|---|---|---|---|---|
| guestbench s | 8.47 / 8.16 / 8.17 | 7.24 / 7.19 / 6.47 | 7.60 / 7.11 / 7.28 | 7.86 / 7.99 / 8.27 |

Every v0.7.0 run (6.47–7.60 s) is faster than every stock run (7.86–8.47 s); median 7.21 vs 8.16 s (−12%).
Scored with `tools/bench-gap-score.py` (medians): Settings scroll active fps 61.8 vs 57.8 warm and 45.5 vs 30.1 on
the first scroll after boot (that one also depends on post-boot work); Home pages 34.6 vs 35.6 warm (no change).
Boot to unlocked: 93.0 s for the second v0.7.0 boot vs 111.1 / 107.3 s stock; the first v0.7.0 boot took 271.6 s
because iOS didn't bring up its network card, an intermittent delay also seen with the old QEMU, so boot time is
not claimed.

### Settings prelaunch experiment (not adopted)

One `A B B A` pass on `final-1` compared normal boot (A) to opening Settings,
waiting 20 s, and returning Home (B). Photos reached verified foreground in
9.64 / 10.76 / 10.40 / 8.27 s, respectively. The warm-up itself took 34.9 and
36.2 s. The first stock boot was already at 320 s of vphoned uptime when sampled
versus 185–189 s for the others. The prelaunch load sample included QEMU, so it
cannot control for other host load during the Photos launch.

All Settings and Home sweeps lacked renderer stats and were invalid; the
launcher was not started with `REIMS_VGPU_STATS=1`. No scroll-speed or
frame-pacing claim is made, and no startup warm-up was added.

## Windows TCG lock and wake-up switches (on by default)

`VPHONE_EXC_NOBQL=1` (synchronous exceptions and ERET without the BQL when no EL-change hook needs it),
`VPHONE_LAZY_WORK=128` (halted vCPUs are flagged, not woken, for queued TLB work) and
`VPHONE_WORK_IN_LOOP=1` (a running vCPU does that work inside its execution loop) are set by
`tools/run-warwin.py` and `app/src/vm_config.rs` on Windows; each `0` restores QEMU's behaviour. The
getenv-once fix for `VR_GXF_CALLS` and the Windows MXCSR restore after `longjmp` need no switch.

Same-session A/B on `final-1` at 1x, two holds in both orders (`logs/perf/tcgcore-ab1`), fresh boot
per arm, other host load 0.6–1.0 cores in every sweep, guestbench checksum equal in all 12 runs:

| | stock A1 | stock A2 | switches B1 | switches B2 |
|---|---|---|---|---|
| guestbench s (3 runs) | 7.40 / 8.18 / 8.16 | 8.44 / 7.58 / 8.23 | 7.86 / 7.72 / 7.26 | 7.08 / 7.18 / 7.21 |
| Settings fps, warm runs 2–3 | 44.8 / 51.4 | 54.6 / 51.8 | 55.1 / 58.1 | 57.4 / 58.3 |
| Home fps, warm runs 2–3 | 35.6 / 32.3 | 35.6 / 27.0 | 37.9 / 40.2 | 50.1 / 42.4 |
| QEMU host cores during warm Settings | 4.47 / 3.18 | 3.11 / 3.09 | 2.99 / 3.04 | 2.93 / 3.05 |

Boot to unlocked (112.9 / 113.9 vs 91.6 / 128.4 s) did not change measurably.

## Windows TCG post-lock profile

The profiled iOS 26.6.2 guestbench pair in `logs/perf/tcgcore-ab1` used the same
25-second sampler window per arm. The earlier TcgCore exception and TLB work-queue
changes lowered sampled vCPU kernel CPU time from 7.84 to 5.67 seconds; vCPU user
time was 25.56 vs. 25.19 seconds. Thread sampling also captures parked threads, so
exclude `windows-wait` when ranking flat samples. In the tuned arm, generated
code was 61.0% of the remaining samples, page walk/fill functions 4.4%, the
victim TLB lookup 3.0%, TB lookup and branch helpers 2.8%, all atomic lookup/RMW
helpers 2.4%, and crypto/CRC helpers 0.22%. These are profile shares, not speedups.

Two independent, Windows-only QEMU experiments are off by default:

- `VPHONE_ATOMIC_FAST=1`: an aligned atomic RMW whose read/write TLB tags both
  match exactly needs no full-entry metadata load. Dirty, watched, unaligned,
  MMIO and subpage accesses still use the original helper path. A synthetic
  host model measured 4.325 → 3.195 ns per clean lookup; this excludes guest
  compilation and is not a result for iOS or the actual atomic instruction.
- `VPHONE_TLB_MIN_BITS=11`: set a 2,048-entry minimum in active MMU modes when
  resizing, vs. the existing 1,024 floor. It does not enlarge modes at startup.
  A direct-map model of 1,024 deliberately aliasing pages produced 262,144 →
  1,024 main TLB misses; contiguous pages gave 1,024 in both cases. This is an
  adversarial example, not a measured conflict rate. Actual win depends on the
  addresses iOS uses, the victim hit rate, and the cost of flushing larger tables.

Do not add a branch to skip scans of freshly emptied victim TLBs without first
measuring the hit/miss mix. A Windows host model was 26% faster with all tables
empty, but 19% to 53% slower with 25% to 75% of tables empty and randomly
interleaved. No production change to the victim scan was retained.


## Windows guest graphics path (GpuPath, 2026-11-28)

**The Settings gap95 is mostly idle time, not stalls.** `warwin-bench.py`'s `guest_gap_p95_ms` is the
p95 of a window's ~11 per-second longest gaps, which is their maximum. Over 111 archived Settings
windows (`logs/perf/**`, `logs/agents/**`, `logs/traces/**`) the maximum fell on the window's last
stats second in 62: the 1.5 s tail after the final swipe, where the scroll has come to rest and iOS
drops to about 1 Hz (values cluster at 970–980 ms). In most other warm runs it fell on the first
second, whose gap reaches back to a frame seconds before the window (4–5.7 s). Median reported
gap95 914 ms; 389 ms without the last second. Warm runs (2 and 3) without the first and last second
peak at ~150–200 ms. `tools/bench-gap-score.py` scores runs that way (first stats second dropped,
seconds ending after `wall − tail + 0.5 s` dropped) and reports run 1 apart from the warm runs.
Home page sweeps keep their inter-swipe idle (no swipe timestamps in the JSON): their act_gapmed is
~400 ms in every run.

**Run 1's slow first sweep tracks guest background load, not GPU first use.** In 39 archived run-1
Settings sweeps, all on the warm persistent GPU cache, the 31 with non-render guest processes
(SpringBoard, siriactionsd, runningboardd, …) at ≥ 0.5 cores — all taken 10.3–10.8 min after boot
with `--ready-after 600` — had median active fps 23.7 and active max gap 1067 ms (vCPU host time
4.4–6.4 cores); the 8 with that load ≤ 0.3 cores (10.4–14.6 min) had 49.3 fps and 244 ms, about
warm. Their Settings scroll was also the boot's first. Correlation of that load with run-1 fps
−0.59. A/B runs whose boots shift by a minute move run 1 in or out of this burst; use
`--ready-after 840` and report run 1 separately.

**The GPU path is mostly idle in long gaps.** In the 3x trace (`logs/traces/vgpu-D.trace`) run-1
Settings gaps of 515–598 ms had 49–149 ms of host work outstanding (FIFO commands, doorbell
pickups, command buffers); FIFO handlers over 5 ms summed to 299 ms in run 1 and 122 ms in run 2.
Pipeline makings (`creation_pipelines_made` +3..7, `variant_pipelines_made` +3..8 per gap) appear
only in run 1.

**A persistent pipeline/shader cache already exists and survives boots.** reims-vgpu-vulkan keeps
translations and per-pipeline driver records in `$HOME/.cache/reims-vgpu-vulkan` and its pipeline
records in `$HOME/.cache/reims-vgpu-vulkan-pipelines`; the launcher pins `HOME` to
`D:\warwin\Warwin\cache` (`WARWIN_CACHE` overrides), and each device runs a warm pass over the
records at open. Diagnostics: `METAL2VULKAN_LOG_PIPELINES=1` (one line per render `VkPipeline`:
wall ms, wait, record loaded or missed), `REIMS_VGPU_LOG=off,reims_vgpu_vulkan::records=info`
(warm pass summary).

**IOSurface ring trace.** The IOSurface device's ring (map/unmap of guest IOSurfaces) is a
guest-visible round trip that `REIMS_VGPU_TRACE` did not record, so a trace counted it as host
idle. reims-vgpu `agent-GpuPath` adds `sfdb` (its doorbell) and `sfcmd` (each command's ring read
to its interrupt); `tools/vgpu-trace-analyze.py` counts them as host busy.

## Windows virtual battery and wall clock

iOS 26.6.2 has a native `AppleVirtualPlatformPowerSource` driver that matches PCI
`106b:1a07`. The opt-in QEMU device uses that interface instead of overlaying the status bar,
interposing Settings, or creating a guest polling daemon. It samples
`GetSystemPowerStatus` every five running seconds. On the desktop host, the direct Win32
call took 0.330 µs/read median across five 50,000-read samples (0.296–0.341 µs); with Python
FFI overhead it took 0.625 µs/read. The native call costs roughly 0.0000066% of one host core
at that period. This is not a measurement of total emulator idle cost.

Do not change QEMU's `-rtc` to local time to fix the status bar. The virtual hardware RTC
already carries UTC; iOS applies its own IANA zone for display. Nor can an RTC offset undo
timed's stale filesystem timestamp at startup. `WARWIN_HOST_CLOCK=1` offers UTC through
vphoned once it is available, once per minute while running, and when an owned pause ends.
Windows ICU converts the host's zone identifier; setting a guest timezone by numeric offset
alone would lose daylight-saving rules.
