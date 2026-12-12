#!/usr/bin/env python3
# b17: GRVHK  ΔΣ=42
"""grove_hook.py — body for hooks/grove-hook <client> <action>.

Invoked only via the bash launcher (hooks/grove-hook), which resolves a
willow-capable interpreter first. See module docstring on the launcher.

Known limit of the Stop gate (`gate`): it is a word-matching tripwire. It
catches a closing turn that carries no tool call and states a success in one of
the listed shapes, plus the cheap structural forms of such a claim (a subject
with a colon or dash, a finished-verb used as a statement, "done with X",
"verified by X", a pronoun in a split sentence). It does not chase paraphrase:
"looks green to me" and "you'll be glad to hear tests pass" get through, and
they are recorded as xfail tests so the leak is visible, not silent. A cited
receipt (Kart task id, dispatch id, commit SHA, PR #N or pull/N) backs a claim
only when that exact id is already in a tool_result of the transcript, which is
a presence check, not a proof that the receipt shows what the sentence says.
The real check, claims against the record, belongs to next-pile layer 5, at
Rat's OUT door; this gate is not that check.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any

SEAT_FILE = os.environ.get("GROVE_SEAT_FILE", "")
APP_ID = os.environ.get("WILLOW_APP_ID", "")
SESSION_ID = os.environ.get("CLAUDE_SESSION_ID", "")

#: The Nestor UI + keep store + keyring per PR 69's sealed port row 2. The
#: reachability probe uses this port as its truth source; if that seal moves
#: in a future bundle, this constant moves with it.
_NESTOR_PORT = 8765
_NESTOR_PROBE_TIMEOUT = 0.25  # seconds; must not delay a Claude Code turn
_NESTOR_ASK_TIMEOUT = 1.5  # seconds

#: grove_serve.py's loopback host:port for the per-seat event stream
#: (sealed 13330d1c). GROVE_SERVE_PORT overrides, matching grove_serve's
#: own env var, so a boot line still points at a non-default port.
_EVENTS_HOST = "127.0.0.1"
_EVENTS_PORT = os.environ.get("GROVE_SERVE_PORT", "8766").strip() or "8766"
_EVENTS_ARM_MINUTES = 30
_EVENTS_PROBE_TIMEOUT = 0.25  # seconds; same bound as the Nestor probe below

_NESTOR_STATUS_BOOT_LINE = {
    "not_installed": "Nestor is not on this box.",
    "installed_not_answering": "Nestor did not answer; unverified turn.",
}

#: Pieces the claim patterns are built from.
_SUBJECTS = r"tests?|checks|build|suite|pytest|lint|ci|fix"
_PASS_WORDS = r"pass|passes|passed|passing|green|works"
_AUX = r"(?:are|is|now|all|has|have|been)\s+"
#: "clean" alone is too common a word ("build clean images", "clean up").
_CLEAN = r"clean\b(?!\s+(?:up|out|the|all|a|an|this|that|it|them|cache|build)\b)"
#: "they pass the baton", "it works by hashing" are not claims.
_PASS_OBJECT = (
    r"the|a|an|it|them|through|to|over|along|on|into|data|args?|arguments?|flags?"
)
_WORKS_TAIL = r"by|like|as|with|on|for|when|if|because|in|at|through|against"
_FINISHED = (
    r"(?:committed|fixed|shipped|landed|pushed|merged)(?![\w-])"
    r"(?!\s+(?:back|width|point|size|height|rate|price)\b)"
)
_VERIFIED_BY_RE = re.compile(r"\bverified\s+by\b(?P<who>[^.,;:\n]*)", re.I)

#: Success CLAIMS, not words. A turn whose prose matches one of these AND has no
#: tool call anywhere in the turn is what `gate` refuses on the first Stop
#: invocation. Second-round (`stop_hook_active`) is advisory. Each pattern is
#: applied per sentence, after code, quotes and questions are stripped, and a
#: match is dropped when the clause before it hedges (plan words) or negates.
_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "all tests pass", "tests passed", "test passes", "tests are passing"
    re.compile(
        r"\b(?:all\s+)?tests?\s+(?:(?:are|is|now|all)\s+)*"
        r"(?:pass|passes|passed|passing)\b",
        re.I,
    ),
    # "everything passes now", "everything is green"
    re.compile(
        r"\beverything\s+(?:(?:is|are|now|all)\s+)*"
        r"(?:pass|passes|passed|passing|green|works|working)\b",
        re.I,
    ),
    # "all green", "CI is green", "CI green", "CI: green"
    re.compile(
        r"\b(?:all\s+green|ci\s*(?:[:\-–—]\s*|is\s+|'s\s+|now\s+)?green)\b", re.I
    ),
    # "42 passed", "1,203 passed"
    re.compile(r"\b\d[\d,]*\s+passed\b", re.I),
    # "verified"
    re.compile(r"\bverified\b(?!\s+by\b)", re.I),
    # "verified by <anyone>" is a claim too; only the operator, on the operator's
    # own word in this turn, is exempt (see `_verified_by_is_exempt`)
    _VERIFIED_BY_RE,
    # "lint clean", "ruff is clean"
    re.compile(r"\b(?:lint|ruff)\s+(?:is\s+)?clean\b", re.I),
    # a named subject then a pass word, with a colon or dash or plain space:
    # "tests: passing", "Build - green", "CI passed", "All checks passed",
    # "The fix works", "suite is green". "clean" needs a colon/dash or a verb
    # ("build is clean"), so "build clean images" is not a claim.
    re.compile(
        rf"\b(?:{_SUBJECTS})\s*[:\-–—]+\s*(?:{_PASS_WORDS})\b"
        rf"|\b(?:{_SUBJECTS})\s*[:\-–—]+\s*{_CLEAN}"
        rf"|\b(?:{_SUBJECTS})\s+(?:{_AUX})*(?:{_PASS_WORDS})\b"
        rf"|\b(?:{_SUBJECTS})\s+(?:{_AUX})+{_CLEAN}",
        re.I,
    ),
    # a split sentence: "I ran the suite. It passes." A pronoun subject and a
    # pass word; the gate only fires when the turn has no tool call.
    re.compile(
        rf"(?:\b(?:it|they|everything)\s|\ball\s+of\s+(?:it|them)\s|\bit's\s)\s*"
        rf"(?:(?:{_AUX})*(?:pass|passes|passed|passing)\b(?!\s+(?:{_PASS_OBJECT})\b)"
        rf"|(?:{_AUX})*green\b"
        rf"|(?:{_AUX})*works\b(?!\s+(?:{_WORKS_TAIL})\b)"
        rf"|(?:{_AUX})+{_CLEAN})",
        re.I,
    ),
    # "merged", "pushed" (not "pushed back")
    re.compile(r"\b(?:merged|pushed)\b(?!\s+back\b)", re.I),
    # finished-verbs used as statements, not as plan words or adjectives:
    # "Committed.", "Fixed and pushed.", "and shipped", "I fixed it", "it landed",
    # "it's been committed", "the bug is fixed". Plan words ("once it's
    # committed") are dropped later by the hedge check, questions earlier.
    re.compile(
        rf"^[\s#*_•\-]*{_FINISHED}"
        rf"|\b(?:and|then|&)\s+{_FINISHED}"
        rf"|(?:^|\b(?:and|but|so|then)\s+)[\s*_]*(?:I|we|it|they|everything)(?:'ve|'s|'d)?\s+"
        rf"(?:(?:have|has|had|just|now|already|been|is|was|are|were|all)\s+)*{_FINISHED}"
        rf"|\b\w+\s+(?:is|are|was|were|has\s+been|have\s+been)\s+(?:(?:now|all|been)\s+)*"
        rf"{_FINISHED}",
        re.I,
    ),
    # "Done with the cleanup": a finished claim ("once I'm done with" is a plan
    # word and the hedge check drops it)
    re.compile(r"\bdone\s+with\b", re.I),
    # a subject claimed finished: "X is done", "it's complete", "we're done",
    # "I'm done". Not "done by hand", "complete enough", "done for the day":
    # the lookahead drops a prepositional or qualifying tail.
    re.compile(
        r"(?:\b\w+\s+(?:is|are)|'s|'re|'m)\s+(?:now\s+|all\s+|fully\s+)?"
        r"(?:done|complete|completed)\b"
        r"(?!\s+(?:enough|for|by|every|when|once|if|before|after|in|at|on|to|with))",
        re.I,
    ),
    # a sentence that opens with the claim itself: "Done.", "All done", "Complete:",
    # and the same as a bare marker: "**Done.**", "## Done", "Done ✅"
    re.compile(
        r"^[\s#*_•-]*(?:all\s+)?(?:done|complete|completed)"
        r"[\s*_.!✅✔✓☑️🎉]*(?:[:—–-]|$)",
        re.I,
    ),
)

#: Plan/condition words in the clause before a match: "before calling it done",
#: "when the task is done", "make sure tests pass" are not claims. Modals that
#: only soften a first-person report ("I can confirm all tests pass") are not
#: here: the earlier false fires needed only these.
_HEDGE_RE = re.compile(
    r"\b(?:before|until|till|when|whenever|once|if|whether|unless|after|ensure|"
    r"should|will|would|needs?\s+to|wants?\s+to|make\s+sure)\b|'ll\b",
    re.I,
)

#: Negation in the clause before a match: "not merged", "wasn't verified".
_NEGATION_RE = re.compile(r"\b(?:not|never|no|without|neither|nor)\b|n't\b", re.I)

#: A conjunction ends a negation's reach: "No regressions and all tests pass"
#: negates the regressions, not the pass.
_CONJUNCTION_RE = re.compile(r"\b(?:and|but|or|so|then|yet)\b", re.I)

#: A clause that opens with one of these is a question even before its "?".
_QUESTION_OPENER_RE = re.compile(
    r"^\W*(?:is|are|was|were|did|do|does|has|have|had|will|would|can|could|"
    r"should|shall|may|what|why|how|when|where|who|which|whether|want|wanna)\b",
    re.I,
)

#: Receipt ids a sentence can cite. A Kart task or dispatch id is eight
#: upper-case alphanumerics holding a digit and a letter (so "VERIFIED" and
#: "20261002" are not ids); a commit SHA is 7-40 lower-case hex with a digit;
#: a PR is "PR #N" or "pull/N". A SHA is a whole hex token: a run next to a
#: hyphen is part of something else (a UUID segment), not a commit.
_ID_UPPER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{8}(?![A-Za-z0-9])"
)
_ID_SHA_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}"
    r"(?![A-Za-z0-9_-])"
)
_ID_PR_RE = re.compile(r"(?:\bPR\s*#|\bpull/)(\d+)(?!\w)", re.I)

#: Inline code is protected, not stripped, until receipt ids have been read from
#: it: "All tests pass (`79bff83`)." cites 79bff83. The span is wrapped in
#: marker characters and its sentence punctuation hidden so it cannot split a
#: sentence; `_plain` then removes it for claim matching.
_INLINE_CODE_RE = re.compile(r"`([^`\n]*)`")
_CODE_OPEN, _CODE_STOP, _CODE_CLOSE = "\x01", "\x02", "\x03"
_PROTECTED_CODE_RE = re.compile(f"{_CODE_OPEN}[^{_CODE_CLOSE}]*{_CODE_CLOSE}")

#: Spans that are not the assistant's own first-person claim: fenced code,
#: quoted text (straight and curly), blockquote lines. (Inline code is handled
#: by `_protect_inline_code`.)
_NON_CLAIM_SPANS = (
    re.compile(r"```.*?```", re.S),
    re.compile(r'"[^"\n]*"'),
    re.compile("“[^”\n]*”"),
    re.compile(r"^\s*>.*$", re.M),
)

#: A user entry that opens with one of these is not the operator talking, for
#: transcripts that carry no `origin` field to say so.
_NON_OPERATOR_PREFIXES = (
    "<task-notification",
    "<system-reminder",
    "Stop hook feedback",
    "[Request interrupted",
    "<command-",
    "<local-command",
)

#: Byte-stable reinject lines. Fourth line closes the Cursor gap that
#: `codebase-memory-mcp install` already fills for Claude/Codex (SessionStart
#: reminder) but only wires Cursor to ~/.cursor/mcp.json — no session prompt.
REINJECT = (
    "Three-state: populated / empty / unreachable — never collapsed.",
    "Decisions go to Nestor as pairs, not into prose.",
    "Check before asserting: read the artifact, not the recollection of it.",
    "Code graph: codebase-memory-mcp (search_graph / search_code / "
    "get_architecture) before grep when the repo is indexed.",
)

_WILLOW_PRE_TOOL = frozenset(
    {"before_bash", "before_mcp", "before_write", "before_web", "before_task"}
)


def _seat_drift() -> str | None:
    if not SEAT_FILE or not os.path.isfile(SEAT_FILE):
        return f"seat file missing: {SEAT_FILE or '(unset)'}"
    text = open(SEAT_FILE, encoding="utf-8").read()
    flat = " ".join(text.split())
    anchor = "derived from the trees, never maintained by hand"
    return (
        None if anchor in flat else "seat.md no longer carries the derived-index line"
    )


def _willow_python() -> str:
    return os.environ.get("WILLOW_MCP_PYTHON", "").strip() or sys.executable


def _run_willow_module(module: str, *, stdin_text: str | None = None) -> int:
    """Run a willow-mcp hook module. When ``stdin_text`` is set, feed that
    bytes to the child and leave the parent's stdin alone — composites
    (before_stop, session_end) need the same payload for a subsequent Grove
    act after the willow module has already consumed it."""
    argv = [_willow_python(), "-m", module]
    if stdin_text is None:
        return subprocess.call(argv, stdin=sys.stdin)
    proc = subprocess.run(
        argv,
        input=stdin_text.encode("utf-8"),
        capture_output=True,
    )
    if proc.stdout:
        sys.stdout.buffer.write(proc.stdout)
        sys.stdout.buffer.flush()
    if proc.stderr:
        sys.stderr.buffer.write(proc.stderr)
        sys.stderr.buffer.flush()
    return int(proc.returncode)


def orient() -> int:
    lines = []
    try:
        from willow_mcp import blockers

        out = blockers.collect(
            APP_ID or "willow", os.environ.get("CLAUDE_SESSION_ID", "")
        )
        if out["count"]:
            lines.append(f"blocked on {out['count']}:")
            for item in out["items"]:
                lines.append(f"  - {item['summary']}")
                lines.append(f"    -> {item['effect']}")
    except Exception as exc:
        lines.append(f"blockers unreadable: {exc}")

    drift = _seat_drift()
    if drift:
        lines.append(f"seat drift: {drift}")

    # Nestor-first boot line, once per session (per proposal §3):
    # "the orient line says so once" for not-installed / not-answering.
    reach = _nestor_reach()
    boot_line = _emit_boot_line_once(reach)
    if boot_line:
        lines.append(boot_line)

    # Sealed pair 13330d1c (2026-09-22): the seat's own event stream. The
    # hook cannot arm a Monitor itself — it only says the line; the seat
    # reads it and arms one against its own /events/<seat> stream. The
    # reinject inbox line stays as the fallback (sealed: "not the primary
    # path"), not superseded by this line.
    events_line = _events_boot_line(APP_ID)
    if events_line:
        lines.append(events_line)

    if lines:
        print("\n".join(lines), file=sys.stderr)
    return 0


def session_start() -> int:
    rc = _run_willow_module("willow_mcp.session_start_hook")
    orient()
    return rc


def reinject() -> int:
    """UserPromptSubmit / PreCompact reinject. Layout (proposal §3):

    1. Nestor-first row — one line ahead of the seat lines: either an
       attributed Nestor state (`Nestor: sealed`, etc.) when reachable, or
       the one-shot boot line for `not_installed` / `installed_not_answering`.
    2. The four byte-stable REINJECT tuple entries.
    3. Seat drift indicator, if `hooks/seat.md` no longer carries the anchor.
    4. The seat's unread Grove inbox since the session's anchor (sealed pair
       11ccb0f7): oldest five unread as one line each plus a tail naming
       the rest, or one `[grove unreachable: …]` line; nothing when quiet.
       The anchor moves only past what was shown. Two desks on one app_id
       share the seat anchor (first reader wins — "surfaces once" is per
       seat, not per desk); a run with no session id shares the
       `unknown` session anchor.

    All go to stdout — Claude Code injects reinject stdout as context ahead
    of the model's turn."""
    hook_payload = _read_hook_stdin()
    prompt = str(hook_payload.get("prompt", ""))
    reach = _nestor_reach()

    lines: list[str] = []
    nestor_line = _nestor_context_line(prompt, reach)
    if nestor_line:
        lines.append(nestor_line)
    lines.extend(REINJECT)

    drift = _seat_drift()
    if drift:
        lines.append(f"(seat drift: {drift})")

    # 4. The seat's Grove inbox (sealed pair 11ccb0f7, 2026-09-21): one line
    #    per unread item since the session's anchor, or one `unreachable`
    #    line; nothing at all when the inbox is quiet, so the reinject stays
    #    byte-stable in the common case.
    sid = str(hook_payload.get("session_id", "") or SESSION_ID)
    lines.extend(_grove_inbox_lines(APP_ID, sid))

    print("\n".join(lines))
    return 0


# ── Grove inbox at reinject (sealed pair 11ccb0f7) ─────────────────────────
#
# Grove is the seat's inbound channel; the reinject is the organ that reads
# it. A steward filing (CI red on a PR this seat opened), an auditor's
# report-back, a wake — all land on the seat's own channel / @mention /
# bus address, and this section surfaces whatever arrived since the last
# prompt. Read-only: it never posts, acks, flags or mutates Grove. It only
# advances a local anchor (last-read message id) after the lines are
# emitted. Guardrail, not control (95aebeeb classification).

_GROVE_INBOX_TIMEOUT_S = 3.0  # hook budget; PreToolUse-style, never delays a turn
_GROVE_INBOX_MAX_LINES = 5
_GROVE_INBOX_SNIPPET = 140


def _hook_state_dir() -> Path:
    """Per-hook state beside the deposits: `<root>/deposits/hook-state/`."""
    return _deposit_dir() / "hook-state"


def _grove_anchor_path(kind: str, key: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key or "unknown")[:80]
    return _hook_state_dir() / f"grove-anchor-{kind}-{safe}.json"


_ANCHOR_UNREADABLE = "unreadable"


def _read_anchor(path: Path) -> int | None | str:
    """Three states (Loki 7AA9F436): the stored last-read id; ``None`` when
    there is no anchor file (absent — the seed case); the string
    ``"unreadable"`` when a file exists but cannot be read or parsed. An
    unreadable anchor must never be mistaken for absent, or the seed would
    overwrite it at the high-water mark and drop the whole unread backlog."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _ANCHOR_UNREADABLE
    last = data.get("last_id") if isinstance(data, dict) else None
    if isinstance(last, bool) or not isinstance(last, int) or last < 0:
        return _ANCHOR_UNREADABLE
    return int(last)


def _write_anchor(path: Path, last_id: int) -> None:
    """Best effort; an unwritable state dir must never fail the reinject —
    the cost is a repeated line next turn, not a lost one."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"last_id": int(last_id), "at": datetime.now(timezone.utc).isoformat()}
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def _events_since_id(app_id: str) -> int:
    """Best-effort ``since_id`` for the boot line: the seat-level Grove
    anchor the reinject inbox already maintains (the same last-read id), or
    0 when no anchor exists yet or it is unreadable — a fresh Monitor then
    starts from the seat's current unread tail rather than refusing to
    arm."""
    anchor = _read_anchor(_grove_anchor_path("seat", app_id))
    return anchor if isinstance(anchor, int) else 0


def _events_health_probe() -> dict | None:
    """Bounded GET of grove_serve's own ``/health`` (250 ms — the same
    budget ``_nestor_reach`` uses below), returning its ``events`` field, or
    ``None`` on any failure (connection refused, timeout, malformed JSON,
    a body with no ``events`` field).

    Replaces a bare TCP probe (Loki FA0EFB5F low) with one that also reads
    the state HTTP already carries: a page can be up with the WS library
    still missing (Loki 1BA3415E F1 — ``grove-serve-run`` now execs the
    server either way when its self-install fails), and a bare "can I
    connect" probe cannot tell that apart from "page up, stream live". One
    round-trip answers both questions the boot line needs.
    """
    try:
        with urllib.request.urlopen(
            f"http://{_EVENTS_HOST}:{_EVENTS_PORT}/health",
            timeout=_EVENTS_PROBE_TIMEOUT,
        ) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    events = body.get("events") if isinstance(body, dict) else None
    return events if isinstance(events, dict) else None


def _events_boot_line(app_id: str) -> str | None:
    """One boot line naming the seat's own event stream (sealed 13330d1c):
    `arm a Monitor on ws://127.0.0.1:8766/events/<seat>?since_id=<n>` with a
    30-minute timeout, re-armed at expiry — only when `/health` answers AND
    its `events` field reads `populated` (`_events_health_probe`).

    Two ways the promise would otherwise be broken, both said plainly
    instead: the page itself is unreachable — "served page down; reinject
    inbox is the path" — or the page is up but the stream is dark (Loki
    1BA3415E F1: a WS library that failed to install, or any other
    non-`populated` `events` state) — "stream dark: <reason>; reinject
    inbox is the path". The hook only says the line — it cannot arm a
    Monitor itself; the seat reading this boot line does. Returns None
    with no app_id (nothing to seat the stream to)."""
    if not app_id:
        return None
    events = _events_health_probe()
    if events is None:
        return "served page down; reinject inbox is the path"
    if events.get("state") != "populated":
        reason = events.get("reason") or "unknown"
        return f"stream dark: {reason}; reinject inbox is the path"
    since_id = _events_since_id(app_id)
    url = f"ws://{_EVENTS_HOST}:{_EVENTS_PORT}/events/{app_id}?since_id={since_id}"
    return (
        f"arm a Monitor on {url} "
        f"({_EVENTS_ARM_MINUTES}-minute timeout, re-arm on expiry)"
    )


def _grove_inbox_read(app_id: str, since_id: int) -> dict[str, Any]:
    """Read the seat's inbox bundle through willow-mcp's Grove reader.

    Returns a three-state dict: {"state": "populated"|"empty"|"unreachable",
    "rows": [...], "max_id": int, "reason": str}. Imports are local so a box
    without willow-mcp on this interpreter reads as `unreachable` with the
    reason, never as an empty inbox.
    """
    try:
        from willow_mcp import grove as _grove
        from willow_mcp.db import get_pg, last_pg_error
    except Exception as exc:  # ImportError, or a broken install
        return {
            "state": "unreachable",
            "reason": f"willow_mcp import: {exc}",
            "rows": [],
            "max_id": since_id,
        }
    try:
        pg = get_pg()
    except Exception as exc:
        return {
            "state": "unreachable",
            "reason": f"postgres: {exc}",
            "rows": [],
            "max_id": since_id,
        }
    if not pg:
        detail = ""
        try:
            detail = str(last_pg_error() or "")
        except Exception:
            pass
        return {
            "state": "unreachable",
            "reason": f"postgres unavailable {detail}".strip(),
            "rows": [],
            "max_id": since_id,
        }
    try:
        from willow_mcp.grove_tools import resolve_grove_sender

        who = resolve_grove_sender(app_id) if app_id else app_id
    except Exception:
        who = app_id
    if not who:
        return {
            "state": "unreachable",
            "reason": "WILLOW_APP_ID unset",
            "rows": [],
            "max_id": since_id,
        }
    try:
        rows = _grove.inbox_bundle(pg, who, since_id=since_id, merge_limit=80)
        max_id = _grove_max_message_id(pg, since_id)
    except Exception as exc:
        return {
            "state": "unreachable",
            "reason": f"grove: {exc}",
            "rows": [],
            "max_id": since_id,
        }
    rows = list(_grove.jsonify(rows))
    # The seat's own posts are not inbound: a message the seat wrote to its
    # own channel would otherwise echo back on the next prompt.
    rows = [r for r in rows if not _is_own_post(r, who, app_id)]
    return {
        "state": "populated" if rows else "empty",
        "reason": "",
        "rows": rows,
        "max_id": max_id,
    }


def _grove_max_message_id(pg, floor: int) -> int:
    """Current high-water mark of grove.messages, so a first-ever anchor is
    seeded at "now" rather than at zero (which would replay every message
    the seat ever received on the first prompt of a fresh box)."""
    cur = pg.cursor()
    try:
        cur.execute("SELECT COALESCE(MAX(id), 0) FROM grove.messages")
        row = cur.fetchone()
    finally:
        cur.close()
    top = int(row[0]) if row and row[0] is not None else 0
    return max(top, int(floor))


def _is_own_post(row: dict, who: str, app_id: str) -> bool:
    sender = str(row.get("sender") or "").strip().lower()
    return bool(sender) and sender in {who.lower(), (app_id or "").lower()}


def _grove_inbox_format(row: dict) -> str | None:
    """`[grove #<channel> <sender>] <first 140 chars>` — None for a row that
    lacks the fields a line needs (counted, not crashed on). No timestamp:
    `inbox_bundle` rows are {id, channel, sender, content} and nothing else
    reaches the hook (Loki 15D211C7); the message id orders them."""
    if not isinstance(row, dict):
        return None
    channel = str(row.get("channel") or row.get("channel_name") or "").strip()
    sender = str(row.get("sender") or "").strip()
    content = str(row.get("content") or "").strip()
    if not (sender and content):
        return None
    snippet = " ".join(content.split())
    if len(snippet) > _GROVE_INBOX_SNIPPET:
        snippet = snippet[: _GROVE_INBOX_SNIPPET - 1] + "…"
    where = f" #{channel.lstrip('#')}" if channel else ""
    return f"[grove{where} {sender}] {snippet}"


def _grove_inbox_lines(app_id: str, session_id: str) -> list[str]:
    """Compose the inbox section. Anchor resolution, in order: this session's
    anchor; else the seat-level anchor (so a red that landed between two
    sessions still surfaces once, in the next one); else seed at the current
    high-water mark and emit nothing (first run on a box never replays
    history). Both anchors advance only after the lines are emitted; an
    `unreachable` read leaves them untouched."""
    if not app_id:
        return []
    session_anchor = _grove_anchor_path("session", session_id)
    seat_anchor = _grove_anchor_path("seat", app_id)
    since = _read_anchor(session_anchor)
    if since is None or since == _ANCHOR_UNREADABLE:
        # A corrupt session anchor falls back to the seat's; a corrupt seat
        # anchor is said, not seeded over — nothing is read, nothing is
        # written, and the backlog stays where it is until a human looks.
        since = _read_anchor(seat_anchor)
        if since == _ANCHOR_UNREADABLE:
            return [f"[grove anchor unreadable: {seat_anchor}]"]
    seeding = since is None
    floor = int(since or 0)

    holder: list[dict[str, Any]] = []

    def _work() -> None:
        holder.append(_grove_inbox_read(app_id, floor))

    worker = threading.Thread(target=_work, name="grove-inbox-reinject", daemon=True)
    worker.start()
    worker.join(_GROVE_INBOX_TIMEOUT_S)
    if worker.is_alive() or not holder:
        return [f"[grove unreachable: timeout after {_GROVE_INBOX_TIMEOUT_S:.0f}s]"]
    result = holder[0]

    if result["state"] == "unreachable":
        # One line, bounded: psycopg2's full diagnosis is useful in a log,
        # not as a per-prompt banner.
        reason = " ".join(str(result.get("reason") or "unknown").split())
        if len(reason) > 160:
            reason = reason[:159] + "…"
        return [f"[grove unreachable: {reason}]"]

    max_id = int(result.get("max_id") or 0)
    if seeding:
        # First anchor for this seat on this box: start from now, say nothing.
        _write_anchor(session_anchor, max_id)
        _write_anchor(seat_anchor, max_id)
        return []

    rows = result["rows"]
    if not rows:
        return []

    def _row_id(r: Any) -> int:
        try:
            return int(r.get("id") or 0) if isinstance(r, dict) else 0
        except (TypeError, ValueError):
            return 0

    # Oldest first: the seat reads its backlog in the order it arrived, five
    # per prompt, and the anchor moves only past what was SHOWN — the rest
    # surfaces on the next prompt rather than being consumed by the tail
    # line (Loki 15D211C7). Known cost: the reader returns the newest 80
    # unread; a backlog deeper than that loses its oldest rows from the
    # hook (not from grove_inbox with since_id), and the tail line names
    # the anchor so the seat can pull them itself.
    ordered = sorted(rows, key=_row_id)
    out: list[str] = []
    skipped = 0
    shown = 0
    last_shown = floor
    for row in ordered:
        if shown >= _GROVE_INBOX_MAX_LINES:
            break
        line = _grove_inbox_format(row)
        rid = _row_id(row)
        if line is None:
            skipped += 1
            last_shown = max(last_shown, rid)  # unreadable is consumed, not re-shown
            continue
        out.append(line)
        shown += 1
        last_shown = max(last_shown, rid)
    remaining = sum(1 for r in ordered if _row_id(r) > last_shown)
    if remaining > 0:
        out.append(
            f"… and {remaining} more — next prompt, or grove_inbox(since_id={last_shown})"
        )
    if skipped:
        out.append(f"[grove: {skipped} unreadable message(s) skipped]")

    _write_anchor(session_anchor, last_shown)
    _write_anchor(seat_anchor, last_shown)
    return out


def before_stop() -> int:
    """Stop composite: willow stop_lint_hook, then Grove gate().

    Sealed row names the Grove act (`gate`); live action runs the willow
    module first — same composite shape as session_start / session_end.
    Stdin is buffered once so both halves see the Stop payload."""
    raw = sys.stdin.read()
    lint_rc = _run_willow_module("willow_mcp.stop_lint_hook", stdin_text=raw)
    # gate() reads stdin via _read_hook_stdin — restore the buffered payload.
    sys.stdin = StringIO(raw)  # type: ignore[assignment]
    gate_rc = gate()
    return lint_rc if lint_rc else gate_rc


def session_end() -> int:
    """SessionEnd composite: willow session_stop_hook (fallback closeout),
    then Grove deposit(). Deposit is SessionEnd-only; the stop hook skips
    its instruments when session_handoff_write already closed the session."""
    raw = sys.stdin.read()
    rc = _run_willow_module("willow_mcp.session_stop_hook", stdin_text=raw)
    sys.stdin = StringIO(raw)  # type: ignore[assignment]
    deposit()
    return rc


def _nestor_reach() -> str:
    """Probe Nestor's known port and CLI. Returns one of:
    - "reachable" — 8765 accepts a TCP connection.
    - "installed_not_answering" — 8765 refuses but the `nestor` CLI is on PATH.
    - "not_installed" — 8765 refuses and there is no `nestor` CLI.

    Bounded socket timeout (250ms) so a slow probe never delays a Claude Code
    turn. Any exception on the socket side falls to the CLI check.
    """
    try:
        with socket.create_connection(
            ("127.0.0.1", _NESTOR_PORT), timeout=_NESTOR_PROBE_TIMEOUT
        ):
            return "reachable"
    except (OSError, socket.timeout):
        pass
    return "installed_not_answering" if shutil.which("nestor") else "not_installed"


def _nestor_ask(prompt: str) -> dict:
    """Put ``prompt`` to Nestor's CLI. Always returns a dict with ``state``
    in {sealed, draft, pending, unreachable} — never None, never silent
    empty (INVARIANTS §1 / gap 7b664e84db8d).

    Live CLI (nestor ≥0.16): ``nestor ask [--from|--to] text`` with global
    ``--json``. Decision domains are explicit; stdin is not the prompt.
    """
    if not prompt.strip():
        return {"state": "unreachable", "reason": "empty_prompt"}
    if not shutil.which("nestor"):
        return {"state": "unreachable", "reason": "not_installed"}
    try:
        result = subprocess.run(
            [
                "nestor",
                "ask",
                "--from",
                "decision",
                "--to",
                "decision",
                "--json",
                "--engine",
                "offline",
                prompt,
            ],
            capture_output=True,
            timeout=_NESTOR_ASK_TIMEOUT,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {"state": "unreachable", "reason": type(exc).__name__}
    if result.returncode != 0:
        return {
            "state": "unreachable",
            "reason": f"rc={result.returncode}",
        }
    try:
        parsed = json.loads(result.stdout.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"state": "unreachable", "reason": "bad_json"}
    if not isinstance(parsed, dict):
        return {"state": "unreachable", "reason": "not_object"}
    passage = parsed.get("passage")
    if not isinstance(passage, dict):
        passage = {}
    state = passage.get("state") or parsed.get("state") or "pending"
    if state not in ("sealed", "draft", "pending"):
        # Unknown cascade label — surface rather than invent.
        state = str(state) if state else "pending"
    out: dict[str, Any] = {"state": state}
    meta = passage.get("meta") if isinstance(passage.get("meta"), dict) else {}
    age = meta.get("age", parsed.get("age"))
    if isinstance(age, (int, float)):
        out["age"] = age
    matches = parsed.get("matches")
    if isinstance(matches, list):
        out["matches"] = matches
    return out


def _status_line_sentinel_path(reach: str) -> Path:
    """Per-session flag so the boot line for `not_installed` /
    `installed_not_answering` prints once at session_start / first reinject
    and does not repeat on every prompt_submit."""
    sid = SESSION_ID or "unknown"
    return Path(f"/tmp/willow-nestor-status-{sid}-{reach}.flag")


def _emit_boot_line_once(reach: str) -> str | None:
    """Return the boot line for this state if it hasn't been emitted this
    session yet; otherwise None. Uses a /tmp sentinel keyed on session id +
    state so a transition (not_installed → installed_not_answering) still
    prints once."""
    if reach not in _NESTOR_STATUS_BOOT_LINE:
        return None
    sentinel = _status_line_sentinel_path(reach)
    if sentinel.exists():
        return None
    try:
        sentinel.touch()
    except OSError:
        # Best effort: if /tmp is unwritable, print each turn rather than
        # crash the reinject.
        pass
    return _NESTOR_STATUS_BOOT_LINE[reach]


def _nestor_context_line(prompt: str, reach: str) -> str | None:
    """One-line attributed Nestor context ahead of a turn's reinject.

    Reachable → call _nestor_ask; always emit `Nestor: <state>` (including
    `unreachable` on CLI miss). Not installed / not answering → boot line
    ONCE per session.
    """
    if reach == "reachable":
        answer = _nestor_ask(prompt)
        state = answer.get("state", "unreachable")
        age = answer.get("age")
        age_str = f" (age {age}s)" if isinstance(age, (int, float)) else ""
        return f"Nestor: {state}{age_str}"
    return _emit_boot_line_once(reach)


def _count_unsealed_drafts() -> int:
    """Count draft pairs across willows-grove/nestor/*.json bundles. These are
    the pairs a session has proposed but the operator has not yet sealed —
    the input to the Jarvis close-out's first table row."""
    nestor_dir = Path(__file__).resolve().parent.parent / "nestor"
    if not nestor_dir.is_dir():
        return 0
    total = 0
    for bundle_path in nestor_dir.glob("*.json"):
        try:
            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for pair in bundle.get("pairs", []) or []:
            if isinstance(pair, dict) and pair.get("status") == "draft":
                total += 1
    return total


def _launch_nestor_ui() -> None:
    """Fire-and-forget: start `nestor ui` on the loopback keep store. No wait,
    no stdio hookup — if it succeeds, the next probe sees 8765 answering; if
    it fails, the next Jarvis line still reads correctly (unsealed drafts
    remain unsealed). Never raises."""
    try:
        subprocess.Popen(
            ["nestor", "ui", "--loopback"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _jarvis_close_out() -> str | None:
    """Compose the deposit's close-out line per proposal §3.

    Reads: number of unsealed drafts across this repo's nestor/ bundles, and
    whether Nestor UI is answering on 8765.

    - unsealed > 0, UI not serving → launch it fire-and-forget; return the line.
    - unsealed > 0, UI already serving → return the same line, no launch.
    - unsealed == 0 → None (voice says nothing).
    """
    unsealed = _count_unsealed_drafts()
    if unsealed == 0:
        return None
    if _nestor_reach() != "reachable":
        _launch_nestor_ui()
    return "The store is open if you'd like to sign them."


def unimplemented(action: str) -> int:
    print(
        f"grove-hook: {action} is declared but not built yet — failing open. "
        f"See proposal §3.",
        file=sys.stderr,
    )
    return 0


def _read_hook_stdin() -> dict[str, Any]:
    """Read the JSON payload Claude Code writes to a hook's stdin. Empty or
    invalid input reads as an empty dict so the hook fails open on shape
    changes."""
    try:
        raw = sys.stdin.read()
    except OSError:
        return {}
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def _iter_transcript(transcript_path: Path):
    """Yield decoded JSON entries from a Claude Code transcript (JSONL).
    Silently skips malformed lines so a corrupted transcript can't fail the
    hook itself."""
    if not transcript_path or not transcript_path.is_file():
        return
    with transcript_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def _turn_content_blocks(entry: dict) -> list:
    """Extract the content blocks from a transcript entry, accepting both
    the flat `entry["content"]` shape and the nested `entry["message"]["content"]`
    shape different Claude Code versions have shipped."""
    content = entry.get("content")
    if content is None:
        msg = entry.get("message")
        if isinstance(msg, dict):
            content = msg.get("content")
    if isinstance(content, list):
        return content
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return []


def _entry_role(entry: dict) -> str | None:
    """`assistant` / `user` for a transcript entry, accepting both the
    `type` and the flat `role` spelling."""
    for key in ("type", "role"):
        if entry.get(key) in ("assistant", "user"):
            return entry[key]
    return None


#: A compaction summary or a cross-machine resume is the harness talking, never
#: the operator, whatever fields the entry carries.
_COMPACTION_PREFIXES = ("This session is being continued",)


def _user_text(entry: dict) -> str | None:
    """The text of a user entry that carries text and no tool_result; None for
    anything else (tool results, assistant entries, empty entries)."""
    if _entry_role(entry) != "user":
        return None
    blocks = [b for b in _turn_content_blocks(entry) if isinstance(b, dict)]
    if any(b.get("type") == "tool_result" for b in blocks):
        return None
    texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
    return texts[0] if texts else None


def _is_compaction_summary(entry: dict) -> bool:
    text = _user_text(entry)
    return bool(entry.get("isCompactSummary")) or (
        text is not None and text.lstrip().startswith(_COMPACTION_PREFIXES)
    )


def _is_operator_message(entry: dict) -> bool:
    """True only for a real operator message: a user entry with text, no
    tool_result, not meta (hook feedback, resume), not a compaction summary and
    not a task notification. When the entry carries `origin`,
    `origin.kind == "human"` decides; otherwise the text prefix does."""
    if entry.get("isMeta") or entry.get("isSidechain"):
        return False
    text = _user_text(entry)
    if text is None or _is_compaction_summary(entry):
        return False
    origin = entry.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    return not text.lstrip().startswith(_NON_OPERATOR_PREFIXES)


def _is_turn_boundary(entry: dict) -> bool:
    """True when `entry` starts a new turn: an operator message, or any other
    user text that is not a tool result and not a tool's own attachment (a
    background-task wake, an `isMeta` resume, a compaction summary, hook
    feedback). Tool calls before such a boundary belong to the earlier turn."""
    if entry.get("isSidechain"):
        return False
    if _is_operator_message(entry):
        return True
    if _user_text(entry) is None:
        return False
    if entry.get("sourceToolUseID") or entry.get("sourceToolAssistantUUID"):
        return False
    origin = entry.get("origin")
    return (
        bool(entry.get("isMeta"))
        or _is_compaction_summary(entry)
        or (isinstance(origin, dict) and origin.get("kind") != "human")
        or _user_text(entry).lstrip().startswith("<task-notification")
    )


def _tool_result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
    return ""


def _read_turn(transcript_path: Path) -> tuple[list[dict], str, str]:
    """The assistant entries of the current turn (since the last turn boundary),
    the text of every tool_result in the whole transcript (the record a cited
    receipt id is checked against), and the operator's own words that opened
    this turn ("" when the boundary was not the operator). Claude Code writes
    one content block per assistant entry, so the turn is the whole span, not
    the last entry: tool_use and the closing text live in different entries."""
    turn: list[dict] = []
    record: list[str] = []
    operator_text = ""
    for entry in _iter_transcript(transcript_path):
        if _is_turn_boundary(entry):
            turn = []
            operator_text = (
                (_user_text(entry) or "") if _is_operator_message(entry) else ""
            )
        elif _entry_role(entry) == "assistant" and not entry.get("isSidechain"):
            turn.append(entry)
        elif _entry_role(entry) == "user":
            for b in _turn_content_blocks(entry):
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    record.append(_tool_result_text(b))
    return turn, "\n".join(record), operator_text


def _current_turn(transcript_path: Path) -> list[dict]:
    """The assistant entries since the last turn boundary."""
    return _read_turn(transcript_path)[0]


def _protect_inline_code(text: str) -> str:
    return _INLINE_CODE_RE.sub(
        lambda m: _CODE_OPEN + re.sub(r"[.!?]", _CODE_STOP, m.group(1)) + _CODE_CLOSE,
        text,
    )


def _plain(piece: str) -> str:
    """`piece` with its inline-code spans removed: what claim matching reads."""
    return _PROTECTED_CODE_RE.sub(" ", piece)


def _ids_view(piece: str) -> str:
    """`piece` with inline-code spans opened up: what receipt-id reading sees,
    before any code stripping."""
    return (
        piece.replace(_CODE_OPEN, " ")
        .replace(_CODE_CLOSE, " ")
        .replace(_CODE_STOP, ".")
    )


def _claim_sentences(text: str) -> list[str]:
    """Pieces of `text` that could carry the assistant's own claim: code,
    quotes and blockquotes removed, questions dropped. A question does not void
    a claim stated before it in the same sentence ("All tests pass, right?"):
    the sentence is cut into clauses and only the question clauses go. Inline
    code stays in the pieces as a protected span (see `_plain`, `_ids_view`)."""
    text = _NON_CLAIM_SPANS[0].sub(" ", text)  # fenced code first
    text = _protect_inline_code(text)
    for span in _NON_CLAIM_SPANS[1:]:
        text = span.sub(" ", text)
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        sentence = sentence.strip()
        if not sentence:
            continue
        if not sentence.rstrip(" *_)\"'").endswith("?"):
            out.append(sentence)
            continue
        clauses = re.split(r"\s*(?:[,;]|—|–|\s-\s)\s*", sentence)
        for clause in clauses[:-1]:
            if clause.strip() and not _QUESTION_OPENER_RE.match(clause):
                out.append(clause.strip())
    return out


def _id_in_record(kind: str, value: str, record: str) -> bool:
    if kind == "pr":
        # `#N` as a word (not `#5a5a5a`, not `&#5;`) or `pull/N`, nothing else
        return bool(re.search(rf"(?<![\w&])#{value}(?!\w)|pull/{value}(?!\w)", record))
    if kind == "sha":
        # a whole hex token on both sides; one must be a prefix of the other
        return any(
            t.startswith(value) or value.startswith(t)
            for t in _ID_SHA_RE.findall(record)
        )
    return bool(
        re.search(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", record)
    )


def _cited_ids(sentence: str) -> list[tuple[str, str]]:
    ids = [("pr", m) for m in _ID_PR_RE.findall(sentence)]
    ids += [("sha", m) for m in _ID_SHA_RE.findall(sentence)]
    ids += [("id", m) for m in _ID_UPPER_RE.findall(sentence)]
    return ids


_OPERATOR_NAME_RE = re.compile(
    r"(?:sean(?:[\s-]+campbell)?|the\s+operator|operator|you)", re.I
)
_OPERATOR_SAYS_RE = re.compile(
    r"\b(?:verified|verify|checked|confirmed|tested|ran\s+it)\b", re.I
)


def _verified_by_is_exempt(who: str, operator_text: str) -> bool:
    """ "Verified by <who>" is not the assistant's claim only when <who> is the
    operator and the operator's own message in this turn says so."""
    return bool(
        _OPERATOR_NAME_RE.fullmatch(who.strip())
        and _OPERATOR_SAYS_RE.search(operator_text or "")
    )


def _has_success_claim(
    text: str, record: str | None = None, operator_text: str = ""
) -> bool:
    """True when `text` claims a checkable success: a `_CLAIM_PATTERNS` match
    whose preceding clause neither hedges nor negates. With `record` (the
    transcript's tool_result text) a sentence that cites receipt ids passes
    only when every cited id is in the record; an invented id does not back it.
    Ids are read before inline code is stripped. `operator_text` is what the
    operator said at the start of the turn (see `_verified_by_is_exempt`)."""
    for raw in _claim_sentences(text):
        sentence = _plain(raw)
        cited = _cited_ids(_ids_view(raw))
        if cited and all(_id_in_record(k, v, record or "") for k, v in cited):
            continue
        for pattern in _CLAIM_PATTERNS:
            for m in pattern.finditer(sentence):
                if pattern is _VERIFIED_BY_RE and _verified_by_is_exempt(
                    m.group("who"), operator_text
                ):
                    continue
                clause = re.split(r"[,;:—]|\s-\s", sentence[: m.start()])[-1]
                if _HEDGE_RE.search(clause):
                    continue
                if _NEGATION_RE.search(_CONJUNCTION_RE.split(clause)[-1]):
                    continue
                return True
    return False


def gate() -> int:
    """Stop-event gate: refuse a turn that claims success with no tool call
    anywhere in the turn (everything since the last operator message). Block
    once (first Stop of a turn); advisory on `stop_hook_active` (second and
    subsequent) so the flow can complete after Claude sees the block."""
    payload = _read_hook_stdin()

    if payload.get("stop_hook_active"):
        # Second-round Stop after a block: don't fight the pinentry flow the
        # approval broker §5c is designing; print an advisory and let go.
        print(
            "grove gate (advisory, stop_hook_active): allowing the turn to end.",
            file=sys.stderr,
        )
        return 0

    transcript_path_str = payload.get("transcript_path", "")
    if not transcript_path_str:
        return 0

    turn, record, operator_text = _read_turn(Path(transcript_path_str))
    if not turn:
        return 0

    blocks = [b for entry in turn for b in _turn_content_blocks(entry)]
    text = "\n".join(
        b.get("text", "")
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text"
    )
    tool_calls = [
        b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"
    ]

    if _has_success_claim(text, record, operator_text) and not tool_calls:
        reason = (
            "grove gate: this turn claims a success ('tests pass' / 'verified' / "
            "'merged' / 'X is done') but has no tool call anywhere in the turn "
            "(since the last operator message, task wake or resume). Run the "
            "check first, or cite the artifact that shows it, exactly as it "
            "already appears in a tool result in this transcript: a Kart task "
            "id or dispatch id (8 upper-case characters), a commit SHA (7-40 "
            "hex characters, as a whole token), 'PR #N' or 'pull/N'. Second "
            "Stop invocation (stop_hook_active) will not block."
        )
        # Structured Stop hook response: `decision: block` + `reason` shows the
        # reason back to Claude, which retries. Same shape willow-mcp's stop
        # gate uses.
        print(json.dumps({"decision": "block", "reason": reason}))
        return 0

    return 0


def _deposit_dir() -> Path:
    """Where session summaries land. Honors $WILLOW_HOME (fleet convention),
    then falls back to ~/.willow/. The deposit lives at
    `<root>/deposits/<sid>.json`."""
    home = os.environ.get("WILLOW_HOME", "").strip()
    root = Path(home) if home else Path.home() / ".willow"
    return root / "deposits"


def _summarize_tool_calls(transcript_path: Path) -> dict:
    """Walk the transcript and count tool_use blocks by tool name."""
    counts: dict[str, int] = {}
    total = 0
    for entry in _iter_transcript(transcript_path):
        for block in _turn_content_blocks(entry):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name", "unknown")
                counts[name] = counts.get(name, 0) + 1
                total += 1
    return {"total": total, "by_tool": counts}


def deposit() -> int:
    """SessionEnd deposit: write a JSON summary of this session's tool calls
    to the deposits directory. SessionEnd cannot block per Nestor's finding;
    on any error the hook warns to stderr and exits zero. Nestor kb_journal
    + pair-proposal writes are a follow-up (design pass pending)."""
    payload = _read_hook_stdin()
    sid = (
        payload.get("session_id", "")
        or os.environ.get("CLAUDE_SESSION_ID", "")
        or "unknown"
    )
    transcript_path = Path(payload.get("transcript_path", ""))

    summary = {
        "session_id": sid,
        "app_id": APP_ID,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "tool_calls": _summarize_tool_calls(transcript_path),
        "seat_drift": _seat_drift(),
    }
    outdir = _deposit_dir()
    try:
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / f"{sid}.json").write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        # SessionEnd cannot block; warn and continue.
        print(f"grove deposit: could not write under {outdir}: {exc}", file=sys.stderr)

    # Jarvis close-out: one sentence, no checklist (proposal §3). Only prints
    # a line when there are unsealed drafts on disk; on the "unsealed + UI
    # not serving" state, also launches nestor ui fire-and-forget.
    jarvis = _jarvis_close_out()
    if jarvis:
        print(jarvis, file=sys.stderr)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: grove-hook <client> <action>", file=sys.stderr)
        return 0
    action = argv[2]
    if action == "session_start":
        return session_start()
    if action == "orient":
        return orient()
    if action == "reinject":
        return reinject()
    if action in _WILLOW_PRE_TOOL:
        return _run_willow_module("willow_mcp.pre_tool_hook")
    if action == "before_stop":
        return before_stop()
    if action == "session_end":
        return session_end()
    if action == "gate":
        return gate()
    if action == "deposit":
        return deposit()
    print(f"grove-hook: unknown action {action!r} — failing open", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
