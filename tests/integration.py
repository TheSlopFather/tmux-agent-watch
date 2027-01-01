#!/usr/bin/env python3
"""Integration tests against throwaway `tmux -f /dev/null` servers only.

Never touches a production tmux session. Requires `tmux` on PATH.
Run:  python3 tests/integration.py [-v]
"""
import importlib.util
import os
import subprocess
import sys
import time

REPO = os.path.join(os.path.dirname(__file__), '..', 'tmux-agent-watch.py')
_FAILS, _N, _V = [], 0, '-v' in sys.argv


def load():
    spec = importlib.util.spec_from_file_location('taw', os.path.abspath(REPO))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def eq(got, want, label):
    check(got == want, label, f'(got {got!r}, want {want!r})')


def check(cond, label, detail=''):
    global _N
    _N += 1
    if cond:
        if _V:
            print(f'  ok   {label}')
    else:
        print(f'  FAIL {label}  {detail}')
        _FAILS.append(label)


class Server:
    """A throwaway tmux server with no user config and a unique socket."""
    def __init__(self):
        self.sock = f'/tmp/tawit-{os.getpid()}-{int(time.time()*1e6)}.sock'

    def tmux(self, *a):
        return subprocess.run(['tmux', '-f', '/dev/null', '-S', self.sock, *a],
                              capture_output=True, text=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.tmux('kill-server')
        try:
            os.unlink(self.sock)
        except OSError:
            pass


def test_native_lifecycle_clear():
    """Stale @agentwatch_native_state on a pane with no live agent is cleared."""
    m = load()
    with Server() as s:
        s.tmux('new-session', '-d', '-s', 't', '-n', 'sh', '-x', '120', '-y', '30',
               'exec sleep 600')
        pane = s.tmux('display-message', '-p', '#{pane_id}').stdout.strip()
        s.tmux('set', '-p', '-t', pane, '@agentwatch_native_state', 'work')
        w = m.scan(s.sock, remote_cache={}, remote_memory={}, stale_memory={})
        left = s.tmux('show-option', '-p', '-qv', '-t', pane,
                      '@agentwatch_native_state').stdout.strip()
        eq(left, '', 'native lifecycle: abandoned native state cleared')
        eq(w.get(list(w)[0], ('',))[0] if w else '', '',
           'native lifecycle: window falls through to no-agent')


def test_native_not_false_stale():
    """A native-backed 'work' pane whose screen never changes must NOT go stale."""
    m = load()
    with Server() as s:
        # A pane whose screen is static; mark it natively working.
        s.tmux('new-session', '-d', '-s', 't', '-n', 'claude', '-x', '120', '-y', '30',
               'printf "static frame\\n"; exec sleep 600')
        pane = s.tmux('display-message', '-p', '#{pane_id}').stdout.strip()
        s.tmux('set', '-p', '-t', pane, '@agentwatch_native_state', 'work')
        # Note: no live agent process here, so the lifecycle guard would clear the
        # native state. To isolate the staleness question we instead assert via the
        # helper: a native (key=None) observation is never escalated even if frozen.
        st, _ = m._screen_stale('work', 'r', None, 'static frame', {}, 1.0, 9999.0)
        eq(st, 'work', 'native-backed observation exempt from frozen-screen stale')


def _run_latch_scenario(m, s, win_seq, goal=False):
    """Drive run_watch with a scripted sequence of window states (monkeypatched
    scan) in a helper thread; return the final @agentwatch_done for the window.
    goal=True sets the 4th tuple element (a /goal is active) on every step."""
    import threading
    import signal
    wl = dict(l.split() for l in s.tmux('list-windows', '-t', 't',
              '-F', '#{window_name} #{window_id}').stdout.strip().splitlines())
    W = wl['w']
    state = {'win': {W: ('', 'r', False, goal)}}
    m.scan = lambda socket, **kw: state['win']
    result = {}

    def driver():
        for st, reason in win_seq:
            state['win'] = {W: (st, reason, False, goal)}
            time.sleep(5)  # > DEMOTE_CONFIRM * INTERVAL
        result['done'] = s.tmux('show-option', '-w', '-t', W, '-qv',
                                '@agentwatch_done').stdout.strip()
        s.tmux('kill-server')
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=driver, daemon=True).start()
    try:
        m.run_watch(s.sock)
    except KeyboardInterrupt:
        pass
    return result.get('done', '?')


def test_done_clear_on_view():
    """A tab that finished UNSEEN clears the moment you view it (no leave needed);
    one that finished while focused lingers and clears on leave."""
    import threading
    import signal
    for scenario in ('unseen', 'focused'):
        m = load()
        with Server() as s:
            s.tmux('new-session', '-d', '-s', 't', '-n', 'w', '-x', '80', '-y', '24')
            s.tmux('new-window', '-d', '-n', 'other', 'exec sleep 600')
            wl = dict(l.split() for l in s.tmux('list-windows', '-t', 't',
                      '-F', '#{window_name} #{window_id}').stdout.strip().splitlines())
            W, O = wl['w'], wl['other']
            # Focus depends on scenario at the moment of finishing.
            s.tmux('select-window', '-t', (W if scenario == 'focused' else O))
            st = {'win': {W: ('', 'r', False)}}
            m.scan = lambda socket, **kw: st['win']
            seen = {}

            def driver():
                st['win'] = {W: ('work', 'r', False)}
                time.sleep(5)
                st['win'] = {W: ('ready', 'r', False)}   # finishes
                time.sleep(5)
                seen['after_finish'] = s.tmux('show-option', '-w', '-t', W, '-qv',
                                              '@agentwatch_done').stdout.strip()
                if scenario == 'unseen':
                    s.tmux('select-window', '-t', W)       # VIEW it (no leave)
                    time.sleep(5)
                    seen['after_view'] = s.tmux('show-option', '-w', '-t', W, '-qv',
                                                '@agentwatch_done').stdout.strip()
                else:  # focused at finish: still focused -> lingers; then leave
                    time.sleep(3)
                    seen['while_focused'] = s.tmux('show-option', '-w', '-t', W, '-qv',
                                                   '@agentwatch_done').stdout.strip()
                    s.tmux('select-window', '-t', O)       # leave
                    time.sleep(5)
                    seen['after_leave'] = s.tmux('show-option', '-w', '-t', W, '-qv',
                                                 '@agentwatch_done').stdout.strip()
                s.tmux('kill-server')
                os.kill(os.getpid(), signal.SIGINT)

            threading.Thread(target=driver, daemon=True).start()
            try:
                m.run_watch(s.sock)
            except KeyboardInterrupt:
                pass
            if scenario == 'unseen':
                eq(seen.get('after_finish'), 'on', 'clear-on-view: ✅ set when finished unseen')
                eq(seen.get('after_view'), '', 'clear-on-view: viewing clears it (no leave)')
            else:
                eq(seen.get('while_focused'), 'on', 'finished-focused: ✅ lingers while viewing')
                eq(seen.get('after_leave'), '', 'finished-focused: clears on leave')


def test_mirror_lower_tier_ack():
    """A cross-tier mirror ✅ is acknowledged from the LOWER tier: view the tab +
    leave clears it (no nested-window switching), it stays cleared while the upper
    tier is still done, and a fresh finish re-shows it."""
    import threading
    import signal
    m = load()
    with Server() as s:
        s.tmux('new-session', '-d', '-s', 't', '-n', 'w', '-x', '80', '-y', '24')
        s.tmux('new-window', '-d', '-n', 'other', 'exec sleep 600')
        wl = dict(l.split() for l in s.tmux('list-windows', '-t', 't',
                  '-F', '#{window_name} #{window_id}').stdout.strip().splitlines())
        W, O = wl['w'], wl['other']
        s.tmux('select-window', '-t', O)
        # remote_done flag (3rd tuple element) is the "upper tier has ✅" signal.
        st = {'remote': True}
        m.scan = lambda socket, **kw: {W: ('ready', 'r', st['remote'])}
        got = {}

        def dn():
            return s.tmux('show-option', '-w', '-t', W, '-qv', '@agentwatch_done').stdout.strip()

        def driver():
            time.sleep(4); got['mirrored'] = dn()                 # unfocused -> ✅ on
            s.tmux('select-window', '-t', W); time.sleep(4); got['viewing'] = dn()   # seen, still on
            s.tmux('select-window', '-t', O); time.sleep(4); got['after_leave'] = dn()  # acked -> off
            time.sleep(4); got['stays_cleared'] = dn()            # still off though upper still done
            st['remote'] = False; time.sleep(4); got['upper_cleared'] = dn()  # off; ack reset
            st['remote'] = True; time.sleep(4); got['new_finish'] = dn()      # re-mirrored -> on
            s.tmux('kill-server'); os.kill(os.getpid(), signal.SIGINT)

        threading.Thread(target=driver, daemon=True).start()
        try:
            m.run_watch(s.sock)
        except KeyboardInterrupt:
            pass
        eq(got.get('mirrored'), 'on', 'mirror: ✅ shown while upper done + unseen here')
        eq(got.get('viewing'), 'on', 'mirror: still ✅ while viewing (pre-leave)')
        eq(got.get('after_leave'), '', 'mirror: view+leave at lower tier clears it')
        eq(got.get('stays_cleared'), '', 'mirror: stays cleared while upper still done')
        eq(got.get('new_finish'), 'on', 'mirror: a fresh upper finish re-shows ✅')


def test_emoji_map():
    """Every state renders its intended emoji via WINDOW_FLAG."""
    m = load()
    want = {'wait': '✋', 'error': '💥', 'stale': '⚠️', 'tool': '⚙️', 'work': '👨‍💻',
            'subagents': '⏳', 'disconnected': '🔴', 'ready': '🧑‍🔧'}
    with Server() as s:
        s.tmux('new-session', '-d', '-s', 't', '-x', '80', '-y', '24')
        for state, emoji in want.items():
            s.tmux('set', '-w', '@agentwatch_state', state)
            s.tmux('set', '-wu', '@agentwatch_done')
            got = s.tmux('display-message', '-p', m.WINDOW_FLAG).stdout.strip()
            eq(got, emoji, f'emoji[{state}]')
        # done overlay on ready -> ✅
        s.tmux('set', '-w', '@agentwatch_state', 'ready')
        s.tmux('set', '-w', '@agentwatch_done', 'on')
        got = s.tmux('display-message', '-p', m.WINDOW_FLAG).stdout.strip()
        eq(got, '✅', 'emoji[ready+done]')
        # asleep overlay on ready -> 😴 ...
        s.tmux('set', '-wu', '@agentwatch_done')
        s.tmux('set', '-w', '@agentwatch_asleep', 'on')
        got = s.tmux('display-message', '-p', m.WINDOW_FLAG).stdout.strip()
        eq(got, '😴', 'emoji[ready+asleep]')
        # ... but ✅ done still wins over 😴.
        s.tmux('set', '-w', '@agentwatch_done', 'on')
        got = s.tmux('display-message', '-p', m.WINDOW_FLAG).stdout.strip()
        eq(got, '✅', 'emoji[ready+asleep+done] -> ✅ wins')
        # asleep is an overlay on ready only: an active state ignores it.
        s.tmux('set', '-wu', '@agentwatch_done')
        s.tmux('set', '-w', '@agentwatch_state', 'work')
        got = s.tmux('display-message', '-p', m.WINDOW_FLAG).stdout.strip()
        eq(got, '👨‍💻', 'emoji[work+asleep] -> work, asleep ignored')


def test_done_latch():
    """✅ latches on a real finish, not on denied/cancelled/error transitions."""
    scenarios = [
        ([('work', 'r'), ('ready', 'r')],                 False, 'on',  'work->ready finishes'),
        ([('wait', 'r'), ('ready', 'r')],                 False, '',    'wait->ready (denied) no ✅'),
        ([('work', 'r'), ('ready', 'r [interrupted]')],   False, '',    'cancelled turn no ✅'),
        ([('work', 'r'), ('error', 'r'), ('ready', 'r')], False, '',    'error->ready no ✅'),
        # A /goal looping the agent: the work→ready blip is a loop iteration, not a
        # finished task, so no ✅ while the "◎ /goal active" marker is up.
        ([('work', 'r'), ('ready', 'r')],                 True,  '',    'work->ready under /goal no ✅'),
    ]
    for seq, goal, want, label in scenarios:
        m = load()  # fresh module per scenario (run_watch holds a flock)
        with Server() as s:
            s.tmux('new-session', '-d', '-s', 't', '-n', 'w', '-x', '120', '-y', '30',
                   'exec sleep 600')
            s.tmux('new-window', '-d', '-n', 'other', 'exec sleep 600')
            s.tmux('select-window', '-t', 't:other')  # keep 'w' unfocused
            got = _run_latch_scenario(m, s, seq, goal=goal)
        eq(got, want, f'done-latch: {label}')


def test_nonblocking_flash_while_probe_hangs():
    """A hung SSH probe must not stop the flash loop. remote_probe is monkeypatched
    to hang; a 'wait' window must keep toggling @agentwatch_blink regardless."""
    import threading
    import signal
    m = load()
    with Server() as s:
        s.tmux('new-session', '-d', '-s', 't', '-n', 'w', '-x', '80', '-y', '24')
        # Monkeypatch: scan returns a 'wait' window and registers a fake target so
        # the prober calls probe_due -> remote_probe (hung). scan itself is instant.
        W = s.tmux('display-message', '-p', '#{window_id}').stdout.strip()

        def fake_scan(socket, **kw):
            out = kw.get('targets_out')
            if out is not None:
                d, lk = out
                ctx = lk if lk is not None else __import__('contextlib').nullcontext()
                with ctx:
                    d.clear()
                    d['fake'] = {'host': 'hung.invalid', 'opts': []}
            return {W: ('wait', 'r', False)}

        hung = threading.Event()

        def hung_probe(target):
            hung.set()
            time.sleep(60)  # simulate a host that never answers
            return [], 'timeout', 0

        m.scan = fake_scan
        m.remote_probe = hung_probe

        samples = []

        def sampler():
            # wait until the prober is actually stuck in a probe, then sample blink
            hung.wait(timeout=10)
            for _ in range(8):
                samples.append(s.tmux('show-option', '-gv', '@agentwatch_blink').stdout.strip())
                time.sleep(0.5)
            s.tmux('kill-server')
            os.kill(os.getpid(), signal.SIGINT)

        threading.Thread(target=sampler, daemon=True).start()
        try:
            m.run_watch(s.sock)
        except KeyboardInterrupt:
            pass
        toggles = sum(1 for a, b in zip(samples, samples[1:]) if a != b)
        check(hung.is_set(), 'nonblocking: probe actually hung')
        check(toggles >= 2, 'nonblocking: flash kept toggling while probe hung',
              f'(blink samples={samples})')


def test_asleep_after_idle():
    """A window that stays 🧑‍🔧 ready past @agentwatch_asleep_after gets the 😴
    overlay (@agentwatch_asleep=on); any activity clears it again."""
    import threading
    import signal
    m = load()
    with Server() as s:
        s.tmux('new-session', '-d', '-s', 't', '-n', 'w', '-x', '80', '-y', '24',
               'exec sleep 600')
        s.tmux('new-window', '-d', '-n', 'other', 'exec sleep 600')
        s.tmux('select-window', '-t', 't:other')       # keep 'w' unfocused
        s.tmux('set', '-g', '@agentwatch_asleep_after', '3')  # seconds, for the test
        wl = dict(l.split() for l in s.tmux('list-windows', '-t', 't',
                  '-F', '#{window_name} #{window_id}').stdout.strip().splitlines())
        W = wl['w']
        st = {'win': {W: ('ready', 'r', False, False)}}
        m.scan = lambda socket, **kw: st['win']
        seen = {}

        def asleep_flag():
            return s.tmux('show-option', '-w', '-t', W, '-qv',
                          '@agentwatch_asleep').stdout.strip()

        def driver():
            time.sleep(7)                  # > asleep_after, several scans
            seen['idle'] = asleep_flag()
            st['win'] = {W: ('work', 'r', False, False)}  # agent wakes up
            time.sleep(4)
            seen['active'] = asleep_flag()
            s.tmux('kill-server')
            os.kill(os.getpid(), signal.SIGINT)

        threading.Thread(target=driver, daemon=True).start()
        try:
            m.run_watch(s.sock)
        except KeyboardInterrupt:
            pass
    eq(seen.get('idle'), 'on', 'asleep: 😴 set after staying ready past threshold')
    eq(seen.get('active'), '', 'asleep: cleared the moment the agent is active')


def main():
    if not subprocess.run(['sh', '-c', 'command -v tmux'],
                          capture_output=True).returncode == 0:
        print('tmux not found; skipping integration tests')
        return 0
    print('tmux-agent-watch integration tests')
    for t in (test_native_lifecycle_clear, test_native_not_false_stale,
              test_emoji_map, test_done_latch, test_done_clear_on_view,
              test_mirror_lower_tier_ack, test_asleep_after_idle,
              test_nonblocking_flash_while_probe_hangs):
        t()
    print(f'\n{_N - len(_FAILS)}/{_N} checks passed'
          + (f'; {len(_FAILS)} FAILED' if _FAILS else ''))
    return 1 if _FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
