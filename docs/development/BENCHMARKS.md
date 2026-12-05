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

## After Phase 1

_To be filled at Checkpoint 1: re-measure idle CPU, and show that a slow/hung
remote no longer affects local render/flash latency (blink cadence holds while a
probe hangs)._
