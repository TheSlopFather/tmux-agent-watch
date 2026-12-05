# Checkpoints

Tracks the v2 overhaul roadmap (see the `/plan` brief). Each checkpoint is an
independently deployable improvement.

## Phase 0 — Assessment & baseline  ✅ done (2026-12-05)
- Branch `v2-phase1-reliability` off `main` (e97cab8).
- Stdlib-only regression suite added (`tests/run.py`): characterization tests for
  `classify()` across real + synthetic agent footers, `parse_remote_records`
  (new + old 8-field), and `PRIORITY` ordering. 24/24 green at baseline.
- Performance baseline recorded in `BENCHMARKS.md`.
- Suspected defects validated against source (see `DECISIONS.md`).

## Phase 1 — Immediate reliability  ✅ done (Checkpoint 1 reached)
Fixes (each: failing test → smallest fix → green → small commit):
1. [x] Authoritative remote state propagation (+ watcher-liveness freshness guard)
2. [x] Native + screen complementary; kill false staleness on native panes
3. [x] Per-agent (per-pane) progress/freshness tracking
4. [x] Nonblocking remote polling (background prober thread)  ← land last
5. [x] Native-state lifecycle validation (process identity + TTL)
6. [x] Completion-transition correctness (no ✅ on denied/cancelled/error)
7. [x] 🔴 disconnected state for hard-down tiers

**Checkpoint 1:** deployable reliability release. STOP, deliver summary, user
deploys before Phase 2.

## Phases 2–5 — deferred
Evidence engine · agent adapters · structured fleet protocol · aggregate/detailed
display · diagnostics (`taw inspect/events/record/replay`) · hardening.
