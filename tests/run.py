#!/usr/bin/env python3
"""Dependency-free regression suite for tmux-agent-watch.

Run:  python3 tests/run.py            (unit tests; no tmux/network needed)
      python3 tests/run.py -v         (verbose: print every case)

Unit tests import the single-file module directly and exercise the pure
functions (classify, parse_remote_records, and the state-engine helpers added
in v2). Integration tests that need a real tmux live in tests/integration.py
and are run separately, against throwaway `tmux -f /dev/null` servers only.
"""
import importlib.util
import os
import sys

REPO = os.path.join(os.path.dirname(__file__), '..', 'tmux-agent-watch.py')


def load():
    spec = importlib.util.spec_from_file_location('taw', os.path.abspath(REPO))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_FAILS = []
_N = 0
_VERBOSE = '-v' in sys.argv


def check(cond, label, detail=''):
    global _N
    _N += 1
    if cond:
        if _VERBOSE:
            print(f'  ok   {label}')
    else:
        print(f'  FAIL {label}  {detail}')
        _FAILS.append(label)


def eq(got, want, label):
    check(got == want, label, f'(got {got!r}, want {want!r})')


# ---------------------------------------------------------------------------
# Fixtures. Real captures are marked REAL; the rest are synthetic footers built
# from the dialects documented in memory / prior captures.
# ---------------------------------------------------------------------------
F = {}

# REAL: Claude Code generating (captured from a live session).
F['claude_generating'] = """\
● Some earlier output line here for context padding one
● Another earlier line two
✻ Galloping… (4m 35s · ↓ 17.0k tokens · thought for 6s)
  ⎿  Tip: Use /btw to ask a side question without interrupting Claude

─────────────────────────────────── tmux-agent-watch-v2-phase1 ─
❯
─────────────────────────────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt"""

# Claude running a bash tool.
F['claude_tool'] = """\
● Bash(ls -la)
  ⎿  Running…
✻ Working… (3s · ↓ 1.1k tokens)
❯
  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt"""

# Claude waiting on background agents.
F['claude_subagents'] = """\
✻ Waiting for 2 background agents to finish (12s · esc to interrupt)
❯
  ⏵⏵ auto mode on (shift+tab to cycle)"""

# Claude idle composer.
F['claude_ready'] = """\
● Done. Let me know what's next.
❯
  ⏵⏵ auto mode on (shift+tab to cycle)"""

# Claude approval prompt (permission request).
F['claude_approval'] = """\
Bash command
  rm -rf build/
Do you want to proceed?
❯ 1. Yes
  2. Yes, and don't ask again
  3. No, and tell Claude what to do differently
  esc to cancel · tab to amend"""

# Error banner, no live interrupt affordance.
F['claude_error'] = """\
● Calling the model…
  ⎿  API Error: Request failed (overloaded_error)

❯"""

# A finished turn that merely MENTIONS an error in prose while still working
# (must NOT be classified as error — a live interrupt affordance is present).
F['claude_working_mentions_error'] = """\
✻ Investigating… (8s · ↓ 2.0k tokens)
  The traceback shows a connection error in the logs we're reading.
❯
  esc to interrupt"""

# Hermes idle (its ☤ status bar + commands hint; no live turn).
F['hermes_ready'] = """\
  ✦ Tip: press ? for shortcuts

─ 1m15s · read 1 page · 11:18 PM ─
❯ Plan a feature, then build it step by step
 ☤ qwen3-30b · ~42K/98K · [████░░░] ~44% · ↑ 19 t/s   / commands · @ files · ! shell"""

# Codex interactive question (numbered choices + its footer dialect).
F['codex_question'] = """\
  Question 2/2 (1 unanswered)
  Which specialists should be staffed in this foundation?

  › 1. Three planning roles (Recommended)
    2. All v0.4 roles
    3. None of the above

  tab to add notes | enter to submit all | ←/→ to navigate questions | esc to interrupt"""

# Plain shell — not an agent at all.
F['plain_shell'] = """\
user@host:~/proj$ ls
file1  file2  README.md
user@host:~/proj$ """

# A turn the user interrupted, now back at the composer (NOT a completion).
F['claude_cancelled'] = """\
● Running a long thing
  ⎿  Interrupted · What should Claude do instead?
❯
  ⏵⏵ auto mode on (shift+tab to cycle)"""


def test_classify():
    m = load()
    # name/command give agent identity; screens drive the state.
    cases = [
        ('claude_generating', 'claude', 'claude', 'work'),
        ('claude_tool',       'claude', 'claude', 'tool'),
        ('claude_subagents',  'claude', 'claude', 'subagents'),
        ('claude_ready',      'claude', 'claude', 'ready'),
        ('claude_approval',   'claude', 'claude', 'wait'),
        ('claude_error',      'claude', 'claude', 'error'),
        ('claude_working_mentions_error', 'claude', 'claude', 'work'),
        ('hermes_ready',      'python3', 'python3', 'ready'),
        ('codex_question',    'codex',  'codex',  'wait'),
        ('plain_shell',       'zsh',    'zsh',    ''),
    ]
    for key, name, cmd, want in cases:
        state, _reason = m.classify(F[key], name, cmd)
        eq(state, want, f'classify[{key}]')
    # A cancelled turn classifies ready but is tagged [interrupted] so the
    # done-latch won't show ✅ for it; a clean finish is not tagged.
    st, reason = m.classify(F['claude_cancelled'], 'claude', 'claude')
    eq(st, 'ready', 'classify[cancelled]: ready')
    check('[interrupted]' in reason, 'classify[cancelled]: tagged interrupted')
    _st, clean_reason = m.classify(F['claude_ready'], 'claude', 'claude')
    check('[interrupted]' not in clean_reason, 'classify[ready]: clean, no tag')


def test_parse_remote_records():
    m = load()
    SEP = '\x1e'
    # New-format record: pane, sess, name, cmd, title, active, agent, done
    new = (SEP + 'AWBEGIN\n'
           + SEP + 'AWSOCK\tdefault\n'
           + SEP + 'AWP\t%1\tq\tclaude\tnode\t\t1\tclaude\ton\n'
           + 'screen line one\nscreen line two\n'
           + SEP + 'AWE\n'
           + SEP + 'AWEND\n')
    rows = m.parse_remote_records(new)
    check(len(rows) == 1, 'parse: one new-format row', f'(got {len(rows)})')
    if rows:
        r = rows[0]
        eq(r[0], '%1', 'parse: pane id')
        eq(r[8], 'claude', 'parse: proc_agent')
        eq(r[9], 'on', 'parse: remote_done')

    # Old 8-field record (no done field) must still parse (backwards compat).
    old = (SEP + 'AWBEGIN\n'
           + SEP + 'AWSOCK\tdefault\n'
           + SEP + 'AWP\t%2\tq\tcodex\tnode\t\t1\tcodex\n'
           + 'older remote screen\n'
           + SEP + 'AWE\n'
           + SEP + 'AWEND\n')
    rows = m.parse_remote_records(old)
    check(len(rows) == 1, 'parse: one old-format row', f'(got {len(rows)})')
    if rows:
        eq(rows[0][8], 'codex', 'parse(old): proc_agent')
        eq(rows[0][9], '', 'parse(old): remote_done defaults empty')


def _rec(pane, screen, agent='claude', done='', state='', native='', alive=False,
         sess='q', name='claude', cmd='node', title='', active='1'):
    # 13-tuple matching parse_remote_records output.
    return (pane, sess, name, cmd, title, screen, 'default', active, agent,
            done, state, native, alive)


def test_remote_states_authoritative():
    m = load()
    # Live watcher publishes state=tool; screen would classify as plain work.
    recs = [_rec('%1', F['claude_generating'], state='tool', alive=True)]
    best, _counts, _details, _done = m.remote_states(recs)
    eq(best[0], 'tool', 'remote_states: trusts live watcher state (tool over screen)')

    # Same screen, but no live watcher -> fall back to screen classification.
    recs = [_rec('%1', F['claude_generating'], state='tool', alive=False)]
    best, _c, _d, _done = m.remote_states(recs)
    eq(best[0], 'work', 'remote_states: watcher-less tier falls back to screen')

    # Live watcher reporting empty = authoritatively no agent (not "unavailable").
    recs = [_rec('%1', F['claude_generating'], state='', alive=True)]
    best, _c, _d, _done = m.remote_states(recs)
    eq(best[0], '', 'remote_states: live watcher empty state => no agent')


def test_parse_liveness_and_state():
    m = load()
    SEP = '\x1e'
    rec = (SEP + 'AWBEGIN\n' + SEP + 'AWSOCK\tdefault\t1\n'
           + SEP + 'AWP\t%1\tq\tclaude\tnode\t\t1\tclaude\ton\ttool\twork\n'
           + 'screen\n' + SEP + 'AWE\n' + SEP + 'AWEND\n')
    rows = m.parse_remote_records(rec)
    if check(len(rows) == 1, 'parse: AWSOCK+state row', f'(got {len(rows)})') or rows:
        r = rows[0]
        eq(r[10], 'tool', 'parse: remote_state')
        eq(r[11], 'work', 'parse: remote_native')
        eq(r[12], True, 'parse: watcher_alive flag')


def test_screen_stale():
    m = load()
    sm = {}
    key = ('sock', '%1', 1234, '999')
    # First sighting at t=0: active, records baseline, stays active.
    s, _ = m._screen_stale('work', 'r', key, 'FRAME-A', sm, 60.0, 0.0)
    eq(s, 'work', 'stale: first active frame stays work')
    # Same frozen frame at t=70 (> 60s threshold): escalate to stale.
    s, _ = m._screen_stale('work', 'r', key, 'FRAME-A', sm, 60.0, 70.0)
    eq(s, 'stale', 'stale: frozen >= threshold escalates')
    # Frame changes at t=80: progress resumed, back to work (timer reset).
    s, _ = m._screen_stale('work', 'r', key, 'FRAME-B', sm, 60.0, 80.0)
    eq(s, 'work', 'stale: changed frame resets to work')
    # Idle state drops the key (never stale while ready).
    s, _ = m._screen_stale('ready', 'r', key, 'FRAME-B', sm, 60.0, 200.0)
    eq(s, 'ready', 'stale: ready unchanged')
    check(key not in sm, 'stale: idle drops freeze timer')
    # Disabled (stale_after=0) or no key -> never escalates even if frozen.
    sm2 = {}
    m._screen_stale('work', 'r', key, 'X', sm2, 0.0, 0.0)
    s, _ = m._screen_stale('work', 'r', key, 'X', sm2, 0.0, 9999.0)
    eq(s, 'work', 'stale: stale_after=0 disables')
    s, _ = m._screen_stale('work', 'r', None, 'X', {}, 60.0, 9999.0)
    eq(s, 'work', 'stale: key=None (authoritative) never stale')


def test_priority_order():
    m = load()
    P = m.PRIORITY
    # The documented visible roll-down ordering must hold.
    order = ['', 'ready', 'disconnected', 'subagents', 'work', 'tool', 'stale',
             'error', 'wait']
    for lo, hi in zip(order, order[1:]):
        check(P[lo] < P[hi], f'priority {lo} < {hi}', f'({P.get(lo)} vs {P.get(hi)})')


def test_goal_active_marker():
    """A Claude `/goal` keeps the agent looping, so its turn-end work→ready blip
    must NOT latch ✅. The reliable signal is the documented persistent marker
    "◎ /goal active (…)" Claude renders above the input box; GOAL_ACTIVE detects
    it so the done-latch (run_watch) can suppress ✅ while it's present, and allow
    ✅ again once it's gone (goalless finish, or the moment a goal completes)."""
    m = load()
    g = m.GOAL_ACTIVE
    # REAL capture: the marker as it renders, right-aligned above the composer.
    goal_screen = (
        '  ※ recap: finishing everything that needs no input from you.\n'
        '                                        ◎ /goal active (9h)\n'
        '────────────────────────────────────────────────────────────\n'
        '❯ \n')
    check(bool(g.search(goal_screen)), 'goal marker: detected on live screen')
    # Spacing variant (no space after the sigil) still matches.
    check(bool(g.search('◎/goal  active (2m)')), 'goal marker: tight spacing')
    # Negatives: a user merely typing /goal in the composer must NOT trip it,
    # nor must clearing it, nor an unrelated line mentioning a goal.
    check(not g.search('❯ /goal active'), 'goal marker: typed /goal active (no ◎) ignored')
    check(not g.search('❯ /goal clear'), 'goal marker: /goal clear ignored')
    check(not g.search('● my goal is to finish the active task'), 'goal marker: prose ignored')


def test_asleep_threshold_default():
    """asleep_after_for falls back to ASLEEP_AFTER when the tmux option is unset
    or unreadable (no server), and the 😴 overlay is wired into WINDOW_FLAG."""
    m = load()
    check(m.ASLEEP_AFTER > 0, 'asleep: positive default threshold')
    # No reachable tmux server on this bogus socket -> default.
    eq(m.asleep_after_for('/nonexistent/aw-test.sock'), m.ASLEEP_AFTER,
       'asleep: unreadable option -> default')
    check('@agentwatch_asleep' in m.WINDOW_FLAG and '😴' in m.WINDOW_FLAG,
          'asleep: 😴 overlay present in WINDOW_FLAG')


def main():
    print('tmux-agent-watch unit tests')
    for t in (test_classify, test_parse_remote_records, test_priority_order,
              test_remote_states_authoritative, test_parse_liveness_and_state,
              test_screen_stale, test_goal_active_marker,
              test_asleep_threshold_default):
        t()
    print(f'\n{_N - len(_FAILS)}/{_N} checks passed'
          + (f'; {len(_FAILS)} FAILED' if _FAILS else ''))
    return 1 if _FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
