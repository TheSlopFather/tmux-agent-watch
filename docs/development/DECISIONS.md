# Decisions & validated defects

## Validated defects (Phase 0, against source at e97cab8)

1. **Remote state not propagated authoritatively.** `REMOTE_COLLECT` emits
   `@agentwatch_done` but not `@agentwatch_state`/`@agentwatch_native_state`
   (inventory `-F`, ~L153/L155; `AWP` emit ~L174). `remote_states()` re-classifies
   the captured screen, discarding the authoritative state a healthy remote watcher
   already published. → Fix #1.
2. **Native bypasses screen.** In `scan()` the `if native:` branch appends the
   native state and does **not** `capture-pane`; only the `else` captures. So native
   panes get no tool/subagents enrichment and contribute nothing to the freeze
   check. → Fix #2.
3. **False staleness / masking.** Staleness hashes `window_content` **per window**;
   native panes contribute an empty buffer (false-stale risk) and a busy sibling
   pane's changing content masks another pane's stall. → Fix #2/#3.
4. **Blocking render path.** `run_watch`'s blink/flash loop runs after `scan()`
   returns, and `scan()` blocks on the slowest due SSH probe → a hung host delays
   flashing + local updates. → Fix #4.
5. **Completion false positives.** The done-latch fires on any active/wait→ready,
   so a denied/answered prompt or cancelled turn can latch ✅. → Fix #6.
6. **Native lifecycle.** `@agentwatch_native_state` is a pane option with no
   invalidation; survives agent exit / pane reuse / missed final hook. → Fix #5.

## Decisions

- **Freshness guard for authoritative remote state:** trust a remote's
  `@agentwatch_state` only when the remote reports a **live watcher** (collector
  checks the remote pid-file + `kill -0`). A watcher-less or dead-watcher remote
  falls back to screen classification. Avoids trusting a stale option value.
- **Phase 1 stays single-file** (no `core/adapters/transport` split yet) to keep
  `taw push` trivial. Modularization is a Phase 2+ decision.
- **Phase 1 adds only one new state (🔴 disconnected).** The other brief-proposed
  states (❓🧠⏸️🔄📦🔘) need adapter-level evidence and are deferred to Phase 3,
  per "never confidently report a state that cannot be reliably determined."
- **Execution:** Phase 1 done directly (one cohesive daemon file; changes
  interact). Subagent parallelism is reserved for Phase 3 (per-agent adapters +
  upstream hook/event research), where independent workstreams exist.
