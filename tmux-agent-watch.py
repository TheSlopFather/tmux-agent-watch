#!/usr/bin/env python3
"""tmux agent-watch v5: base-only watcher with diagnostic SSH probing.

Install ONLY on the outer tmux host:
    python3 tmux-agent-watch-installer-v5.py
Uninstall:
    python3 tmux-agent-watch-installer-v5.py --uninstall

Local Claude Code uses optional native event hooks for reliable state changes.
Remote tmux instances can be queried over noninteractive SSH, including
hidden windows, without installing software on the remote host.
Requires Python 3, tmux, and SSH on the base host.
"""
import argparse
import contextlib
import json
import fcntl
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import threading
import os
from pathlib import Path
import re
import shutil
import signal
import shlex
import subprocess
import sys
import time
from datetime import datetime

HOME = Path.home()
BIN = HOME / '.local/bin/tmux-agent-watch'
TAW_ALIAS = HOME / '.local/bin/taw'
STATE_DIR = HOME / '.local/state/tmux-agent-watch'
CLAUDE_SETTINGS = HOME / '.claude/settings.json'
CLAUDE_HOOK_MARKER = '.local/bin/tmux-agent-watch" event '
MARK_START = '# >>> tmux-agent-watch base-only >>>'
MARK_END = '# <<< tmux-agent-watch base-only <<<' 
# Tab emoji, checked in display-priority order: ✋ wait, 💥 error, ⚠️ stale,
# ⚙️ tool, 👨‍💻 work (generating), ⏳ subagents, 🔴 disconnected, ✅ done, 😴 asleep, 🧑‍🔧 ready.
# ✅ "done" is an overlay carried by @agentwatch_done (set when the agent finished
# a turn) on top of the ready state; it shows a steady ✅ until you've viewed the
# tab and navigated away again (then it reverts to 🧑‍🔧 ready). 😴 "asleep" is a
# second overlay (@agentwatch_asleep) on ready: a window that has sat 🧑‍🔧 ready,
# with nothing happening, for a long time (ASLEEP_AFTER) is dormant. ✅ still wins
# over 😴, so an unseen finish never hides behind the sleeper.
WINDOW_FLAG = ('#{?#{==:#{@agentwatch_state},wait}, ✋,'
               '#{?#{==:#{@agentwatch_state},error}, 💥,'
               '#{?#{==:#{@agentwatch_state},stale}, ⚠️,'
               '#{?#{==:#{@agentwatch_state},tool}, ⚙️,'
               '#{?#{==:#{@agentwatch_state},work}, 👨‍💻,'
               '#{?#{==:#{@agentwatch_state},subagents}, ⏳,'
               '#{?#{==:#{@agentwatch_state},disconnected}, 🔴,'
               '#{?#{==:#{@agentwatch_done},on}, ✅,'
               '#{?#{&&:#{==:#{@agentwatch_state},ready},#{==:#{@agentwatch_asleep},on}}, 😴,'
               '#{?#{==:#{@agentwatch_state},ready}, 🧑‍🔧,}}}}}}}}}}')
# Flashing is reserved for information you must act on NOW: an agent waiting on
# you (state==wait) or one that errored/crashed (state==error). The busy and ✅
# done states are informational, so they do NOT flash. Rather than the SGR blink
# attribute — which terminals drive off their own timer (urxvt resets it on every
# keypress/mouse move, so the flash stops exactly when you're busy elsewhere, and
# kitty ignores it entirely) — the watcher drives the flash itself: it toggles the
# global @agentwatch_blink option a few times a second while any such window exists
# and forces a status redraw. The format inverts the tab (reverse video) on the
# "on" phase, a reliable flash on any terminal. Applied only to the non-current
# window format, so focusing the window stops it.
FLASH_WHEN = ('#{||:#{==:#{@agentwatch_state},wait},'
              '#{==:#{@agentwatch_state},error}}')
FLASH_ON = '#{?#{&&:' + FLASH_WHEN + ',#{==:#{@agentwatch_blink},on}},#[reverse],}'
FLASH_OFF = '#{?' + FLASH_WHEN + ',#[noreverse],}'
BLINK_PERIOD = 0.5
INTERVAL = 2.0
# How often the background prober wakes to refresh due remote targets. Probing
# itself is still gated by REMOTE_INTERVAL per target; this is just the heartbeat
# that decouples SSH latency from the render loop.
PROBER_TICK = 1.0
# Consecutive scans an active→idle demotion (e.g. work→ready) must persist
# before it is applied, so a brief spinner-less gap mid-turn doesn't flicker
# the emoji. Escalations apply immediately.
DEMOTE_CONFIRM = 2
REMOTE_INTERVAL = 8.0
REMOTE_TIMEOUT = 12.0
# Keep serving the last successful remote probe for this long when a probe
# fails/times out, so a hidden-window agent's emoji does not flicker on a
# single dropped SSH poll. A genuinely unreachable host clears after this.
REMOTE_GRACE = 30.0
REMOTE_LINKS = HOME / '.config/tmux-agent-watch/remotes.json'
# Dedicated, passphrase-less probe key used for every read-only probe when
# present. It lets an unattended watcher authenticate one hop down (e.g. a jump
# box → a fleet host) without an ssh-agent or per-host ssh_config, so deep
# nesting "just works": `taw push` drops an authorized copy on each tier.
#
# It lives OUTSIDE ~/.ssh on purpose. A keyring SSH agent (gcr/gnome-keyring)
# auto-imports any key sitting in ~/.ssh; once this restricted, forced-command
# key is in the agent, a bare `ssh host` offers it and the server can accept it
# INSTEAD of a login key, running the read-only collector in place of a shell.
# Keeping the key in ~/.config keeps it out of that auto-import path entirely.
# A legacy ~/.ssh/agentwatch is migrated here by migrate_legacy_key().
AGENTWATCH_KEY = HOME / '.config' / 'tmux-agent-watch' / 'agentwatch'
LEGACY_AGENTWATCH_KEY = HOME / '.ssh' / 'agentwatch'

# Urgency ranking used everywhere classified states are combined (per-pane,
# per-window, and when rolling up nested/remote tmux tiers). A tab inherits the
# MOST urgent state of any agent beneath it. The active turn is split into finer
# states; "stale" (an active turn whose screen has frozen) and "error" are the
# attention-worthy escalations; "done" is a per-window overlay on ready (latched
# when a window fell from an active state to ready). "disconnected" marks a tier
# whose monitoring connection is down (we can't see its agents — not idle, not a
# failure of theirs); it outranks idle so a dead tier never looks ready, but sits
# below any state we can still observe. Full VISIBLE roll-down:
#   ✋ wait > 💥 error > ⚠️ stale > ⚙️ tool > 👨‍💻 work > ⏳ subagents > 🔴 disconnected > ✅ done > 🧑‍🔧 ready
#   (needs you)        (something wrong)      (busy)                     (unreachable)      (idle)
PRIORITY = {'': 0, 'ready': 1, 'disconnected': 2, 'subagents': 3, 'work': 4,
            'tool': 5, 'stale': 6, 'error': 7, 'wait': 8}

# Read-only remote inventory. The login tmux server is not necessarily the
# default socket: users commonly run tmux -L or -S. Search own UID's tmux
# sockets and report an explicit error if none can be inspected.
REMOTE_COLLECT = r''' 
# This script is streamed over SSH: nothing is installed or written remotely.
TMUX_BIN="$(command -v tmux 2>/dev/null)"
if [ -z "$TMUX_BIN" ]; then
  for candidate in /usr/bin/tmux /usr/local/bin/tmux "$HOME/.local/bin/tmux"; do
    if [ -x "$candidate" ]; then TMUX_BIN="$candidate"; break; fi
  done
fi
if [ -z "$TMUX_BIN" ]; then echo 'AWERROR tmux executable not found in remote PATH' >&2; exit 3; fi
# Find the agent process even if the window is named zsh or its UI footer
# disappears while the window is hidden. Export only the agent label, never
# arbitrary command-line arguments from the remote host.
agent_under_root() {
  root="$1"
  case "$root" in ''|*[!0-9]*) return ;; esac
  command -v ps >/dev/null 2>&1 || return
  command -v awk >/dev/null 2>&1 || return
  ps -eo pid=,ppid=,args= 2>/dev/null | awk -v root="$root" '
  {
    pid=$1; parent[pid]=$2
    line=$0
    sub(/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+[[:space:]]+/, "", line)
    command_line[pid]=tolower(line)
  }
  END {
    for (pid in parent) {
      a=command_line[pid]; label=""
      if (a ~ /(^|[\/[:space:]])claude([\/[:space:]._-]|$)/ || a ~ /@anthropic-ai\/claude-code/) label="claude"
      else if (a ~ /(^|[\/[:space:]])hermes([\/[:space:]._-]|$)/ || a ~ /hermes-agent/) label="hermes"
      else if (a ~ /(^|[\/[:space:]])codex([\/[:space:]._-]|$)/) label="codex"
      else if (a ~ /(^|[\/[:space:]])gemini([\/[:space:]._-]|$)/ || a ~ /gemini-cli/) label="gemini"
      else if (a ~ /(^|[\/[:space:]])opencode([\/[:space:]._-]|$)/) label="opencode"
      else if (a ~ /(^|[\/[:space:]])aider([\/[:space:]._-]|$)/) label="aider"
      if (!label) continue
      current=pid
      for (depth=0; depth<40 && current>1; depth++) {
        if (current == root) { print label; exit }
        if (!(current in parent)) break
        current=parent[current]
      }
    }
  }'
}
# Is a watcher daemon publishing authoritative @agentwatch_state for this socket?
# The base trusts the remote's state only when so (a freshness guard); otherwise
# it re-classifies the captured screen, as older/watcher-less tiers require.
watcher_alive() {
  s="$1"
  command -v ps >/dev/null 2>&1 || { printf 0; return; }
  case "$s" in default) pat='tmux-agent-watch _watch' ;; *) pat="tmux-agent-watch _watch $s" ;; esac
  if ps -eo args= 2>/dev/null | grep -F "$pat" | grep -qv 'grep'; then printf 1; else printf 0; fi
}
# Always enumerate *all* windows, never rely on selected/active client.
emit_panes() {
  sock="$1"
  fields='#{pane_id}@@AWF@@#{session_name}@@AWF@@#{window_name}@@AWF@@#{pane_current_command}@@AWF@@#{pane_title}@@AWF@@#{window_active}@@AWF@@#{pane_pid}@@AWF@@#{@agentwatch_done}@@AWF@@#{@agentwatch_state}@@AWF@@#{@agentwatch_native_state}'
  if [ "$sock" = default ]; then
    inventory="$("$TMUX_BIN" list-panes -a -F "$fields" 2>/dev/null)" || return 1
  else
    inventory="$("$TMUX_BIN" -S "$sock" list-panes -a -F "$fields" 2>/dev/null)" || return 1
  fi
  [ -n "$inventory" ] || return 1
  # Report whether a watcher daemon for this socket is live, so the base can
  # trust the published @agentwatch_state (authoritative) instead of re-scraping
  # screens — but only from a healthy, compatible tier.
  printf '\036AWSOCK\t%s\t%s\n' "$sock" "$(watcher_alive "$sock")"
  # Split on a PRINTABLE sentinel, never a raw control byte: tmux < 3.6
  # (e.g. 3.5a) octal-escapes non-printable bytes in -F output (\034),
  # which breaks IFS field splitting on the remote host.
  printf '%s\n' "$inventory" | while IFS= read -r line; do
    rest=$line
    pane=${rest%%@@AWF@@*};   rest=${rest#*@@AWF@@}
    sess=${rest%%@@AWF@@*};   rest=${rest#*@@AWF@@}
    name=${rest%%@@AWF@@*};   rest=${rest#*@@AWF@@}
    cmd=${rest%%@@AWF@@*};    rest=${rest#*@@AWF@@}
    title=${rest%%@@AWF@@*};  rest=${rest#*@@AWF@@}
    active=${rest%%@@AWF@@*}; rest=${rest#*@@AWF@@}
    pid=${rest%%@@AWF@@*};    rest=${rest#*@@AWF@@}
    done=${rest%%@@AWF@@*};   rest=${rest#*@@AWF@@}
    state=${rest%%@@AWF@@*};  rest=${rest#*@@AWF@@}
    native=$rest
    case "$pane" in %*) ;; *) continue ;; esac
    agent="$(agent_under_root "$pid" | head -n 1)"
    printf '\036AWP\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$pane" "$sess" "$name" "$cmd" "$title" "$active" "$agent" "$done" "$state" "$native"
    if [ "$sock" = default ]; then
      "$TMUX_BIN" capture-pane -p -J -t "$pane" 2>/dev/null ||
        "$TMUX_BIN" capture-pane -p -t "$pane" 2>/dev/null ||
        "$TMUX_BIN" capture-pane -a -p -t "$pane" 2>/dev/null
    else
      "$TMUX_BIN" -S "$sock" capture-pane -p -J -t "$pane" 2>/dev/null ||
        "$TMUX_BIN" -S "$sock" capture-pane -p -t "$pane" 2>/dev/null ||
        "$TMUX_BIN" -S "$sock" capture-pane -a -p -t "$pane" 2>/dev/null
    fi | tail -n 90
    printf '\036AWE\n'
  done
}
printf '\036AWBEGIN\n'
found=0
if [ -n "${1:-}" ]; then
  sock="$1"
  if [ ! -S "$sock" ]; then echo "AWERROR explicit tmux socket not found: $sock" >&2; exit 4; fi
  emit_panes "$sock" || { echo "AWERROR cannot query tmux socket: $sock" >&2; exit 4; }
  found=1
else
  for directory in "${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)" "/tmp/tmux-$(id -u)"; do
    [ -d "$directory" ] || continue
    for sock in "$directory"/*; do
      [ -S "$sock" ] || continue
      # Avoid querying the same socket twice when TMUX_TMPDIR points at /tmp.
      case " $seen " in *" $sock "*) continue ;; esac
      seen="$seen $sock"
      if emit_panes "$sock"; then found=$((found+1)); fi
    done
  done
  if [ "$found" -eq 0 ]; then
    if emit_panes default; then found=1; fi
  fi
fi
printf '\036AWEND\n'
if [ "$found" -eq 0 ]; then echo 'AWERROR no accessible tmux server sockets for remote user' >&2; exit 4; fi
''' 

# Signals are intentionally conservative: explicit selection dialogs are much
# more reliable than a bare idle terminal cursor.
CHOICES = re.compile(r'(?im)^\s*(?:[❯›>➜]\s*)?(?:[1-9][.)]\s*)?(?:yes(?:,|\b)|no(?:,|\b)|allow\b|deny\b|reject\b|approve\b|once\b|always\b)')
EXPLICIT = re.compile(
    r'(?i)(?:do you want to proceed\?|do you want to make this edit\?|'
    r'do you want to (?:allow|run|approve|execute)\b|permission (?:request|required|needed)|'
    r'(?:approve|allow|deny) (?:this|the) (?:tool|command|action|request)|'
    r'waiting for (?:your )?(?:approval|confirmation|permission)|'
    r'approval (?:required|requested)|allow once|allow always|always allow|'
    r'allow for this session|esc to cancel.{0,35}tab to amend|'
    r'would you like to (?:allow|approve|run|proceed)|'
    r'press (?:enter|return) to (?:confirm|accept|approve))'
)
# Footer affordances of an awaiting-input dialog. Includes codex's interactive
# question/approval prompt, whose footer reads e.g. "tab to add notes | enter to
# submit all | ←/→ to navigate questions | esc to interrupt" — a numbered choice
# list the human must answer. Its only interrupt-style token is "esc to
# interrupt" (shared with a live turn), so it is NOT listed here; the submit /
# navigate / notes tokens are specific to a blocking prompt and let the
# agent+numbered wait branch win before the generic INTERRUPT→work matcher.
DECISION_FOOTER = re.compile(r'(?i)(?:esc to cancel|tab to amend|enter to select|arrow keys|accept.{0,30}reject|allow.{0,30}deny|enter to submit|navigate questions|tab to add notes)')
NUMBERED = re.compile(r'(?m)^\s*[❯›>]?\s*[1-9][.)]\s+\S+')
AGENT_NAMES = re.compile(r'(?i)(?:\bhermes\b|\bclaude\b|\bcodex\b|\bgemini\b|\bopencode\b|\bopen.?code\b|\baider\b|\b(?:copilot|cursor)\b)')
AGENT_UI = re.compile(r'(?i)(?:hermes agent|hermes cli|claude code|openai codex|gemini cli|opencode|context left|bypass permissions|accept edits|shift\+tab to cycle)')
# Hermes' persistent status bar is its most reliable fingerprint: the bar opens
# with the caduceus sigil ☤ and (idle) closes with the "/ commands · @ files ·
# ! shell" hint. Its window is often named just "python3", and the screen text
# is an unreliable identity cue — a Hermes session researching AI agents prints
# other agents' names, so keyword matching flickers on/off as the view scrolls
# and the emoji vanishes whenever none happen to be on screen. This chrome is
# always at the bottom, so detect Hermes from it instead.
HERMES_UI = re.compile(r'☤|/\s*commands\b[^\n]*@\s*files\b[^\n]*!\s*shell\b')
# Screen changes are NEVER proof of agent work. Typing also changes a screen.
# The remote fallback recognizes only explicit live UI signals, not activity
# inferred from terminal redraws or a session's scrollback.
BUSY = re.compile(
    r'(?im)(?:esc to interrupt|esc to stop|ctrl\+c to interrupt|'
    r'^(?:[ ⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✢✳✶✻*·]+)?\s*(?:thinking|working|running tool|'
    r'pondering|contemplating)\s*(?:[.…\-]|\(|$)|'
    r'\b(?:thinking|working)\s+[0-9]+s\b)'
)
# Only match real agent prompt characters here, never the generic shell '>'.
COMPOSER = re.compile(r'^\s*[❯›]\s*(?:.*)$')
HERMES_COMPOSER = re.compile(r'(?i)^\s*(?:you|message|prompt)\s*[>❯:]\s*(?:.*)$')
# Hermes draws a live activity bar like "── ⠋ Working… · 2m · ↓ 8.0k tok ──".
# A spinner glyph immediately before a word + ellipsis is a current-turn
# signal that does not occur in a quiescent pane's scrollback prose.
HERMES_SPINNER = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷✢✳✶✻✽'
HERMES_WORKING = re.compile('[' + HERMES_SPINNER + r']\s*[A-Za-z]+\s*(?:…|\.\.\.)')
# A visible interrupt/stop affordance is the strongest live-turn signal and is
# never inferred from screen redraws. Covers Claude's "esc to interrupt" and
# Hermes' dialect ("enter interrupt", "ctrl+c stop").
INTERRUPT = re.compile(r'(?i)(?:esc|enter|ctrl[\+-]c)\s+(?:to\s+)?(?:interrupt|stop)\b')
# Newer Claude Code "working" footer: a spinner glyph + a rotating (often
# whimsical) verb + ellipsis + a live elapsed timer, e.g.
#   "✢ Inferring… (45s · ↓ 3.6k tokens)"
# The verb set is huge, so match the STRUCTURE, not the word. The composer (❯)
# stays visible while working, so this must be detected before the composer→
# ready fallback, or a live turn is misreported as an idle pane awaiting a
# prompt. Also accept the bare token-delta timer form "(45s · ↓ 3.6k tokens)".
CLAUDE_WORKING = re.compile(
    r'(?m)(?:'
    # An animating spinner-glyph status line (=> a turn is live), excluding the
    # frozen "· done <time>" completion summary. Covers the whole rotating verb
    # set plus non-verb frames like "✻ Waiting for 2 background agents to
    # finish" and tool-use spinners. (Static bullets ●/◯ are NOT spinners.)
    r'^[ \t]*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✢✳✶✻✽✺✣✦✷✸✹✴✼❉❋*](?![^\n]*·\s*done\b)[^\n]*\S'
    # Or a streaming token-delta readout, with or without parens, e.g.
    # "3m 15s · ↓ 52.4k tokens" — shown only while a turn is producing output.
    r'|[↑↓]\s*[\d.,]+\s*[kKmM]?\s*tokens'
    # Or a parenthesised live elapsed timer in the footer, e.g. "(8s · …".
    r'|\(\s*\d+(?:\.\d+)?s\s*·'
    r')')

# Finer flavours of an active turn (👨‍💻 work splits into ⚙️ tool / ⏳ subagents).
# SUBAGENTS is reliable (Claude's "✻ Waiting for 2 background agents to finish").
# TOOL is best-effort — a visible tool/command-execution marker; when nothing
# matches, an active turn stays plain 👨‍💻 "work" (generating).
SUBAGENTS = re.compile(r'(?i)\bwaiting for \d+ (?:background |sub[- ]?)?'
                       r'(?:agent|task|job)s?\b')
TOOL = re.compile(r'(?im)^\s*⎿\s*(?:running|executing)\b'
                  r'|\brunning (?:tool|command|shell|bash|tests?|the command)\b'
                  r'|\bexecuting (?:a )?(?:command|tool|shell)\b'
                  r'|\brunning…|\btool call\b|\binvoking (?:tool|command)\b')
# 💥 error/crash banner. Conservative and footer-anchored to avoid flagging an
# agent that merely *mentions* an error in its output; paired in classify() with
# "no live interrupt affordance", so a turn actively working is never an error.
ERROR = re.compile(r'(?im)^\s*(?:⎿\s*|[●•]\s*|✗\s*|✘\s*)?'
                   r'(?:api error|request (?:failed|timed out)|overloaded|'
                   r'rate.?limit(?:ed)?|connection (?:error|reset|refused|closed)|'
                   r'fatal(?: error)?:|thread .*panicked|segmentation fault|'
                   r'traceback \(most recent call last\)|'
                   r'(?:unhandled|uncaught) (?:exception|error))\b')
# A turn that was interrupted/cancelled and returned to idle — NOT a completed
# task. Anchored to explicit result-line markers (not loose prose) so it suppress
# a false ✅ done without eating real completions. Detecting a *silently*
# cancelled turn (no marker) is an agent-adapter concern (Phase 3).
CANCELLED = re.compile(r'(?im)^\s*(?:⎿\s*)?(?:interrupted|cancell?ed|aborted)\b'
                       r'|\binterrupted\b[^\n]*what should'
                       r'|request (?:was )?(?:cancell?ed|interrupted)')
# A Claude Code `/goal` keeps the agent looping until its condition is met, so
# the work→ready blip at each turn boundary is NOT a finished task — showing ✅
# there is misleading. Claude renders a persistent "◎ /goal active (…)" marker
# above the input box while a goal runs (documented indicator); it vanishes once
# the goal is cleared or achieved. We detect that marker on the live screen and
# suppress ✅ while it's present — so ✅ shows only for a goalless finish, or the
# moment a goal completes (marker gone). Anchored on the ◎ sigil + "/goal active"
# so a user merely typing "/goal" in the composer doesn't trip it.
GOAL_ACTIVE = re.compile(r'◎\s*/goal\s+active')
# A turn whose captured screen has not changed for this long is treated as ⚠️
# stale (possibly hung): a live turn's spinner/timer animates every scan, so a
# frozen screen means nothing is actually progressing. Tunable per tier with
# `tmux set -g @agentwatch_stale_after <seconds>`; 0 disables staleness.
STALE_AFTER = 180.0
# A window that has sat idle (🧑‍🔧 ready, nothing happening) for this long is
# shown as 😴 asleep — a dormant agent you can safely ignore. Measured at the
# base from how long the rolled-up window has stayed ready, so it covers local
# AND remote agents alike. Tunable per tier with
# `tmux set -g @agentwatch_asleep_after <seconds>`; 0 disables the 😴 overlay.
ASLEEP_AFTER = 1800.0


def tmux_args(socket=None):
    return ['tmux'] + (['-S', socket] if socket else [])


def tmux_call(socket, *args, timeout=4):
    try:
        return subprocess.run(tmux_args(socket) + list(args), capture_output=True,
                              text=True, encoding='utf-8', errors='replace', timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return subprocess.CompletedProcess([], 1, '', '')


def socket_guess():
    # TMUX is /path/to/socket,pid,session when invoked from the OUTER session.
    inherited = os.environ.get('TMUX', '')
    if inherited and ',' in inherited:
        sock = inherited.split(',', 1)[0]
        if sock:
            return sock
    r = tmux_call(None, 'display-message', '-p', '#{socket_path}')
    return r.stdout.strip() if r.returncode == 0 else None


def state_file(socket):
    tag = hashlib.sha256(socket.encode('utf-8')).hexdigest()[:16]
    return STATE_DIR / (tag + '.pid')


def pid_is_ours(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    proc = Path('/proc') / str(pid) / 'cmdline'
    if proc.exists():
        try:
            cmd = proc.read_bytes().replace(b'\0', b' ').decode('utf-8', 'replace')
            return 'tmux-agent-watch' in cmd or 'install-tmux-agent-indicator-' in cmd
        except OSError:
            return False
    return True  # macOS/BSD: PID was taken from our private pid file.


def running_pid(socket):
    try:
        pid = int(state_file(socket).read_text().strip())
        return pid if pid_is_ours(pid) else None
    except (OSError, ValueError):
        return None


def set_state(socket, window, state):
    if state:
        tmux_call(socket, 'set-option', '-w', '-t', window, '@agentwatch_state', state)
    else:
        tmux_call(socket, 'set-option', '-wu', '-t', window, '@agentwatch_state')


def set_blink(socket, on):
    """Drive the flash: toggle the global phase and force a status redraw."""
    tmux_call(socket, 'set-option', '-g', '@agentwatch_blink', 'on' if on else 'off')
    tmux_call(socket, 'refresh-client', '-S')


def set_done(socket, window, on):
    """Mark/clear a window that finished a task while unfocused. The tab flashes
    while this is set; it's cleared the moment the window is browsed to."""
    if on:
        tmux_call(socket, 'set-option', '-w', '-t', window, '@agentwatch_done', 'on')
    else:
        tmux_call(socket, 'set-option', '-wu', '-t', window, '@agentwatch_done')


def set_asleep(socket, window, on):
    """Mark/clear a window as 😴 dormant (idle past ASLEEP_AFTER). An overlay on
    the ready state, like @agentwatch_done; never flashes."""
    if on:
        tmux_call(socket, 'set-option', '-w', '-t', window, '@agentwatch_asleep', 'on')
    else:
        tmux_call(socket, 'set-option', '-wu', '-t', window, '@agentwatch_asleep')


def window_flags(socket):
    """Return (active_window_ids, done_window_ids) in a single tmux pass.
    `active` are the current window of each session (what you're looking at);
    `done` carry an unseen-finish flag."""
    active, done = set(), set()
    r = tmux_call(socket, 'list-windows', '-a', '-F',
                  '#{window_id}\t#{window_active}\t#{@agentwatch_done}')
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            parts = line.split('\t')
            if len(parts) >= 3:
                if parts[1] == '1':
                    active.add(parts[0])
                if parts[2] == 'on':
                    done.add(parts[0])
    return active, done


def list_panes(socket):
    r = tmux_call(socket, 'list-panes', '-a', '-F', '#{pane_id}\t#{window_id}\t#{window_name}\t#{pane_current_command}')
    if r.returncode != 0:
        return None
    panes = []
    seen = set()
    for line in r.stdout.splitlines():
        parts = line.split('\t', 3)
        if len(parts) != 4:
            continue
        pane, window, name, command = parts
        if pane not in seen:
            seen.add(pane)
            panes.append((pane, window, name, command))
    return panes


def classify(screen, name='', command=''):
    """Return (state, reason), based on visible, current UI cues only."""
    lines = [line.rstrip() for line in screen.splitlines() if line.strip()]
    if not lines:
        return '', 'empty'
    focus_lines = lines[-12:]
    focus = '\n'.join(focus_lines)
    identity = name + '\n' + command + '\n' + '\n'.join(lines[:5] + lines[-8:])
    hermes_ui = bool(HERMES_UI.search(identity))
    agent = bool(AGENT_NAMES.search(identity) or AGENT_UI.search(identity) or hermes_ui)
    explicit = bool(EXPLICIT.search(focus))
    choices = len(CHOICES.findall(focus))
    hints = bool(DECISION_FOOTER.search(focus))
    if explicit and (choices >= 2 or hints or agent):
        return 'wait', 'approval/choice prompt'
    if agent and hints and (choices >= 2 or len(NUMBERED.findall(focus)) >= 2):
        return 'wait', 'interactive choice'

    # The composer may contain *typed text*. It remains idle until submitted;
    # never label it work because the screen or cursor changes.
    tail_lines = lines[-6:]
    composer = (any(COMPOSER.match(line) for line in tail_lines)
                or (agent and any(HERMES_COMPOSER.match(line) for line in tail_lines)))
    # A bare ASCII '>' is too generic for local screen detection; it is safe
    # only when the remote process tree confirms a live agent beneath the pane.
    if 'agentproc:' in command.lower() and agent:
        composer = composer or any(re.match(r'^\s*>\s*(?:.*)$', line) for line in tail_lines)


    # Recognize only current (bottom-of-screen) agent activity. In particular,
    # a historical 'Thinking...' line in scrollback must not override a prompt.
    recent = '\n'.join(lines[-4:])
    # Hermes publishes its state in a footer activity bar. Evaluate live-turn
    # (busy) signals BEFORE any composer, because Hermes keeps its composer
    # ("❯ type to redirect this turn") visible on screen while still working.
    hermes = bool(re.search(r'(?i)\bhermes\b', name + ' ' + command) or hermes_ui)
    # Footer region, widened to span the whole Hermes status block, with the
    # composer line(s) removed so typed/queued text cannot mask the bar.
    hermes_status = '\n'.join(l for l in lines[-6:]
                              if not COMPOSER.match(l)
                              and not HERMES_COMPOSER.match(l))
    # The flavour of an active turn: ⏳ waiting on sub-agents, ⚙️ running a tool,
    # else plain 👨‍💻 generating. Applied wherever a turn is detected below.
    wsub = ('subagents' if SUBAGENTS.search(focus)
            else 'tool' if TOOL.search(focus) else 'work')
    # An idle screen reached via an interrupted/cancelled turn is NOT a completed
    # task; tag the reason so the done-latch won't show ✅ for it.
    idle_tag = ' [interrupted]' if CANCELLED.search(focus) else ''
    # 💥 error: a crash/failure banner with NO live interrupt affordance (a turn
    # actively working, interruptible, is never an error even if "error" is on
    # screen). Checked before the work branches so it outranks them.
    if agent and ERROR.search(recent) and not INTERRUPT.search(recent):
        return 'error', 'error/crash banner'
    if agent and INTERRUPT.search(recent):
        return wsub, 'visible interrupt affordance'
    # Claude Code's working footer (spinner + verb… + live timer) stays on
    # screen alongside the composer; detect it before the composer→ready branch.
    # Skip it for Hermes: Hermes has its own dialect matchers below and prints
    # the same star glyphs (✦, ☤) as STATIC bullets in prose — e.g. its idle
    # "✦ Tip: …" welcome line — which the loose spinner branch would misread as
    # a live turn, flagging an idle Hermes as working.
    if agent and not hermes and CLAUDE_WORKING.search(focus):
        return wsub, 'working spinner/timer footer'
    if hermes and HERMES_WORKING.search(hermes_status):
        return wsub, 'Hermes TUI activity bar'
    # Fallback for spinner frames outside the known set: a gerund + ellipsis
    # followed by the bar's middot/pipe separator or end of line (not prose).
    if hermes and re.search(r'(?im)\b(?:thinking|working|running|generating|'
                            r'reflecting|planning|pondering|contemplating|searching|'
                            r'reading|writing|compiling|building)\b\s*(?:…|\.{2,})'
                            r'\s*(?:·|\||$)', hermes_status):
        return wsub, 'Hermes TUI busy status'
    if hermes and re.search(r'(?i)\b(?:pondering|contemplating)\b.{0,26}\(\d+(?:\.\d+)?s\)', hermes_status):
        return wsub, 'Hermes classic thinking animation'
    # Idle/ready: an explicit "ready" in the bar (possibly prefixed by
    # box-drawing/spinner/sigil glyphs) or the original bare form.
    if hermes and (re.search(r'(?im)^\W*ready\b', hermes_status)
                   or re.search(r'(?im)^\s*ready\s*(?:[·|].*)?$', hermes_status)):
        return 'ready', 'Hermes TUI ready status' + idle_tag
    if composer and (agent or any('shift+tab to cycle' in l.lower() for l in tail_lines)):
        return 'ready', 'visible agent input composer' + idle_tag
    if agent and BUSY.search(recent):
        return wsub, 'visible agent busy indicator'
    return '', 'no current agent state detected'


def native_state(socket, pane):
    r = tmux_call(socket, 'show-option', '-p', '-qv', '-t', pane,
                  '@agentwatch_native_state')
    value = r.stdout.strip() if r.returncode == 0 else ''
    return value if value in ('ready', 'work', 'wait') else ''


def clear_native(socket, pane):
    """Unset a pane's native state (used when the agent that set it is gone)."""
    tmux_call(socket, 'set-option', '-p', '-u', '-t', pane,
              '@agentwatch_native_state')


def saved_remote_links():
    try:
        data = json.loads(REMOTE_LINKS.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_remote_links(links):
    REMOTE_LINKS.parent.mkdir(parents=True, exist_ok=True)
    tmp = REMOTE_LINKS.with_suffix('.tmp')
    tmp.write_text(json.dumps(links, indent=2) + '\n', encoding='utf-8')
    os.chmod(tmp, 0o600)
    tmp.replace(REMOTE_LINKS)


def pane_process_ids(socket):
    r = tmux_call(socket, 'list-panes', '-a', '-F', '#{pane_id}\t#{pane_pid}')
    ids = {}
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            chunks = line.split('\t')
            if len(chunks) == 2 and chunks[1].isdigit():
                ids[chunks[0]] = int(chunks[1])
    return ids


def process_args(pid):
    try:
        raw = Path(f'/proc/{pid}/cmdline').read_bytes()
        return [x.decode('utf-8', 'replace') for x in raw.strip(b'\0').split(b'\0') if x]
    except OSError:
        return []


def child_pids(pid):
    try:
        return [int(x) for x in Path(f'/proc/{pid}/task/{pid}/children').read_text().split()]
    except (OSError, ValueError):
        return []


def ppid_of(pid):
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
        return int(stat.rsplit(')', 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def ancestry(pid=None, max_depth=40):
    pid = pid or os.getpid()
    result = []
    while pid > 1 and len(result) < max_depth and pid not in result:
        result.append(pid)
        pid = ppid_of(pid)
    return result


def ancestor_tmux_env(lineage):
    """Find TMUX/TMUX_PANE inherited by a shell/agent when hook env lacks it."""
    result = {}
    for pid in lineage:
        try:
            values = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
        except OSError:
            continue
        for item in values:
            for var in ('TMUX', 'TMUX_PANE'):
                if item.startswith((var+'=').encode()) and var not in result:
                    result[var] = item.partition(b'=')[2].decode('utf-8', 'replace')
        if len(result) == 2:
            break
    return result


def local_agent_descendant(pid):
    """Discover local agent children even if the tmux window is named shell."""
    if not pid:
        return ''
    queue = [(pid, 0)]
    seen = set()
    while queue and len(seen) < 150:
        current, depth = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        args = process_args(current)
        if args:
            exe = Path(args[0]).name.lower()
            if exe in ('claude', 'codex', 'hermes', 'gemini', 'opencode', 'aider'):
                return exe
            if 'claude-code' in exe or (exe in ('node', 'bun') and
                    any('claude-code' in a or '/claude/cli.js' in a for a in args[1:])):
                return 'claude'
        if depth < 5:
            queue.extend((p, depth+1) for p in child_pids(current))
    return ''


def local_tmux_sockets():
    result = []
    for folder in (Path(os.environ.get('TMUX_TMPDIR', '/tmp')) / f'tmux-{os.getuid()}',
                   Path('/tmp') / f'tmux-{os.getuid()}'):
        if not folder.is_dir():
            continue
        for sock in folder.iterdir():
            try:
                if sock.is_socket() and str(sock) not in result:
                    result.append(str(sock))
            except OSError:
                pass
    return result


def find_hook_pane():
    """Resolve current pane even if Claude sanitizes TMUX_PANE (known bug)."""
    lineage = ancestry()
    env = {**ancestor_tmux_env(lineage), **{k: v for k, v in os.environ.items()
                                                if k in ('TMUX', 'TMUX_PANE') and v}}
    desired_pane = env.get('TMUX_PANE', '')
    desired_sock = env.get('TMUX', '').split(',', 1)[0]
    candidates = [desired_sock] if desired_sock else []
    candidates.extend(x for x in local_tmux_sockets() if x not in candidates)
    candidates.append(None)  # default server fallback
    matches = []
    for sock in candidates:
        r = tmux_call(sock, 'list-panes', '-a', '-F', '#{pane_id}\t#{pane_pid}')
        if r.returncode != 0:
            continue
        for item in r.stdout.splitlines():
            parts = item.split('\t')
            if len(parts) != 2 or not parts[1].isdigit():
                continue
            pane, root = parts[0], int(parts[1])
            # Prefer a pane whose shell/command is in our actual ancestry;
            # never guess from cwd or select the active pane of another user.
            if root in lineage:
                return sock, pane
            if pane == desired_pane and (not desired_sock or sock == desired_sock):
                matches.append((sock, pane))
    if len(matches) == 1:
        return matches[0]
    return None, None


def parse_ssh_args(args):
    """Extract destination and relevant connection options from a running ssh.

    Does not use a shell or execute remote commands supplied by the process.
    """
    if not args or Path(args[0]).name != 'ssh':
        return None
    opts = []
    host = None
    i = 1
    takes_arg = set('bBcDEeFIiJLlmOopRSWw')
    keep = set('FipJlo')
    while i < len(args):
        arg = args[i]
        if arg == '--':
            i += 1
            break
        if not arg.startswith('-') or arg == '-':
            break
        if len(arg) >= 2 and arg[1] in takes_arg:
            key = arg[1]
            val = arg[2:] if len(arg) > 2 else (args[i + 1] if i + 1 < len(args) else '')
            if not val:
                return None
            if not arg[2:]:
                i += 1
            if key in keep:
                opts.extend(['-' + key, val])
        i += 1
    if i < len(args):
        host = args[i]
    # Avoid options or whitespace becoming host arguments. OpenSSH config
    # aliases, user@hosts, and IPv6 addresses without spaces are supported.
    if not host or not re.fullmatch(r'[\w.\-:@\[\]%]+', host) or host.startswith('-'):
        return None
    return {'host': host, 'opts': opts}


def discovered_ssh(pid):
    """Linux /proc: find ssh running under the tmux pane (not other panes)."""
    queue = [(pid, 0)]
    seen = set()
    while queue and len(seen) < 100:
        current, depth = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        result = parse_ssh_args(process_args(current))
        if result:
            return result
        if depth < 5:
            queue.extend((c, depth + 1) for c in child_pids(current))
    return None



def process_descendants(pid, max_nodes=200, max_depth=8):
    """All processes beneath a tmux pane's initial shell (Linux /proc)."""
    if not pid:
        return set()
    seen = set()
    todo = [(pid, 0)]
    while todo and len(seen) < max_nodes:
        current, depth = todo.pop(0)
        if current in seen:
            continue
        seen.add(current)
        if depth < max_depth:
            todo.extend((child, depth + 1) for child in child_pids(current))
    return seen


def local_nested_index(outer_socket):
    """Map attached LOCAL nested tmux clients to their servers.

    Unlike grep of the outer pane's screen, client_pid maps an attached nested
    tmux server back to the process inside the outer tmux pane. This works
    when the nested pane contains an SSH process in a *hidden* window.
    """
    index = {}
    for sock in local_tmux_sockets():
        if sock == outer_socket:
            continue
        clients = tmux_call(sock, 'list-clients', '-F', '#{client_pid}', timeout=2)
        if clients.returncode != 0:
            continue
        client_pids = {int(x) for x in clients.stdout.split() if x.isdigit()}
        if not client_pids:
            continue
        nested_panes = list_panes(sock) or []
        index[sock] = (client_pids, nested_panes, pane_process_ids(sock))
    return index


def linked_nested_servers(root_pid, index, max_levels=3):
    """Resolve local nested tmux clients, including multi-level nested clients."""
    if not root_pid:
        return []
    linked = []
    root_pids = [root_pid]
    seen = set()
    for _ in range(max_levels):
        new_pids = []
        for root in root_pids:
            children = process_descendants(root)
            for sock, (clients, panes, pids) in index.items():
                if sock in seen or not (children & clients):
                    continue
                seen.add(sock)
                linked.append((sock, panes, pids))
                new_pids.extend(pids.values())
        if not new_pids:
            break
        root_pids = new_pids
    return linked


def ssh_agent_for_pid(pid):
    """Reuse the agent socket that an existing interactive SSH process uses."""
    try:
        env = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    except OSError:
        return None
    for item in env:
        if item.startswith(b'SSH_AUTH_SOCK='):
            path = item.split(b'=', 1)[1].decode('utf-8', 'replace')
            try:
                if Path(path).is_socket():
                    return path
            except OSError:
                return None
    return None


def _is_live_socket(path):
    try:
        return bool(path) and Path(path).is_socket()
    except OSError:
        return False


def discover_live_agent_socket(preferred=None):
    """Find a usable ssh-agent socket for a non-interactive probe.

    Prefers an explicit path, then the current environment, then well-known
    runtime locations (gnome-keyring/gcr, systemd, forwarded agents). Returns
    None if nothing live is found, letting ssh fall back to on-disk keys.
    """
    runtime = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    candidates = [preferred, os.environ.get('SSH_AUTH_SOCK'),
                  f'{runtime}/gcr/ssh', f'{runtime}/keyring/ssh',
                  f'{runtime}/ssh-agent.socket']
    try:
        candidates += sorted(str(p) for p in Path('/tmp').glob('ssh-*/agent.*'))
    except OSError:
        pass
    for cand in candidates:
        if _is_live_socket(cand):
            return cand
    return None


def discovered_ssh_targets(pid):
    """Detect all SSH subprocesses under one pane (not just the first)."""
    matches = []
    for child in process_descendants(pid):
        parsed = parse_ssh_args(process_args(child))
        if parsed:
            agent = ssh_agent_for_pid(child)
            if agent:
                parsed['ssh_auth_sock'] = agent
            matches.append(parsed)
    # Uniqueness without dependence on process enumeration order.
    return list({(t['host'], tuple(t.get('opts', [])), t.get('ssh_auth_sock')): t
                 for t in matches}.values())

def parse_remote_records(output, session_filter=None):
    """Parse all remote panes; keep socket identity and foreground metadata."""
    if '\x1eAWBEGIN\n' not in output or '\x1eAWEND\n' not in output:
        return []
    rows = []
    current_socket = 'unknown'
    socket_alive = False  # is a watcher publishing authoritative state for it?
    segments = output.split('\x1e')
    for index, segment in enumerate(segments):
        if segment.startswith('AWSOCK\t'):
            parts = segment.split('\n', 1)[0][7:].split('\t')
            current_socket = parts[0]
            socket_alive = len(parts) >= 2 and parts[1] == '1'
        elif segment.startswith('AWP\t'):
            head, sep, rest = segment.partition('\n')
            cells = head[4:].split('\t')
            if not sep or len(cells) < 5 or index + 1 >= len(segments) or not segments[index + 1].startswith('AWE\n'):
                continue
            pane, sess, name, command, title = cells[:5]
            active = cells[5] if len(cells) >= 6 else '1'
            proc_agent = cells[6] if len(cells) >= 7 else ''
            remote_done = cells[7] if len(cells) >= 8 else ''
            remote_state = cells[8] if len(cells) >= 9 else ''
            remote_native = cells[9] if len(cells) >= 10 else ''
            screen = rest
            if pane.startswith('%') and (session_filter is None or sess == session_filter):
                rows.append((pane, sess, name, command, title, screen,
                             current_socket, active, proc_agent, remote_done,
                             remote_state, remote_native, socket_alive))
    return rows


def remote_probe(target):
    """Read-only SSH probe, returning (rows, error, socket_count)."""
    host = target['host']
    opts = target.get('opts', [])
    session = target.get('session')
    remote_shell = 'sh -s'
    if target.get('socket'):
        remote_shell += ' -- ' + shlex.quote(target['socket'])
    # Offer the dedicated probe key IN ADDITION to the agent/default keys, so a
    # host that authorizes agentwatch uses the scoped key while a host reached
    # via your normal key keeps working (don't force IdentitiesOnly here — that
    # would break every host you haven't `taw push`ed). AddKeysToAgent=no stops
    # the probe from ever loading the key into your agent; combined with the key
    # living outside ~/.ssh (so keyrings don't auto-import it), the restricted
    # key can't leak into — and hijack — your interactive logins.
    key_opts = (['-o', 'AddKeysToAgent=no', '-i', str(AGENTWATCH_KEY)]
                if AGENTWATCH_KEY.is_file() else [])
    cmd = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectionAttempts=1',
           '-o', 'ConnectTimeout=4', '-o', 'NumberOfPasswordPrompts=0',
           '-o', 'RequestTTY=no'] + key_opts + opts + [host, remote_shell]
    ssh_env = os.environ.copy()
    # Use the interactive pane's agent socket when it is still live; otherwise
    # find any usable agent rather than handing ssh a stale socket (which makes
    # BatchMode auth flap and the emoji flicker). If none is live, drop the var
    # so ssh can fall back to on-disk IdentityFiles.
    agent = target.get('ssh_auth_sock')
    if not _is_live_socket(agent):
        agent = discover_live_agent_socket(ssh_env.get('SSH_AUTH_SOCK'))
    if agent:
        ssh_env['SSH_AUTH_SOCK'] = agent
    else:
        ssh_env.pop('SSH_AUTH_SOCK', None)
    try:
        proc = subprocess.run(cmd, input=REMOTE_COLLECT, capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=REMOTE_TIMEOUT, env=ssh_env)
    except FileNotFoundError:
        return [], 'ssh executable not found on base machine', 0
    except subprocess.TimeoutExpired:
        return [], f'SSH timed out after {REMOTE_TIMEOUT:g}s', 0
    except OSError as exc:
        return [], f'SSH launch error: {exc}', 0
    sockets = proc.stdout.count('\x1eAWSOCK\t')
    records = parse_remote_records(proc.stdout, session)
    if proc.returncode != 0:
        err = proc.stderr.strip().splitlines()
        # Do not log remote terminal screen contents or credentials.
        reason = err[-1][:300] if err else f'SSH/remote command exit {proc.returncode}'
        return [], reason, sockets
    if '\x1eAWEND\n' not in proc.stdout:
        return [], 'incomplete tmux inventory returned by SSH', sockets
    if session and not records:
        return [], f'no panes in remote session {session!r}', sockets
    return records, '', sockets


def _own_tmux_socket(path):
    """True only for an existing tmux socket owned by this uid (defense in
    depth before handing a client-supplied path to the inventory script)."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    import stat as _stat
    return _stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid()


def collect_inventory(socket_arg=None):
    """Emit the read-only pane inventory, then exit by exec'ing the POSIX
    collector. This is the forced-command target for the restricted agentwatch
    key: a key pinned to `tmux-agent-watch _collect` can run ONLY this and
    nothing else on the host. It is the same protocol the probe streams over
    stdin, so restricted and unrestricted hosts behave identically to the base.

    A forced command drops the client's arguments, so recover an optional tmux
    socket from $SSH_ORIGINAL_COMMAND (the probe sends `sh -s -- <socket>`); if
    it is not a real socket of ours, fall back to enumerating all our sockets.
    """
    socket = socket_arg or ''
    if not socket:
        orig = os.environ.get('SSH_ORIGINAL_COMMAND', '')
        try:
            toks = shlex.split(orig)
        except ValueError:
            toks = orig.split()
        if '--' in toks:
            after = toks[toks.index('--') + 1:]
            if after:
                socket = after[0]
    # `sh -c SCRIPT name [socket]` => $0=name, $1=socket (what REMOTE_COLLECT
    # expects). Exec so stdout streams straight back with no Python framing.
    args = ['sh', '-c', REMOTE_COLLECT, 'agentwatch-collect']
    if socket and _own_tmux_socket(socket):
        args.append(socket)
    try:
        os.execvp('sh', args)
    except OSError as exc:
        print(f'AWERROR cannot exec collector: {exc}', file=sys.stderr)
        return 3


def remote_target(pane, pid, links):
    """Explicit pane links override best-effort automatic SSH discovery."""
    pinned = links.get(pane)
    if pinned:
        return pinned
    if not pid:
        return None
    return discovered_ssh(pid)


def remote_states(records, memory=None, target_key=None):
    """Recognize every remote pane; retain *unchanged* hidden pane state.

    A hidden TUI may stop rendering its footer. Keeping a previously observed
    state is reasonable only while its captured screen has not changed.
    Whenever fresh UI cues appear, they override the remembered state.
    """
    best = ('', 'no recognizable agent state in remote windows')
    counts = {}
    details = []
    seen = set()
    target_done = False  # any upper-tier window still carrying an unseen ✅ done
    for rec in records:
        (pane, sess, name, command, title, screen, socket_id, active,
         proc_agent, remote_done) = rec[:10]
        remote_state = rec[10] if len(rec) >= 11 else ''
        watcher_alive = rec[12] if len(rec) >= 13 else False
        if remote_done == 'on':
            target_done = True
        key = (target_key, socket_id, pane)
        seen.add(key)
        hint_command = command + ((' agentproc:' + proc_agent) if proc_agent else '')
        # Trust the state a live, compatible remote watcher already published over
        # re-scraping its screen; fall back to classification for watcher-less or
        # older tiers. (Empty '' means the remote has no agent there.)
        if watcher_alive and remote_state in PRIORITY:
            state, reason = remote_state, 'remote watcher authoritative'
            fingerprint = hashlib.blake2s(screen.encode('utf-8', 'replace'), digest_size=12).digest()
        else:
            state, reason = classify(screen, name + ' ' + title, hint_command)
            fingerprint = hashlib.blake2s(screen.encode('utf-8', 'replace'), digest_size=12).digest()
            previous = memory.get(key) if memory is not None else None
            if not state and previous and active == '0' and previous[1] == fingerprint:
                state, reason = previous[0], 'unchanged hidden pane (last confirmed state)'
        if memory is not None:
            if state:
                memory[key] = (state, fingerprint)
            else:
                memory.pop(key, None)
        if state:
            counts[state] = counts.get(state, 0) + 1
        if PRIORITY[state] > PRIORITY[best[0]]:
            best = (state, f'remote {sess}:{name} {pane}: {reason}')
        details.append({'pane':pane, 'session':sess, 'name':name,
                        'active':active, 'agent':proc_agent or '-',
                        'state':state or 'unknown', 'reason':reason})
    if memory is not None:
        for key in list(memory):
            if key[0] == target_key and key not in seen:
                del memory[key]
    return best, counts, details, target_done


def _proc_start(pid):
    """Process start-time (field 22 of /proc/<pid>/stat), as agent-instance
    identity so pane reuse resets per-pane tracking. Empty when unavailable."""
    try:
        data = (Path('/proc') / str(pid) / 'stat').read_text()
        return data.rsplit(')', 1)[1].split()[19]  # starttime, after "(comm)"
    except (OSError, IndexError, ValueError):
        return ''


def _screen_stale(state, reason, key, screen, stale_memory, stale_after, now):
    """Escalate a SCREEN-derived active turn to ⚠️ stale when its own capture has
    been frozen for `stale_after`s. Per agent-instance (`key`), so one pane can't
    mask another and a quiet sibling can't poison it. A live turn's spinner/timer
    animates every scan, so a frozen screen means no real progress. Only applied
    to screen evidence — never to native-hook or live-remote-watcher state, which
    carry their own freshness. `key` is None (or stale disabled) → unchanged."""
    if key is None or stale_memory is None or not stale_after:
        return state, reason
    if state not in ('work', 'tool', 'subagents'):
        stale_memory.pop(key, None)
        return state, reason
    h = hashlib.blake2s(screen.encode('utf-8', 'replace'), digest_size=12).digest()
    prev = stale_memory.get(key)
    if prev and prev[0] == h:
        stale_memory[key] = (h, prev[1])
        if now - prev[1] >= stale_after:
            return 'stale', 'active but screen frozen ≥ %gs (possibly hung)' % stale_after
    else:
        stale_memory[key] = (h, now)
    return state, reason


def probe_due(targets, remote_cache, ri, force=False, lock=None):
    """Probe every *due* remote target in parallel and fold results into
    remote_cache (keyed by target). Safe to run on a background thread: a slow or
    hung host only delays THIS call, never the render loop that reads the cache.
    `lock` guards the shared cache across threads (None => single-threaded)."""
    ctx = lock if lock is not None else contextlib.nullcontext()
    now = time.monotonic()
    with ctx:
        due = {k: targets[k] for k in targets
               if force or k not in remote_cache or now - remote_cache[k][0] >= ri}
    if due:
        with ThreadPoolExecutor(max_workers=min(8, len(due))) as pool:
            futures = {pool.submit(remote_probe, t): k for k, t in due.items()}
            for future in as_completed(futures):
                k = futures[future]
                try:
                    data, error, sockets = future.result()
                except Exception as exc:
                    data, error, sockets = [], f'remote probe error: {exc}', 0
                t2 = time.monotonic()
                with ctx:
                    prev = remote_cache.get(k)
                    if not error and data is not None:
                        remote_cache[k] = (t2, data, '', sockets, t2)
                    elif prev and prev[4] is not None and prev[1] and t2 - prev[4] <= REMOTE_GRACE:
                        # Transient failure within grace: reuse the last good data.
                        remote_cache[k] = (t2, prev[1], error, prev[3], prev[4])
                    else:
                        remote_cache[k] = (t2, [], error, sockets, prev[4] if prev else None)
    with ctx:
        for k in list(remote_cache):
            if k not in targets:
                remote_cache.pop(k, None)


def scan(socket, show=False, remote_cache=None, force_remote=False, remote_memory=None,
         remote_interval=None, stale_memory=None, stale_after=None,
         probe=True, targets_out=None):
    panes = list_panes(socket)
    if panes is None:
        return None
    ri = remote_interval if (remote_interval and remote_interval >= 1.0) else REMOTE_INTERVAL
    if remote_cache is None:
        remote_cache = {}
    if remote_memory is None:
        remote_memory = {}
    stale_after = STALE_AFTER if stale_after is None else stale_after
    now = time.monotonic()
    links = saved_remote_links()
    pids = pane_process_ids(socket)
    windows = {}
    window_rdone = {}
    window_goal = {}  # a pane in this window shows "◎ /goal active" → suppress ✅
    seen_panes = set()  # pane ids observed this scan, to prune stale_memory
    pane_info = []
    targets = {}

    # This index is local-only and read-only; it associates the tmux clients
    # launched inside outer panes with other local tmux servers. It also
    # uncovers hidden SSH panes in those local nested servers.
    nested_index = local_nested_index(socket)

    def add_target(target):
        # The agent socket is deliberately NOT part of the identity: it can flap
        # (a path one tick, None the next) as /proc readability changes, and
        # including it would churn the remote_cache key and lose the grace window
        # that holds a hidden-window emoji steady across a dropped poll.
        key = (target['host'], tuple(target.get('opts', [])),
               target.get('session'), target.get('socket'))
        existing = targets.get(key)
        if existing is None:
            targets[key] = target
        elif target.get('ssh_auth_sock') and not existing.get('ssh_auth_sock'):
            existing['ssh_auth_sock'] = target['ssh_auth_sock']
        return key

    for pane, window, name, command in panes:
        found = []
        seen_panes.add(pane)
        pid = pids.get(pane)
        native = native_state(socket, pane)
        cap = tmux_call(socket, 'capture-pane', '-p', '-t', pane)
        if cap.returncode != 0:
            cap = tmux_call(socket, 'capture-pane', '-a', '-p', '-t', pane)
        screen = cap.stdout if cap.returncode == 0 else ''
        if screen and GOAL_ACTIVE.search(screen):
            window_goal[window] = True
        agent_cmd = local_agent_descendant(pid)
        if native and not agent_cmd:
            # Lifecycle guard: the agent that set this native state has exited,
            # crashed, or the pane was reused for another program. Clear the stale
            # option so it can't linger, and fall through to screen evidence.
            clear_native(socket, pane)
            native = ''
        if native:
            # The native hook is authoritative for lifecycle (and its own
            # freshness), so it is exempt from the frozen-screen stale check. The
            # screen may still REFINE an active turn into a finer flavour.
            refined, src = native, 'local native hook'
            if native == 'work' and screen:
                sub, _ = classify(screen, name + ' ' + agent_cmd, command)
                if sub in ('tool', 'subagents'):
                    refined, src = sub, 'local native hook + screen'
            found.append((refined, src))
        elif cap.returncode != 0:
            found.append(('', 'tmux capture-pane failed'))
        else:
            state, reason = classify(screen, name + ' ' + agent_cmd, command)
            skey = (socket, pane, pid, _proc_start(pid)) if state else None
            state, reason = _screen_stale(state, reason, skey, screen,
                                          stale_memory, stale_after, now)
            found.append((state, reason))

        keys = []
        direct = 0
        nested_count = 0
        # Preserve explicit pane->host links; add auto-discovered hosts too.
        pinned = links.get(pane)
        if pinned:
            keys.append(add_target(pinned))
        elif not native:
            direct_targets = discovered_ssh_targets(pids.get(pane))
            direct = len(direct_targets)
            keys.extend(add_target(t) for t in direct_targets)

        # Local nested clients can have SSH processes that are NOT children of
        # the outer pane's shell. Inspect attached local tmux servers directly.
        if not native:
            for nested_sock, nested_panes, nested_pids in linked_nested_servers(
                    pids.get(pane), nested_index):
                nested_count += 1
                for npane, nwindow, nname, ncmd in nested_panes:
                    seen_panes.add(npane)
                    # The native Claude state belongs to the actual inner
                    # pane, not the outer tmux pane displaying the client.
                    # It remains available even when the nested window isn't
                    # selected or its TUI is no longer repainting.
                    nested_native = native_state(nested_sock, npane)
                    if nested_native:
                        found.append((nested_native, 'nested local Claude Code native hook'))
                    else:
                        ncap = tmux_call(nested_sock, 'capture-pane', '-p', '-t', npane)
                        if ncap.returncode != 0:
                            ncap = tmux_call(nested_sock, 'capture-pane', '-a', '-p', '-t', npane)
                        if ncap.returncode == 0:
                            if GOAL_ACTIVE.search(ncap.stdout):
                                window_goal[window] = True
                            npid = nested_pids.get(npane)
                            agent_cmd = local_agent_descendant(npid)
                            nstate, nreason = classify(ncap.stdout, nname + ' ' + agent_cmd, ncmd)
                            nkey = (nested_sock, npane, npid, _proc_start(npid)) if nstate else None
                            nstate, nreason = _screen_stale(nstate, nreason, nkey, ncap.stdout,
                                                            stale_memory, stale_after, now)
                            found.append((nstate, nreason))
                    for t in discovered_ssh_targets(nested_pids.get(npane)):
                        keys.append(add_target(t))
        pane_info.append((pane, window, name, command, found,
                          list(dict.fromkeys(keys)), direct, nested_count))

    # Publish the discovered targets so a background prober can refresh them
    # off the render path; the daemon passes targets_out=(dict, lock).
    if targets_out is not None:
        out_dict, out_lock = targets_out
        with (out_lock if out_lock is not None else contextlib.nullcontext()):
            out_dict.clear()
            out_dict.update(targets)
    # When probing inline (e.g. `check`), refresh the cache now. The daemon runs
    # this on a background thread instead, so a broken host can't stall rendering.
    if probe:
        probe_due(targets, remote_cache, ri, force=force_remote)

    for pane, window, name, command, found, keys, direct, nested_count in pane_info:
        if show:
            print(f'{pane} {name} ({command}): ssh_targets={len(keys)} '
                  f'direct_ssh={direct} local_nested_tmux={nested_count}')
        pane_rdone = False  # an upper tier reachable here has an unseen ✅ done
        for key in keys:
            target = targets[key]
            _, data, error, sockets, _ = remote_cache.get(
                key, (0, [], 'not probed', 0, None))
            if error and not data:
                if show:
                    print(f'  remote={target["host"]} ERROR: {error}')
                    low = error.lower()
                    if 'permission denied' in low and 'password' in low:
                        print('    Needs non-interactive key auth: this pane\'s interactive '
                              'login used a password, but the watcher opens a SEPARATE SSH '
                              'connection (BatchMode) and cannot reuse it or type a password.')
                        print('    Fix: add a key the agent offers, e.g. '
                              f'`ssh-copy-id {target["host"]}`, then re-run check. '
                              '(Hidden remote windows stay unknown until key auth works; the '
                              'active window still shows via the local pane.)')
                    elif 'permission denied' in low:
                        print('    No key accepted for a non-interactive login. Add your public '
                              f'key to the remote ~/.ssh/authorized_keys (`ssh-copy-id {target["host"]}`).')
                    elif 'passphrase' in low:
                        print('    Key is passphrase-protected; load it into your agent first: `ssh-add`.')
                    elif 'no accessible tmux server sockets' in error:
                        print('    Check the remote tmux user, TMUX_TMPDIR or custom -S socket.')
                # Past the grace window with no data: the tier is unreachable.
                # Surface 🔴 disconnected (not blank, not a stale agent state) so an
                # unreachable host never misrepresents its agents. 'not probed' is
                # the pending sentinel (a freshly discovered target the prober
                # hasn't reached yet) — stay quiet, don't flash a transient 🔴.
                if error != 'not probed':
                    found.append(('disconnected', f'remote {target["host"]} unreachable: {error}'))
                continue
            (rstate, rreason), counts, details, rdone = remote_states(data, remote_memory, key)
            if rstate:
                found.append((rstate, rreason + (' [stale: last probe failed]' if error else '')))
            # Remote staleness is handled at the remote tier (by its own watcher,
            # propagated as authoritative state); the base does not re-apply a
            # frozen-screen check to a remote capture it only samples periodically.
            # Carry the upper tier's unseen ✅ up, but only while it's idle there
            # (an active turn outranks done); the local tab mirrors it.
            if rdone and rstate == 'ready':
                pane_rdone = True
            if show:
                stale = f' (STALE, serving last good; last probe failed: {error})' if error else ''
                print(f'  remote={target["host"]} sockets={sockets} panes={len(data)} '
                      f'states={counts}{stale}')
                for detail in details:
                    print(f'    {detail["session"]}:{detail["name"]} {detail["pane"]} '
                          f'active={detail["active"]} agent={detail["agent"]} '
                          f'state={detail["state"]} reason={detail["reason"]}')
                if data and not any(counts.values()):
                    print('    Connected to remote tmux, but agent UI was not recognized.')
                elif not data:
                    print('    SSH connected, but no remote tmux panes were returned.')
        if show and not keys:
            print('  remote=not discovered. If this pane contains SSH in an '
                  'unreachable nested tmux, use: tmux-agent-watch link '
                  f'{pane} HOST')
        state, reason = max(found, key=lambda p: PRIORITY.get(p[0], 0)) if found else ('', 'no state')
        if window not in windows or PRIORITY[state] > PRIORITY[windows[window][0]]:
            windows[window] = (state, reason)
        window_rdone[window] = window_rdone.get(window, False) or pane_rdone
        if show:
            print(f'  => {pane}: {state or "unknown"} [{reason}]'
                  + (' +remote-done' if pane_rdone else ''))
    # Staleness is now decided per agent-instance during classification (see
    # _screen_stale), so a window is already 'stale' when its own screen-derived
    # active pane froze — no window-wide re-hash that could mask or false-flag.
    if stale_memory is not None:
        for sk in list(stale_memory):
            if sk[1] not in seen_panes:  # pane closed/gone -> drop its freeze timer
                stale_memory.pop(sk, None)
    # Attach the mirrored-✅ flag (meaningful only when the tab's own state is idle)
    # and the goal-active flag (a /goal is looping this window → never latch ✅).
    return {w: (s, r, window_rdone.get(w, False) and s == 'ready',
                window_goal.get(w, False))
            for w, (s, r) in windows.items()}


def remote_interval_for(socket):
    """Per-tier override of the remote-probe cadence, live-tunable with:
        tmux set -g @agentwatch_remote_interval <seconds>
    Lower it on outer tiers (e.g. a jump box) so short-lived states propagate
    up faster, at the cost of more frequent SSH probes. Falls back to the
    REMOTE_INTERVAL default when unset or invalid."""
    out = tmux_call(socket, 'show-option', '-gv', '@agentwatch_remote_interval')
    try:
        val = float(out.stdout.strip())
        if val >= 1.0:
            return val
    except (ValueError, AttributeError):
        pass
    return REMOTE_INTERVAL


def stale_after_for(socket):
    """Per-tier override of the ⚠️ stale threshold (seconds), live-tunable with:
        tmux set -g @agentwatch_stale_after <seconds>   (0 disables staleness)
    Falls back to the STALE_AFTER default when unset or invalid."""
    out = tmux_call(socket, 'show-option', '-gv', '@agentwatch_stale_after')
    try:
        val = float(out.stdout.strip())
        if val >= 0:
            return val
    except (ValueError, AttributeError):
        pass
    return STALE_AFTER


def asleep_after_for(socket):
    """Per-tier override of the 😴 asleep threshold (seconds), live-tunable with:
        tmux set -g @agentwatch_asleep_after <seconds>   (0 disables 😴)
    Falls back to the ASLEEP_AFTER default when unset or invalid."""
    out = tmux_call(socket, 'show-option', '-gv', '@agentwatch_asleep_after')
    try:
        val = float(out.stdout.strip())
        if val >= 0:
            return val
    except (ValueError, AttributeError):
        pass
    return ASLEEP_AFTER


def run_watch(socket):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = state_file(socket)
    # flock prevents duplicate background observers on repeated tmux reloads.
    with path.open('a+') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        lock.seek(0)
        lock.truncate()
        lock.write(str(os.getpid()) + '\n')
        lock.flush()
        live = True
        def shutdown(signum, frame):
            nonlocal live
            live = False
        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        old = {}
        remote_cache = {}    # shared with the prober thread (per-key atomic R/W)
        rtargets = {}        # targets the main scan discovered, for the prober
        rlock = threading.Lock()
        remote_memory = {}   # main-thread only (hidden-pane fingerprint memory)
        stale_memory = {}    # per agent-instance freeze timers for ⚠️ stale
        demote_pending = {}
        done_seen = set()    # ✅ you've viewed (active); retired when you leave the tab
        done_fset = set()    # local ✅ that finished WHILE focused (linger; clear on leave)
        done_remote = set()  # ✅ mirrored from an upper tier; tracks that tier
        done_ack = set()     # mirrors you've acked here (viewed+left this lower tab);
                             # stay suppressed until the upper tier clears or new work
        ready_since = {}     # window -> monotonic time it most recently became ready
        asleep_on = set()    # windows currently flagged 😴 asleep
        hard_failures = 0
        blink_phase = False

        # Remote SSH probing runs OFF the render path: a slow or hung host only
        # delays this thread, never local detection, state writes, or flashing.
        def prober():
            while live:
                try:
                    with rlock:
                        tg = dict(rtargets)
                    if tg:
                        probe_due(tg, remote_cache, remote_interval_for(socket), lock=rlock)
                except Exception:
                    pass  # a probe error must never take down monitoring
                time.sleep(PROBER_TICK)
        prober_thread = threading.Thread(target=prober, name='aw-prober', daemon=True)
        prober_thread.start()

        try:
            while live:
                try:
                    windows = scan(socket, remote_cache=remote_cache,
                                   remote_memory=remote_memory, probe=False,
                                   targets_out=(rtargets, rlock),
                                   remote_interval=remote_interval_for(socket),
                                   stale_memory=stale_memory,
                                   stale_after=stale_after_for(socket))
                except Exception:
                    # A transient error (tmux hiccup, an SSH teardown mid-probe,
                    # a parse race) must NEVER kill the daemon: dying would run
                    # the cleanup below and blank the whole status bar until the
                    # next tmux reload. Keep the last states and retry next tick.
                    time.sleep(INTERVAL)
                    continue
                if windows is None:
                    # list-panes failed: the outer tmux server is likely gone.
                    hard_failures += 1
                    if hard_failures >= 5:
                        break
                    time.sleep(INTERVAL)
                    continue
                hard_failures = 0
                # Asymmetric hysteresis against emoji flicker. Calmness level:
                # any attention/active state > idle (ready) > nothing. Any step UP
                # applies at once for responsiveness; any step DOWN must be
                # confirmed across DEMOTE_CONFIRM scans, so a single transient read
                # can't bounce the emoji (e.g. a brief spinner-less gap mid-turn,
                # or ready→blank on a momentary empty capture). All active/alert
                # states share one level, so switching among them (generating ↔
                # tool ↔ subagents ↔ stale ↔ error ↔ wait) is immediate.
                level = {'': 0, 'ready': 1, 'disconnected': 2, 'subagents': 2,
                         'work': 2, 'tool': 2, 'stale': 2, 'error': 2, 'wait': 2}
                # Who you're looking at, and which tabs still carry an unseen
                # finish, read authoritatively so an external clear (or a stale
                # flag from a previous daemon) is reconciled each scan.
                active_now, done_on = window_flags(socket)
                # Per window: is this tab's ✅ mirrored from an upper tier (a
                # remote agent that finished), rather than a turn that ran here?
                remote_done_map = {w: (v[2] if len(v) >= 3 else False)
                                   for w, v in windows.items()}
                # A window whose agent is running a Claude /goal: the turn-end
                # work→ready blip is a loop iteration, not a finished task, so
                # don't latch ✅ for it. ✅ returns once the goal clears/completes
                # (the "◎ /goal active" marker disappears, so this goes False).
                goal_map = {w: (v[3] if len(v) >= 4 else False)
                            for w, v in windows.items()}
                for window in set(old) | set(windows):
                    desired = windows.get(window, ('',))[0]
                    current = old.get(window, '')
                    if desired == current:
                        demote_pending.pop(window, None)
                        continue
                    if level.get(desired, 0) < level.get(current, 0):
                        cand, cnt = demote_pending.get(window, ('', 0))
                        cnt = cnt + 1 if cand == desired else 1
                        if cnt >= DEMOTE_CONFIRM:
                            set_state(socket, window, desired)
                            # ✅ done only on a genuine finish: a WORK turn
                            # (work/tool/subagents) settling to ready. NOT wait→ready
                            # (a denied or answered prompt), error/stale→ready, nor a
                            # ready screen tagged interrupted (a cancelled turn).
                            desired_reason = windows.get(window, ('', ''))[1]
                            if (desired == 'ready'
                                    and current in ('work', 'tool', 'subagents')
                                    and '[interrupted]' not in desired_reason
                                    and not goal_map.get(window, False)):
                                set_done(socket, window, True)
                                done_on.add(window)
                                # Remember if it finished while you were focused on
                                # it: then ✅ lingers while you look and clears on
                                # leave. If it finished unseen, viewing it once
                                # clears it (no leave needed).
                                (done_fset.add if window in active_now
                                 else done_fset.discard)(window)
                            old[window] = desired
                            demote_pending.pop(window, None)
                        else:
                            demote_pending[window] = (desired, cnt)
                    else:
                        set_state(socket, window, desired)
                        old[window] = desired
                        demote_pending.pop(window, None)
                # ✅ done lifecycle. Off ready (new work/wait) → clear. A ✅ that
                # mirrors an UPPER tier (a remote agent) tracks that tier, but you
                # acknowledge it from HERE: viewing this lower tab (which shows the
                # nested agent) and then leaving it clears the ✅ — no need to switch
                # windows inside the nested tmux. It then stays cleared until the
                # upper tier clears its own ✅ or the agent takes new work.
                present = set(old) | set(windows)
                for window in present | done_on:
                    state = old.get(window, '')
                    if goal_map.get(window, False):
                        # A /goal is looping here: never show ✅, and drop any that
                        # slipped through before the marker was seen. It can latch
                        # again normally once the goal clears (marker gone).
                        if window in done_on:
                            set_done(socket, window, False)
                            done_on.discard(window)
                        done_seen.discard(window)
                        done_fset.discard(window)
                        done_remote.discard(window)
                        done_ack.discard(window)
                    elif state != 'ready':
                        if window in done_on:
                            set_done(socket, window, False)
                            done_on.discard(window)
                        done_seen.discard(window)
                        done_fset.discard(window)
                        done_remote.discard(window)
                        done_ack.discard(window)
                    elif remote_done_map.get(window, False):
                        done_remote.add(window)
                        done_fset.discard(window)
                        if window in done_ack:
                            # already acked at this lower tier → keep suppressed
                            if window in done_on:
                                set_done(socket, window, False)
                                done_on.discard(window)
                        elif window not in done_on:
                            set_done(socket, window, True)
                            done_on.add(window)
                    elif window in done_remote:
                        # The upper tier cleared its ✅ → clear the mirror, reset ack.
                        if window in done_on:
                            set_done(socket, window, False)
                            done_on.discard(window)
                        done_remote.discard(window)
                        done_ack.discard(window)
                for window in list(done_on):
                    if window in done_remote:
                        # MIRROR: lower-tier view-then-leave acknowledges it.
                        if window in active_now:
                            done_seen.add(window)
                        elif window in done_seen:
                            set_done(socket, window, False)
                            done_on.discard(window)
                            done_seen.discard(window)
                            done_ack.add(window)
                        continue
                    # LOCAL (same tier): finished unseen → clear the moment you view
                    # it; finished while focused → linger, clear when you leave.
                    if old.get(window, '') != 'ready':
                        set_done(socket, window, False)
                        done_on.discard(window)
                    elif window in active_now:
                        if window in done_fset:
                            done_seen.add(window)
                        else:
                            set_done(socket, window, False)
                            done_on.discard(window)
                    elif window in done_seen:
                        set_done(socket, window, False)
                        done_on.discard(window)
                done_seen &= done_on
                done_fset &= done_on
                done_remote &= present
                done_ack &= present
                # 😴 asleep overlay: a window that has stayed 🧑‍🔧 ready, with
                # nothing else happening, for ASLEEP_AFTER seconds is dormant.
                # Purely a display overlay on ready (the base state is untouched),
                # keyed off how long the rolled-up window has been ready here, so
                # it covers remote agents too (a long-idle tier rolls up as a
                # steadily-ready window). ✅ done still wins in WINDOW_FLAG.
                asleep_after = asleep_after_for(socket)
                now_loop = time.monotonic()
                for window in present:
                    if old.get(window, '') == 'ready':
                        since = ready_since.setdefault(window, now_loop)
                        asleep = bool(asleep_after) and (now_loop - since) >= asleep_after
                    else:
                        ready_since.pop(window, None)
                        asleep = False
                    if asleep and window not in asleep_on:
                        set_asleep(socket, window, True)
                        asleep_on.add(window)
                    elif not asleep and window in asleep_on:
                        set_asleep(socket, window, False)
                        asleep_on.discard(window)
                for window in list(asleep_on):  # prune closed windows
                    if window not in present:
                        set_asleep(socket, window, False)
                        asleep_on.discard(window)
                        ready_since.pop(window, None)
                # Flash only what you must act on NOW: an agent waiting on you
                # (✋ wait) or one that errored (💥). Toggle the reverse-video phase
                # every BLINK_PERIOD across the inter-scan gap. The busy states and
                # ✅ done are steady and never flash.
                if any(s in ('wait', 'error') for s in old.values()):
                    deadline = time.monotonic() + INTERVAL
                    while live:
                        blink_phase = not blink_phase
                        set_blink(socket, blink_phase)
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(BLINK_PERIOD)
                else:
                    if blink_phase:
                        blink_phase = False
                        set_blink(socket, False)
                    time.sleep(INTERVAL)
        finally:
            # Clear the indicators only on a clean, intentional stop (SIGTERM/
            # SIGINT from `stop`/uninstall set live=False). On a crash or a lost
            # tmux server, leave the last states in place so the bar does not
            # silently blank; a relaunched daemon re-sets them from fresh scans.
            if not live:
                for window in old:
                    set_state(socket, window, '')
                    set_done(socket, window, False)
                    set_asleep(socket, window, False)
                tmux_call(socket, 'set-option', '-gu', '@agentwatch_blink')
            try:
                if path.read_text().strip() == str(os.getpid()):
                    path.unlink()
            except OSError:
                pass
    return 0


def start_watch(socket):
    if not socket:
        print('No running tmux server found. Watcher will start with tmux.', file=sys.stderr)
        return 0
    if running_pid(socket):
        return 0
    # Detached process: one lightweight Python watcher per outer tmux socket.
    subprocess.Popen([sys.executable, str(BIN), '_watch', socket],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True,
                     close_fds=True)
    return 0


def restart_watch(socket):
    # Reinstalling must replace an existing observer (code is in memory).
    if running_pid(socket):
        stop_watch(socket)
        # Wait for the old observer to release its exclusive lock before
        # launching the new observer, rather than racing and losing it.
        deadline = time.monotonic() + 5.0
        lock_path = state_file(socket)
        while time.monotonic() < deadline:
            try:
                with lock_path.open('a+') as lock:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                    break
            except (OSError, BlockingIOError):
                pass
            time.sleep(0.1)
    return start_watch(socket)


def stop_watch(socket):
    if not socket:
        return
    pid = running_pid(socket)
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    # Also clear the badges immediately, even if the watcher is still exiting.
    for window in set((p[1] for p in (list_panes(socket) or []))):
        set_state(socket, window, '')


def emit_event(state):
    """Called by locally-running Claude hooks, even with sanitized TMUX env."""
    if state not in ('ready', 'work', 'wait', 'clear'):
        return 0
    sock, pane = find_hook_pane()
    if not pane:
        return 0
    if state == 'clear':
        tmux_call(sock, 'set-option', '-p', '-u', '-t', pane,
                  '@agentwatch_native_state')
    else:
        tmux_call(sock, 'set-option', '-p', '-t', pane,
                  '@agentwatch_native_state', state)
    return 0


def claude_hook_specs():
    # Use native events only on the base host. Never SSH into remote hosts.
    # The shell expands $HOME, avoiding hard-coded paths in hooks.
    def hook(state):
        return {'hooks': [{'type': 'command',
                           'command': f'"${{HOME}}/.local/bin/tmux-agent-watch" event {state}',
                           'timeout': 5}]}
    return {
        'SessionStart': [hook('ready')],
        'UserPromptSubmit': [hook('work')],
        'PreToolUse': [{**hook('wait'), 'matcher': 'AskUserQuestion|ExitPlanMode'}],
        'PermissionRequest': [hook('wait')],
        'Notification': [{**hook('wait'), 'matcher': 'permission_prompt|elicitation_dialog'}],
        'Elicitation': [hook('wait')],
        'ElicitationResult': [hook('work')],
        'PostToolUse': [hook('work')],
        'PostToolUseFailure': [hook('work')],
        'Stop': [hook('ready')],
        'StopFailure': [hook('ready')],
        'SessionEnd': [hook('clear')],
    }


def is_our_hook_group(entry):
    if not isinstance(entry, dict):
        return False
    entries = entry.get('hooks', [])
    return (isinstance(entries, list)
            and any(isinstance(x, dict)
                    and CLAUDE_HOOK_MARKER in x.get('command', '')
                    for x in entries))


def update_claude_hooks(uninstall=False):
    path = CLAUDE_SETTINGS
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            print(f'WARNING: Claude hook installation skipped: invalid {path}: {exc}', file=sys.stderr)
            return False
        if not isinstance(data, dict):
            print(f'WARNING: Claude hook installation skipped: {path} must contain an object.', file=sys.stderr)
            return False
    else:
        if uninstall:
            return False
        data = {}
    hooks = data.get('hooks', {})
    if not isinstance(hooks, dict):
        print(f'WARNING: Claude hook installation skipped: hooks in {path} is not an object.', file=sys.stderr)
        return False
    original = path.read_text(encoding='utf-8') if path.exists() else ''
    # Remove only our command entries; preserve other hooks in shared groups.
    for name, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        retained = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get('hooks'), list):
                retained.append(group)
                continue
            commands = [h for h in group['hooks'] if not (isinstance(h, dict)
                         and CLAUDE_HOOK_MARKER in h.get('command', ''))]
            if commands:
                retained.append({**group, 'hooks': commands})
        if retained:
            hooks[name] = retained
        else:
            hooks.pop(name, None)
    if not uninstall:
        for event, groups in claude_hook_specs().items():
            hooks.setdefault(event, []).extend(groups)
    if hooks:
        data['hooks'] = hooks
    else:
        data.pop('hooks', None)
    updated = json.dumps(data, indent=2, ensure_ascii=False) + '\n'
    if uninstall and not path.exists():
        return False
    if updated == original:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(path.name + '.agentwatch.' + datetime.now().strftime('%Y%m%d-%H%M%S') + '.bak')
        shutil.copy2(path, backup)
        print(f'Backup: {backup}')
    tmp = path.with_name(path.name + '.agentwatch.tmp')
    tmp.write_text(updated, encoding='utf-8')
    os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o600)
    tmp.replace(path)
    return True


def reset_native(socket):
    for pane, _window, _name, _command in (list_panes(socket) or []):
        tmux_call(socket, 'set-option', '-p', '-u', '-t', pane,
                  '@agentwatch_native_state')


def config_paths():
    xdg = Path(os.environ.get('XDG_CONFIG_HOME', str(HOME / '.config'))) / 'tmux' / 'tmux.conf'
    choices = [HOME / '.tmux.conf', xdg]
    main = next((p for p in choices if p.exists()), choices[0])
    try:
        text = main.read_text(encoding='utf-8')
    except OSError:
        text = ''
    ohmy = 'gpakosz' in str(main.resolve()).lower() or 'oh my tmux' in text.lower()
    return main, (Path(str(main) + '.local') if ohmy else main), ohmy


def new_config_block(ohmy):
    # In oh-my-tmux .conf.local these are interpreted as shell assignments.
    if ohmy:
        base = (
            'tmux_conf_theme_window_status_format="' + FLASH_ON + '${tmux_conf_theme_window_status_format}' + WINDOW_FLAG + FLASH_OFF + '"\n'
            'tmux_conf_theme_window_status_current_format="${tmux_conf_theme_window_status_current_format}' + WINDOW_FLAG + '"\n'
        )
    else:
        base = (
            "set -g window-status-format '" + FLASH_ON + "#I:#W" + WINDOW_FLAG + FLASH_OFF + "'\n"
            "set -g window-status-current-format '#I:#W" + WINDOW_FLAG + "'\n"
        )
    return (MARK_START + '\n' + base +
            'run-shell -b \'exec "$HOME/.local/bin/tmux-agent-watch" start "#{socket_path}"\'\n' +
            MARK_END + '\n')


def update_config(path, ohmy, uninstall=False):
    try:
        original = path.read_text(encoding='utf-8') if path.exists() else ''
    except OSError as exc:
        raise RuntimeError(f'Cannot read {path}: {exc}') from exc
    cleaned = re.sub(r'(?m)^' + re.escape(MARK_START) + r'\n.*?^' + re.escape(MARK_END) + r'\n?',
                     '', original, flags=re.S | re.M)
    if uninstall:
        updated = cleaned
    else:
        block = new_config_block(ohmy)
        # Oh-my-tmux's config reserves the text after # EOF for shell functions.
        match = re.search(r'(?m)^# EOF\s*$', cleaned) if ohmy else None
        if match:
            updated = cleaned[:match.start()].rstrip('\n') + '\n\n' + block + '\n' + cleaned[match.start():]
        else:
            updated = cleaned.rstrip('\n') + '\n\n' + block
    if updated == original:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        backup = path.with_name(path.name + '.agentwatch.' + stamp + '.bak')
        shutil.copy2(path, backup)
        print(f'Backup: {backup}')
    tmp = path.with_name(path.name + '.agentwatch.tmp')
    tmp.write_text(updated, encoding='utf-8')
    os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o600)
    tmp.replace(path)
    return True


# Remote bootstrap run by `taw push` over a SINGLE ssh session (one password
# prompt, if any). It carries the watcher source inline as base64 so the remote
# needs nothing but python3, tmux and base64 — no GitHub, no scp round-trip. It
# installs the watcher, then authorizes the probe key as a RESTRICTED, read-only
# forced command: the key can run only `tmux-agent-watch _collect` and nothing
# else (no shell, no PTY, no forwarding). Any prior line for this key is removed
# first, so re-pushing upgrades a full-shell grant in place.
PUSH_BOOTSTRAP = r'''set -eu
umask 077
mkdir -p "$HOME/.local/bin" "$HOME/.ssh"
chmod 700 "$HOME/.ssh" 2>/dev/null || true
command -v python3 >/dev/null 2>&1 || { echo 'AWPUSH python3 not found on remote PATH' >&2; exit 1; }
command -v base64  >/dev/null 2>&1 || { echo 'AWPUSH base64 not found on remote PATH' >&2; exit 1; }
TAW="$HOME/.local/bin/tmux-agent-watch"
tmp="$(mktemp "${TMPDIR:-/tmp}/taw.XXXXXX")" || { echo 'AWPUSH mktemp failed' >&2; exit 1; }
base64 -d > "$tmp" <<'AWB64'
__B64__
AWB64
python3 "$tmp"; rc=$?
rm -f "$tmp"
[ "$rc" -eq 0 ] || { echo 'AWPUSH remote install failed' >&2; exit "$rc"; }
AK="$HOME/.ssh/authorized_keys"
[ -f "$AK" ] || : > "$AK"
ENTRY="restrict,command=\"exec $TAW _collect\" __PUBLINE__"
new="$(mktemp "${TMPDIR:-/tmp}/ak.XXXXXX")" || { echo 'AWPUSH mktemp failed' >&2; exit 1; }
grep -F -v '__KEYBODY__' "$AK" > "$new" 2>/dev/null || true
printf '%s\n' "$ENTRY" >> "$new"
cat "$new" > "$AK"
rm -f "$new"
chmod 600 "$AK"
echo 'AWPUSH ok'
'''


def local_hostname():
    try:
        return os.uname().nodename or 'host'
    except (OSError, AttributeError):
        return 'host'


def _key_in_agent(key_path):
    """True if the public key at key_path is currently loaded in the ssh-agent."""
    pub = Path(str(key_path) + '.pub')
    if not pub.is_file() or shutil.which('ssh-add') is None:
        return False
    try:
        body = pub.read_text(encoding='utf-8').split()[1]
    except (OSError, IndexError):
        return False
    listing = subprocess.run(['ssh-add', '-L'], capture_output=True, text=True)
    return listing.returncode == 0 and body in listing.stdout


def _deagent_key(key_path):
    """Drop a key from the ssh-agent (best effort). Only sticks if the key file
    is no longer in an auto-import path like ~/.ssh."""
    if shutil.which('ssh-add') is None:
        return
    for target in (str(key_path), str(key_path) + '.pub'):
        if Path(target).exists():
            subprocess.run(['ssh-add', '-d', target], capture_output=True, text=True)


def migrate_legacy_key():
    """Move a legacy ~/.ssh/agentwatch probe key out of ~/.ssh so a keyring agent
    (gcr/gnome-keyring) stops auto-importing it and hijacking interactive SSH.
    The public key is unchanged, so remote authorized_keys entries keep working.
    Returns True if anything was migrated."""
    if AGENTWATCH_KEY.parent == LEGACY_AGENTWATCH_KEY.parent:
        return False
    moved = False
    AGENTWATCH_KEY.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(AGENTWATCH_KEY.parent, 0o700)
    except OSError:
        pass
    for suffix in ('', '.pub'):
        src = Path(str(LEGACY_AGENTWATCH_KEY) + suffix)
        dst = Path(str(AGENTWATCH_KEY) + suffix)
        if not src.is_file():
            continue
        try:
            if dst.exists():
                src.unlink()  # new location already set up; drop the stray copy
            else:
                shutil.move(str(src), str(dst))
                os.chmod(dst, 0o600 if suffix == '' else 0o644)
            moved = True
        except OSError:
            pass
    if moved:
        # The ~/.ssh copy is gone now, so this removal finally sticks.
        _deagent_key(AGENTWATCH_KEY)
        _deagent_key(LEGACY_AGENTWATCH_KEY)
    return moved


def ensure_agentwatch_key():
    """Make sure the dedicated probe key exists, creating it on an explicit yes.
    Returns True if a usable key (private + public) is present afterwards."""
    migrate_legacy_key()
    pub = AGENTWATCH_KEY.with_suffix('.pub')
    if AGENTWATCH_KEY.is_file() and pub.is_file():
        return True
    if shutil.which('ssh-keygen') is None:
        print('ssh-keygen not found; cannot create a probe key.', file=sys.stderr)
        return False
    print(f'No dedicated probe key at {AGENTWATCH_KEY}.')
    print('It is a passphrase-less ed25519 key used ONLY for read-only agent probes;')
    print('`taw push` authorizes it on each remote as a restricted, read-only command.')
    try:
        resp = input('Create it now? [Y/n] ').strip().lower()
    except EOFError:
        resp = 'n'
    if resp not in ('', 'y', 'yes'):
        print('A probe key is required to push a tier. Aborting.', file=sys.stderr)
        return False
    AGENTWATCH_KEY.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(AGENTWATCH_KEY.parent, 0o700)
    except OSError:
        pass
    r = subprocess.run(['ssh-keygen', '-t', 'ed25519', '-N', '', '-f', str(AGENTWATCH_KEY),
                        '-C', f'agentwatch@{local_hostname()}'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print('ssh-keygen failed: ' + (r.stderr.strip() or 'unknown error'), file=sys.stderr)
        return False
    print(f'Created {AGENTWATCH_KEY}.')
    return AGENTWATCH_KEY.is_file() and pub.is_file()


def ensure_alias():
    """Create/refresh the short `taw` alias as a symlink to the installed tool.
    Leaves a pre-existing real file (not our symlink) untouched."""
    try:
        if TAW_ALIAS.is_symlink():
            if os.readlink(TAW_ALIAS) == BIN.name:
                return True
            TAW_ALIAS.unlink()
        elif TAW_ALIAS.exists():
            return False  # a real file we didn't create; don't clobber it
        TAW_ALIAS.symlink_to(BIN.name)  # relative: resolves beside the tool
        return True
    except OSError:
        return False


def remove_alias():
    try:
        if TAW_ALIAS.is_symlink() and os.readlink(TAW_ALIAS) == BIN.name:
            TAW_ALIAS.unlink()
    except OSError:
        pass


def push_tier(host, ssh_opts):
    """Install the watcher on a remote and authorize this box's restricted probe
    key there, in one SSH session. Makes the remote a watched tier."""
    if not re.fullmatch(r'[\w.\-:@\[\]]+', host or ''):
        print('Usage: taw push [user@]host [-- ssh-options…]', file=sys.stderr)
        return 2
    if not ensure_agentwatch_key():
        return 1
    pub = AGENTWATCH_KEY.with_suffix('.pub')
    try:
        publine = pub.read_text(encoding='utf-8').strip().splitlines()[0].strip()
    except (OSError, IndexError):
        print(f'Cannot read public key {pub}.', file=sys.stderr)
        return 1
    parts = publine.split()
    if len(parts) < 2 or '"' in publine or '\n' in publine:
        print('Unexpected public key format; refusing to authorize.', file=sys.stderr)
        return 1
    keybody = parts[1]
    source = Path(__file__).resolve()
    try:
        import base64
        raw = base64.b64encode(source.read_bytes()).decode('ascii')
    except OSError as exc:
        print(f'Cannot read {source}: {exc}', file=sys.stderr)
        return 1
    b64 = '\n'.join(raw[i:i + 76] for i in range(0, len(raw), 76))
    bootstrap = (PUSH_BOOTSTRAP.replace('__B64__', b64)
                 .replace('__PUBLINE__', publine).replace('__KEYBODY__', keybody))
    ssh_opts = list(ssh_opts or [])
    print(f'Pushing tmux-agent-watch to {host} (a password prompt may follow)…')
    try:
        proc = subprocess.run(['ssh', '-T'] + ssh_opts + [host, 'sh'], input=bootstrap, text=True)
    except FileNotFoundError:
        print('ssh executable not found.', file=sys.stderr)
        return 1
    if proc.returncode != 0:
        print(f'Push failed (ssh exit {proc.returncode}).', file=sys.stderr)
        return 1
    print('Verifying the restricted probe key (non-interactive)…')
    rows, err, socks = remote_probe({'host': host, 'opts': ssh_opts})
    if err:
        print(f'  Probe did not return inventory yet: {err}')
        print('  If the remote has no tmux running yet, that is expected; re-check with `taw check`.')
        return 0
    print(f'  OK — scoped key returned {len(rows)} pane(s) across {socks} socket(s).')
    print(f'{host} is now a watched tier; its agent states will roll up here.')
    return 0


def doctor():
    """Diagnose and safely repair the SSH-identity collision where a keyring
    agent auto-imports the restricted probe key from ~/.ssh and hijacks
    interactive logins. Moves (never deletes) the key and clears the agent."""
    print('tmux-agent-watch doctor — SSH probe-key health')
    print(f'  probe key: {AGENTWATCH_KEY} ' + ('(present)' if AGENTWATCH_KEY.is_file() else '(none yet)'))
    issues = 0
    legacy_pub = Path(str(LEGACY_AGENTWATCH_KEY) + '.pub')
    if LEGACY_AGENTWATCH_KEY.is_file() or legacy_pub.is_file():
        issues += 1
        print(f'  ! legacy key present under {LEGACY_AGENTWATCH_KEY.parent}/')
        print('    Keyring SSH agents (gcr/gnome-keyring) auto-import keys kept in ~/.ssh. Because this')
        print('    key is restricted to the read-only collector, a bare `ssh host` can authenticate with')
        print('    it and run the collector INSTEAD of opening a shell.')
        if migrate_legacy_key():
            print(f'    FIXED: moved it to {AGENTWATCH_KEY} (same public key, remotes unaffected) and')
            print('           removed the auto-imported copy from the ssh-agent.')
    if _key_in_agent(AGENTWATCH_KEY):
        issues += 1
        print('  ! the probe key is loaded in your ssh-agent; interactive `ssh host` may offer it.')
        _deagent_key(AGENTWATCH_KEY)
        if _key_in_agent(AGENTWATCH_KEY):
            print('    Still present after removal — something is re-importing it. Ensure the key is NOT')
            print(f'    in ~/.ssh (it should be at {AGENTWATCH_KEY}).')
        else:
            print('    FIXED: removed it from the ssh-agent.')
    if issues == 0:
        print('  OK — probe key is outside ~/.ssh and not in the agent; interactive SSH is unaffected.')
    print('Probes authenticate with this key directly (IdentitiesOnly, no agent), so keeping it out')
    print('of the agent does not affect monitoring.')
    return 0


def install(uninstall=False):
    if os.geteuid() == 0 and HOME == Path('/root'):
        print('Run as your normal user, not root/sudo.', file=sys.stderr)
        return 2
    main, cfg, ohmy = config_paths()
    sock = socket_guess()
    if not uninstall:
        if shutil.which('tmux') is None:
            print('tmux is not installed or not on PATH.', file=sys.stderr)
            return 2
        BIN.parent.mkdir(parents=True, exist_ok=True)
        source = Path(__file__).resolve()
        if source != BIN:
            shutil.copy2(source, BIN)
        BIN.chmod(0o755)
        aliased = ensure_alias()
        if migrate_legacy_key():
            print(f'Moved probe key out of ~/.ssh to {AGENTWATCH_KEY} (avoids keyring auto-import that hijacks SSH).')
        update_config(cfg, ohmy, False)
        updated_hooks = update_claude_hooks(False)
        print(f'Installed on this machine only: {BIN}')
        print(f'Short command: {TAW_ALIAS} -> tmux-agent-watch' if aliased
              else f'Short command `taw` not linked ({TAW_ALIAS} already exists); use the full name.')
        print(f'tmux config: {cfg} ({"oh-my-tmux" if ohmy else "standard tmux"})')
        if sock:
            # Sourcing the main config applies the oh-my-tmux theme variables.
            r = tmux_call(sock, 'source-file', str(main), timeout=12)
            if r.returncode != 0:
                print('Could not reload tmux. Use your tmux reload shortcut. ' + r.stderr.strip()[:200])
            restart_watch(sock)
        else:
            print('Watcher will start automatically when you start tmux.')
        print('Indicators: ✋ input needed (flashes); 💥 errored (flashes); ⚠️ stale/hung; '
              '⚙️ running a tool; 👨‍💻 working; ⏳ waiting on sub-agents; ✅ just finished (until you look); 🧑‍🔧 ready/idle; 😴 idle a long while.')
        print('Local Claude Code: native hooks installed; restart Claude to load them.' if updated_hooks else 'Local Claude Code: native hook configuration unchanged or unavailable.')
        print('Remote nested tmux: inspects hidden windows, with per-pane agent process identification.')
        print(f'Diagnostics: taw check  ·  Push a remote tier: taw push user@host')
        print(f'Uninstall: python3 {source} --uninstall')
    else:
        remove_alias()
        stop_watch(sock)
        reset_native(sock)
        update_config(cfg, ohmy, True)
        update_claude_hooks(True)
        if REMOTE_LINKS.exists():
            REMOTE_LINKS.unlink()
        if sock:
            r = tmux_call(sock, 'source-file', str(main), timeout=12)
            if r.returncode != 0:
                print('Reload tmux config manually to restore original status format.')
        if BIN.exists():
            BIN.unlink()
        print('Removed watcher, tmux configuration, and local Claude hooks.')
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', nargs='?', default='install',
                    choices=['install', 'start', 'stop', 'check', 'event', 'reset', 'link', 'unlink', 'links', 'push', 'doctor', '_watch', '_collect'])
    ap.add_argument('socket', nargs='?')
    ap.add_argument('extra', nargs='*')
    ap.add_argument('--uninstall', action='store_true')
    args = ap.parse_args()
    if args.command == '_collect':
        return collect_inventory(args.socket)
    if args.command == 'doctor':
        return doctor()
    if args.command == 'push':
        if not args.socket:
            ap.error('usage: taw push [user@]host [-- ssh-options…]')
        return push_tier(args.socket, args.extra)
    if args.command == 'link':
        # Usage: tmux-agent-watch link %5 gpu-server [tmux-session] [socket-path]
        if not args.socket or not args.extra:
            ap.error('usage: tmux-agent-watch link %PANE SSH_ALIAS [TMUX_SESSION] [REMOTE_SOCKET]')
        pane, host = args.socket, args.extra[0]
        if not re.fullmatch(r'%[0-9]+', pane) or not re.fullmatch(r'[\w.\-:@\[\]%]+', host):
            ap.error('expected a tmux pane ID and a valid SSH host/alias')
        link = {'host': host, 'opts': []}
        if len(args.extra) >= 2 and args.extra[1] != '-':
            link['session'] = args.extra[1]
        if len(args.extra) >= 3:
            link['socket'] = args.extra[2]
        links = saved_remote_links()
        links[pane] = link
        save_remote_links(links)
        print(f'Linked outer pane {pane} to {host}' +
              (f' (session {link["session"]})' if link.get('session') else ' (all sessions)') +
              (f' (socket {link["socket"]})' if link.get('socket') else ''))
        return 0
    if args.command == 'unlink':
        if not args.socket:
            ap.error('usage: tmux-agent-watch unlink %PANE')
        links = saved_remote_links()
        links.pop(args.socket, None)
        save_remote_links(links)
        print(f'Unlinked pane {args.socket}')
        return 0
    if args.command == 'links':
        print(json.dumps(saved_remote_links(), indent=2))
        return 0
    if args.command == 'event':
        return emit_event(args.socket or '')
    if args.command == 'reset':
        socket = args.socket or socket_guess()
        if socket:
            reset_native(socket)
        print('Cleared local native agent states.')
        return 0
    if args.command == '_watch':
        return run_watch(args.socket) if args.socket else 2
    if args.command == 'start':
        return start_watch(args.socket or socket_guess())
    if args.command == 'stop':
        return stop_watch(args.socket or socket_guess()) or 0
    if args.command == 'check':
        socket = args.socket or socket_guess()
        if not socket:
            print('No reachable tmux server.')
            return 1
        print(f'Watcher PID: {running_pid(socket) or "not running"}')
        scan(socket, show=True, force_remote=True)
        return 0
    return install(args.uninstall)


if __name__ == '__main__':
    sys.exit(main())
