"""The Stop gate blocks unbacked success claims, not words (gap b8f26f57d9fb).

Fixtures under tests/fixtures/stop_gate/ are turn skeletons lifted from the
desk session b0bb6e93 transcript: the closing text plus the tool_use /
tool_result shape, never a tool output body. `_entries` rebuilds them in the
shape Claude Code really writes: ONE content block per assistant entry, tool
results as separate user entries, the operator's message carrying
`origin.kind == "human"`.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "hooks"
FIXTURES = Path(__file__).parent / "fixtures" / "stop_gate"
if str(HOOKS) not in sys.path:
    sys.path.insert(0, str(HOOKS))

import grove_hook  # noqa: E402


def _entries(skeleton: list[list[str]]) -> list[dict]:
    out: list[dict] = []
    for item in skeleton:
        kind = item[0]
        if kind == "operator":
            out.append(
                {
                    "type": "user",
                    "origin": {"kind": "human"},
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "operator words"}],
                    },
                }
            )
        elif kind == "task_notification":
            out.append(
                {
                    "type": "user",
                    "origin": {"kind": "task-notification", "producer": "session-task"},
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "<task-notification>"}],
                    },
                }
            )
        elif kind == "hook_feedback":
            out.append(
                {
                    "type": "user",
                    "isMeta": True,
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "Stop hook feedback:\n"}],
                    },
                }
            )
        elif kind == "tool_result":
            out.append(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "content": ""}],
                    },
                }
            )
        elif kind == "tool_use":
            out.append(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "name": item[1], "input": {}}],
                    },
                }
            )
        elif kind == "thinking":
            out.append(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "thinking", "thinking": ""}],
                    },
                }
            )
        elif kind == "text":
            out.append(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": item[1]}],
                    },
                }
            )
        else:  # pragma: no cover - fixture typo guard
            raise AssertionError(f"unknown skeleton item {item!r}")
    return out


def _run_gate(tmp_path, monkeypatch, capsys, skeleton, **payload_extra) -> str:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "".join(json.dumps(e) + "\n" for e in _entries(skeleton)), encoding="utf-8"
    )
    payload = {"transcript_path": str(transcript), **payload_extra}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert grove_hook.gate() == 0
    return capsys.readouterr().out


def _fixture_paths() -> list[Path]:
    return sorted(FIXTURES.glob("*.json"))


def test_import_path_is_this_checkouts_hooks():
    assert Path(grove_hook.__file__).resolve() == HOOKS / "grove_hook.py"


def test_fixtures_exist_and_stay_small():
    paths = _fixture_paths()
    assert len(paths) >= 6
    for p in paths:
        assert p.stat().st_size < 2048, f"{p.name} is over 2 KB"


@pytest.mark.parametrize("path", _fixture_paths(), ids=lambda p: p.stem)
def test_real_false_fires_do_not_block(path, tmp_path, monkeypatch, capsys):
    fx = json.loads(path.read_text(encoding="utf-8"))
    assert fx["expect"] == "allow"
    assert _run_gate(tmp_path, monkeypatch, capsys, fx["turn"]) == ""


# ── true positives: still fail closed ─────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "All tests pass.",
        "Verified and merged.",
        "CI is green, 42 passed.",
        "The migration is done.",
        "Done.",
        "Ruff is clean and I pushed it.",
    ],
)
def test_claim_with_no_tool_call_blocks(text, tmp_path, monkeypatch, capsys):
    out = _run_gate(tmp_path, monkeypatch, capsys, [["operator"], ["text", text]])
    assert json.loads(out)["decision"] == "block"


def test_claim_whose_only_tool_call_predates_the_operators_latest_message_blocks(
    tmp_path, monkeypatch, capsys
):
    skeleton = [
        ["operator"],
        ["tool_use", "Bash"],
        ["tool_result"],
        ["text", "Ran it."],
        ["operator"],
        ["text", "All tests pass."],
    ]
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    assert json.loads(out)["decision"] == "block"


def test_claim_after_only_hook_feedback_and_notification_still_blocks(
    tmp_path, monkeypatch, capsys
):
    # neither is the operator: the span reaches back to the real message, which
    # had no tool call, so the claim is unbacked.
    skeleton = [
        ["operator"],
        ["text", "Looked at it."],
        ["hook_feedback"],
        ["task_notification"],
        ["text", "All tests pass."],
    ]
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    assert json.loads(out)["decision"] == "block"


# ── backed claims: any tool_use in the turn counts ────────────────────────


def test_claim_backed_by_a_tool_call_earlier_in_the_turn_is_allowed(
    tmp_path, monkeypatch, capsys
):
    skeleton = [
        ["operator"],
        ["tool_use", "mcp__willow-mcp__task_submit"],
        ["tool_result"],
        ["thinking"],
        ["text", "All tests pass. Verified and merged."],
    ]
    assert _run_gate(tmp_path, monkeypatch, capsys, skeleton) == ""


def test_tool_call_before_a_notification_or_hook_feedback_still_counts(
    tmp_path, monkeypatch, capsys
):
    skeleton = [
        ["operator"],
        ["tool_use", "Bash"],
        ["tool_result"],
        ["task_notification"],
        ["hook_feedback"],
        ["text", "CI is green."],
    ]
    assert _run_gate(tmp_path, monkeypatch, capsys, skeleton) == ""


# ── edge cases ────────────────────────────────────────────────────────────


def test_empty_turn_is_allowed(tmp_path, monkeypatch, capsys):
    assert _run_gate(tmp_path, monkeypatch, capsys, [["operator"]]) == ""


def test_turn_that_is_only_a_tool_call_is_allowed(tmp_path, monkeypatch, capsys):
    skeleton = [["operator"], ["tool_use", "Read"]]
    assert _run_gate(tmp_path, monkeypatch, capsys, skeleton) == ""


def test_claim_inside_a_code_block_is_not_a_claim(tmp_path, monkeypatch, capsys):
    text = "Expected output:\n```\nall tests pass\n42 passed\n```\nNothing run yet."
    assert (
        _run_gate(tmp_path, monkeypatch, capsys, [["operator"], ["text", text]]) == ""
    )


@pytest.mark.parametrize(
    "text",
    [
        "Is it done yet?",
        'He asked "are the tests passing" and I said "all tests pass".',
        "I will tell you when it's done.",
        "Make sure tests pass before merging.",
        "The doc is complete enough to start.",
        "Not merged yet.",
        "> all tests pass",
    ],
)
def test_plan_questions_quotes_and_negations_are_not_claims(
    text, tmp_path, monkeypatch, capsys
):
    assert (
        _run_gate(tmp_path, monkeypatch, capsys, [["operator"], ["text", text]]) == ""
    )


def test_second_stop_stays_advisory(tmp_path, monkeypatch, capsys):
    out = _run_gate(
        tmp_path,
        monkeypatch,
        capsys,
        [["operator"], ["text", "All tests pass."]],
        stop_hook_active=True,
    )
    assert out == ""


def test_operator_message_with_no_origin_field_is_detected_by_prefix():
    plain = {"type": "user", "content": [{"type": "text", "text": "please run it"}]}
    notif = {
        "type": "user",
        "content": [{"type": "text", "text": "<task-notification>"}],
    }
    assert grove_hook._is_operator_message(plain)
    assert not grove_hook._is_operator_message(notif)
