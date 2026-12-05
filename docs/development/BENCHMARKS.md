# Benchmarks

Reference host: the author's local workstation (Arch Linux, AMD). Targets in the
v2 brief are goals to validate, not guarantees.

## Baseline — before Phase 1 (commit e97cab8, 2026-12-05)

Live deployment: local → `nerd@swarmctl.sh`, `kaiju@gpu-compute` (2 SSH tiers
probed), plus local agent panes.

| Metric | Baseline |
|---|---|
| Daemon idle CPU (10s sample) | ~0.8% of one core |
| `scan()` cold, with live SSH probes | 0.267 s |
| `scan()` warm, cache hit (local only) | 0.050 s |

**Key observation (defect #4):** the blink/flash loop runs *after* `scan()`
returns, and `scan()` blocks on the slowest due SSH probe (bounded by
`REMOTE_TIMEOUT`). A slow or hung host therefore delays flashing and all local
state updates by up to that timeout. The 0.267 s cold figure is with two healthy,
fast hosts; a single unreachable host would inflate it to the timeout.

## After Phase 1 (Checkpoint 1)

| Metric | Baseline | After | Note |
|---|---|---|---|
| Daemon idle CPU | ~0.8%/core (w/ 2 remotes) | ~0.58%/core (isolated) | prober 1s idle-tick is negligible |
| Render-path scan | 0.267 s cold / 0.050 s warm, **blocks on slow host** | **0.035 s, SSH-free** | `scan(probe=False)` never does SSH |
| Flash while a host hangs | delayed up to REMOTE_TIMEOUT | **unaffected** | prober thread; integration test asserts blink keeps toggling |

The decisive change: remote SSH is off the render path entirely. A slow/hung/
unreachable host now delays only the background prober, so local detection, state
writes, and ✋/💥 flashing continue at full cadence. Verified by
`tests/integration.py::test_nonblocking_flash_while_probe_hangs` (monkeypatches
`remote_probe` to hang; blink keeps toggling) and by the render-path scan timing
above (0.035 s with remote targets present and zero probing).

Live (new code, real fleet, read-only `check`): authoritative remote propagation
confirmed (`swarmctl` resolved via "remote watcher authoritative"); an
auth-denied host fell back to its visible local screen rather than a false 🔴;
native hook honored; no crash.
