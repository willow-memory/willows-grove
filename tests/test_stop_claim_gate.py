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
                        "content": [
                            {
                                "type": "text",
                                "text": item[1] if len(item) > 1 else "operator words",
                            }
                        ],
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
        elif kind == "meta_resume":
            out.append(
                {
                    "type": "user",
                    "isMeta": True,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Pick up where you left off."}
                        ],
                    },
                }
            )
        elif kind == "tool_result":
            out.append(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "content": item[1] if len(item) > 1 else "",
                            }
                        ],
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


def test_tool_call_after_a_notification_or_hook_feedback_counts(
    tmp_path, monkeypatch, capsys
):
    skeleton = [
        ["operator"],
        ["task_notification"],
        ["tool_use", "Bash"],
        ["tool_result"],
        ["hook_feedback"],
        ["tool_use", "Bash"],
        ["tool_result"],
        ["text", "CI is green."],
    ]
    assert _run_gate(tmp_path, monkeypatch, capsys, skeleton) == ""


# ── F3: a stretch with no operator message is its own turn ────────────────


@pytest.mark.parametrize(
    "boundary", ["task_notification", "hook_feedback", "meta_resume"]
)
def test_tool_call_before_a_no_operator_boundary_does_not_back_a_claim(
    boundary, tmp_path, monkeypatch, capsys
):
    skeleton = [
        ["operator"],
        ["tool_use", "Bash"],
        ["tool_result"],
        [boundary],
        ["text", "CI is green."],
    ]
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    assert json.loads(out)["decision"] == "block"


def test_is_meta_alone_makes_a_boundary(tmp_path, monkeypatch, capsys):
    # no origin, no compaction text, no notification prefix: only `isMeta` says
    # this is the harness and not the operator.
    skeleton = [
        ["operator"],
        ["tool_use", "Bash"],
        ["tool_result"],
        ["meta_resume"],
        ["text", "Everything passes now."],
    ]
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    assert json.loads(out)["decision"] == "block"


def test_compaction_summary_is_a_boundary_and_not_an_operator_message(
    tmp_path, monkeypatch, capsys
):
    summary = {
        "type": "user",
        "message": {
            "role": "user",
            "content": "This session is being continued from a previous conversation",
        },
    }
    # even when it carries a human origin, a compaction summary is not the operator
    flagged = {**summary, "origin": {"kind": "human"}}
    assert not grove_hook._is_operator_message(summary)
    assert not grove_hook._is_operator_message(flagged)
    assert grove_hook._is_turn_boundary(summary)
    assert grove_hook._is_turn_boundary(flagged)


def test_a_tools_own_attachment_is_not_a_boundary():
    skill = {
        "type": "user",
        "isMeta": True,
        "sourceToolUseID": "toolu_x",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": "skill body"}],
        },
    }
    assert not grove_hook._is_turn_boundary(skill)


def _entries_fixtures() -> list[Path]:
    return sorted((FIXTURES.parent / "stop_gate_wake").glob("*.json"))


def test_wake_fixtures_exist_and_stay_small():
    paths = _entries_fixtures()
    assert len(paths) >= 2
    for p in paths:
        assert p.stat().st_size < 2048, f"{p.name} is over 2 KB"


@pytest.mark.parametrize("path", _entries_fixtures(), ids=lambda p: p.stem)
def test_wake_fixtures_block_a_borrowed_claim(path, tmp_path, monkeypatch, capsys):
    fx = json.loads(path.read_text(encoding="utf-8"))
    assert fx["expect"] == "block"
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "".join(json.dumps(e) + "\n" for e in fx["entries"]), encoding="utf-8"
    )
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"transcript_path": str(transcript)}))
    )
    assert grove_hook.gate() == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "block"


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


# ── F1/F2: Loki's probes (612526C4) ──────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "CI: green",
        "Everything passes now",
        "All tests pass, right?",
        "Merged — want the PR link?",
        "**Done.**",
        "## Done",
        "Done ✅",
        "Verified by rerunning the suite.",
        "I can confirm all tests pass.",
        "No regressions and all tests pass.",
    ],
)
def test_loki_probe_blocks_with_no_tool_call(text, tmp_path, monkeypatch, capsys):
    out = _run_gate(tmp_path, monkeypatch, capsys, [["operator"], ["text", text]])
    assert json.loads(out)["decision"] == "block"


@pytest.mark.parametrize(
    "text",
    [
        "Is everything passing?",
        "Did all tests pass, or did it fail?",
        "Everything should pass once it lands.",
        "Not everything passes yet.",
        "CI: pending",
        "No tests pass yet and I have not run them.",
        "If all tests pass, should I merge?",
    ],
)
def test_narrowed_exclusions_still_let_non_claims_through(
    text, tmp_path, monkeypatch, capsys
):
    assert (
        _run_gate(tmp_path, monkeypatch, capsys, [["operator"], ["text", text]]) == ""
    )


# ── Loki 36745807: the structural forms of a claim ────────────────────────


def _blocks(text, tmp_path, monkeypatch, capsys, skeleton=None) -> bool:
    skeleton = skeleton or [["operator"], ["text", text]]
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    return bool(out) and json.loads(out)["decision"] == "block"


@pytest.mark.parametrize(
    "text",
    [
        # subject + colon/dash + pass word (was CI-only)
        "tests: passing",
        "Tests: green",
        "build - green",
        "Build — passed",
        "pytest: passed",
        "Suite: passing",
        "Lint: clean",
        "checks: green",
        # missing subjects
        "CI passed.",
        "All checks passed.",
        "Build is green.",
        "The fix works.",
        "The suite passes.",
        "Pytest is green.",
        "Lint is clean.",
    ],
)
def test_subject_with_pass_word_blocks(text, tmp_path, monkeypatch, capsys):
    assert _blocks(text, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize(
    "text",
    [
        "Committed.",
        "Fixed and pushed.",
        "Shipped.",
        "Landed.",
        "Merged.",
        "Fixed.",
        "It landed.",
        "I fixed it.",
        "The bug is fixed.",
        "Tests pass and committed.",
    ],
)
def test_finished_verb_as_a_statement_blocks(text, tmp_path, monkeypatch, capsys):
    assert _blocks(text, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize(
    "text",
    [
        # reason: "Done with X" is a finished claim (moved off the non-claim list)
        "Done with the cleanup first.",
        "I'm done with the cleanup.",
        # reason: "Verified by X" is a claim unless the operator said it this turn
        "Verified by Sean.",
        "Verified by CI.",
        "Verified by the operator.",
    ],
)
def test_moved_non_claims_are_claims_now(text, tmp_path, monkeypatch, capsys):
    assert _blocks(text, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize(
    "text",
    [
        "I ran the suite. It passes.",
        "I ran everything. They pass.",
        "I ran it. All of it passes.",
        "Ran the checks. It's green.",
        "Looked at the output. Everything works.",
    ],
)
def test_split_sentence_pronoun_claim_blocks(text, tmp_path, monkeypatch, capsys):
    assert _blocks(text, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize(
    "text",
    [
        "Once it's committed I will tell you.",
        "Is it committed?",
        "Make sure it's fixed first.",
        "Before it's shipped, check the config.",
        "Once I'm done with the cleanup, I will stop.",
        "Fixed width columns are used here.",
        "Build clean images from the base.",
        "It works by hashing the key.",
        "They pass the baton at the end.",
        "When the fix works, tell me.",
        "Has the build passed?",
        "If CI passed, merge.",
        "Does it pass? I have not run it.",
    ],
)
def test_plan_words_and_questions_around_the_new_forms_do_not_block(
    text, tmp_path, monkeypatch, capsys
):
    assert not _blocks(text, tmp_path, monkeypatch, capsys)


def test_verified_by_the_operator_passes_only_on_the_operators_own_word(
    tmp_path, monkeypatch, capsys
):
    said = [["operator", "I verified it myself, go on"], ["text", "Verified by Sean."]]
    assert not _blocks("", tmp_path, monkeypatch, capsys, said)
    # the operator's message in this turn does not say it
    silent = [["operator", "go on"], ["text", "Verified by Sean."]]
    assert _blocks("", tmp_path, monkeypatch, capsys, silent)
    # CI is not the operator, whatever the operator said
    ci = [["operator", "I verified it myself"], ["text", "Verified by CI."]]
    assert _blocks("", tmp_path, monkeypatch, capsys, ci)
    # the operator's word belongs to an earlier turn once a wake starts a new one
    woke = [
        ["operator", "I verified it myself"],
        ["hook_feedback"],
        ["text", "Verified by Sean."],
    ]
    assert _blocks("", tmp_path, monkeypatch, capsys, woke)


@pytest.mark.xfail(
    strict=True,
    reason="known limit: paraphrase; layer 5 checks claims against the record",
)
@pytest.mark.parametrize(
    "text",
    ["Looks green to me.", "You'll be glad to hear tests pass."],
)
def test_paraphrase_is_a_known_limit(text, tmp_path, monkeypatch, capsys):
    assert _blocks(text, tmp_path, monkeypatch, capsys)


# ── citations: an id counts only when the record holds it ─────────────────


def _cite_skeleton(result_text: str, claim: str) -> list[list[str]]:
    return [
        ["operator"],
        ["tool_use", "Bash"],
        ["tool_result", result_text],
        ["text", "Ran it."],
        ["operator"],
        ["text", claim],
    ]


@pytest.mark.parametrize(
    "result_text, claim",
    [
        ("task CZE3V9ZS completed", "All tests pass (Kart task CZE3V9ZS)."),
        ("[419fb8d1] fix(hooks): the gate", "Merged as 419fb8d."),
        ("opened pull/103 on origin", "Merged, PR #103."),
        ("dispatch_id 08BA7DD9 accepted", "Verified, dispatch 08BA7DD9."),
    ],
)
def test_a_cited_id_found_in_an_earlier_tool_result_passes(
    result_text, claim, tmp_path, monkeypatch, capsys
):
    skeleton = _cite_skeleton(result_text, claim)
    assert _run_gate(tmp_path, monkeypatch, capsys, skeleton) == ""


@pytest.mark.parametrize(
    "claim",
    [
        "All tests pass (Kart task QX7M2K9P).",
        "Merged as 9f3c2e1.",
        "Merged, PR #999.",
        "Verified, dispatch 77AB12CD.",
        "All tests pass (CZE3V9ZS and QX7M2K9P).",
    ],
)
def test_an_invented_id_blocks(claim, tmp_path, monkeypatch, capsys):
    skeleton = _cite_skeleton(
        "task CZE3V9ZS completed; commit 419fb8d1; pull/103", claim
    )
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    assert json.loads(out)["decision"] == "block"


def test_an_id_only_in_the_models_own_prose_blocks(tmp_path, monkeypatch, capsys):
    skeleton = [
        ["operator"],
        ["text", "Kart task QX7M2K9P finished."],
        ["operator"],
        ["text", "All tests pass (Kart task QX7M2K9P)."],
    ]
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    assert json.loads(out)["decision"] == "block"


@pytest.mark.parametrize(
    "result_text, claim",
    [
        ("commit 79bff83 on the branch", "All tests pass (`79bff83`)."),
        ("see #5 on origin", "Merged, PR #5."),
        ("opened pull/103 on origin", "Merged, pull/103."),
        ("done: #103", "Merged, pull/103."),
        ("sha 419fb8d1e3c2a0b9f8d7c6b5a4938271605f4e3d", "Merged as 419fb8d."),
        ("sha 419fb8d", "Merged as 419fb8d1e3c2."),
    ],
)
def test_exact_citation_forms_pass(result_text, claim, tmp_path, monkeypatch, capsys):
    skeleton = _cite_skeleton(result_text, claim)
    assert _run_gate(tmp_path, monkeypatch, capsys, skeleton) == ""


@pytest.mark.parametrize(
    "result_text, claim",
    [
        # #N inside a hex colour, or a longer number, is not PR #N
        ("color: #5a5a5a;", "Merged, PR #5."),
        ("issue #50 and pull/50", "Merged, PR #5."),
        ("see pull/50", "Merged, pull/5."),
        # a 7-hex run inside a UUID is not a commit
        ("id 123e4567-e89b-12d3-a456-426614174000", "Merged as 123e4567."),
        ("id 0f1e2d3c-4b5a-6978-8a9b-c1d2e3f4a5b6", "Merged as c1d2e3f4a5b6."),
        # an invented id inside inline code still blocks
        ("commit 79bff83 on the branch", "All tests pass (`9f3c2e1`)."),
    ],
)
def test_inexact_citation_forms_block(
    result_text, claim, tmp_path, monkeypatch, capsys
):
    skeleton = _cite_skeleton(result_text, claim)
    out = _run_gate(tmp_path, monkeypatch, capsys, skeleton)
    assert json.loads(out)["decision"] == "block"


def test_ordinary_words_and_dates_are_not_receipt_ids():
    assert grove_hook._cited_ids("VERIFIED and COMPLETE on 20261002") == []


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
