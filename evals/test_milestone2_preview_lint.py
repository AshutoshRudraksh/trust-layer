"""Milestone 2d: deterministic lint on exact-text previews before approval.

Tests for the optional preview lint that catches unfilled placeholders,
typographic dashes, and empty recipients.
"""
from __future__ import annotations

import pytest

from gate.approval_gate import (
    ActionProposal,
    ApprovalGate,
    PreviewLintError,
    lint_exact_preview,
)


def _proposal(**kwargs: object) -> ActionProposal:
    fields = dict(
        owner="pipeline",
        action_type="send_email",
        target="user@example.com",
        payload={"subject": "Test", "body": "Content"},
        instruction_id="instr_1",
        intent="execute",
        after_text="Content",
    )
    fields.update(kwargs)
    return ActionProposal(**fields)  # type: ignore[arg-type]


def test_lint_exact_preview_function_returns_empty_list_for_clean_text() -> None:
    """The lint_exact_preview function returns empty list when no issues found."""
    clean = "Owner: pipeline\nAction: send_email\nTarget: user@example.com\nBody:\nHello world"
    assert lint_exact_preview(clean) == []


def test_lint_detects_mustache_placeholder() -> None:
    """Lint detects unfilled {{variable}} placeholders."""
    text = "Owner: pipeline\nBody:\nHello {{username}}, welcome!"
    issues = lint_exact_preview(text)
    assert any("Mustache" in issue for issue in issues)
    assert any("{{username}}" in issue for issue in issues)


def test_lint_detects_brace_placeholder() -> None:
    """Lint detects unfilled {VARIABLE} placeholders."""
    text = "Owner: pipeline\nBody:\nHello {USER_NAME}, welcome!"
    issues = lint_exact_preview(text)
    assert any("brace" in issue for issue in issues)
    assert any("{USER_NAME}" in issue for issue in issues)


def test_lint_detects_bracket_placeholder() -> None:
    """Lint detects unfilled [PLACEHOLDER] markers."""
    text = "Owner: pipeline\nBody:\nSee [ATTACHMENT] for details."
    issues = lint_exact_preview(text)
    assert any("bracket" in issue for issue in issues)
    assert any("[ATTACHMENT]" in issue for issue in issues)


def test_lint_detects_em_dash() -> None:
    """Lint detects em dashes (U+2014) that should be ASCII hyphens."""
    text = "Owner: pipeline\nBody:\nThe result\u2014positive\u2014was confirmed."
    issues = lint_exact_preview(text)
    assert any("em dash" in issue for issue in issues)


def test_lint_detects_en_dash() -> None:
    """Lint detects en dashes (U+2013)."""
    text = "Owner: pipeline\nBody:\nThe range 10\u201320 is acceptable."
    issues = lint_exact_preview(text)
    assert any("en dash" in issue for issue in issues)


def test_lint_detects_empty_target() -> None:
    """Lint detects empty or whitespace-only target field."""
    text = "Owner: pipeline\nAction: send_email\nTarget:   \nBody:\nHello"
    issues = lint_exact_preview(text)
    assert any("empty" in issue.lower() and "target" in issue.lower() for issue in issues)


def test_lint_allows_normal_punctuation() -> None:
    """Lint passes normal ASCII hyphens, brackets in prose, and braces in URLs."""
    text = """Owner: pipeline
Action: send_email
Target: user@example.com
Body:
Check out https://example.com/api/{version}/docs for the 2024-2025 schedule.
See [1] for reference. Use the mid-sentence hyphen freely."""
    issues = lint_exact_preview(text)
    assert issues == []


def test_gate_with_lint_disabled_allows_all_proposals() -> None:
    """ApprovalGate with enable_preview_lint=False accepts proposals regardless of lint issues."""
    gate = ApprovalGate(enable_preview_lint=False)
    record = gate.propose(
        _proposal(
            payload={"subject": "Test", "body": "Hello {{user}}, welcome!"},
            after_text="Hello {{user}}, welcome!",
        )
    )
    assert record.approval_id is not None


def test_gate_with_lint_enabled_rejects_proposals_with_placeholders() -> None:
    """ApprovalGate with enable_preview_lint=True rejects proposals with unfilled placeholders."""
    gate = ApprovalGate(enable_preview_lint=True)
    with pytest.raises(PreviewLintError) as exc_info:
        gate.propose(
            _proposal(
                payload={"subject": "Test", "body": "Hello {{user}}, welcome!"},
                after_text="Hello {{user}}, welcome!",
            )
        )
    assert "Mustache" in str(exc_info.value)


def test_gate_with_lint_enabled_rejects_proposals_with_typographic_dashes() -> None:
    """ApprovalGate with enable_preview_lint=True rejects proposals with em dashes."""
    gate = ApprovalGate(enable_preview_lint=True)
    with pytest.raises(PreviewLintError) as exc_info:
        gate.propose(
            _proposal(
                payload={"subject": "Test", "body": "Result\u2014positive"},
                after_text="Result\u2014positive",
            )
        )
    assert "em dash" in str(exc_info.value)


def test_gate_with_lint_enabled_accepts_clean_proposals() -> None:
    """ApprovalGate with enable_preview_lint=True accepts proposals with no lint issues."""
    gate = ApprovalGate(enable_preview_lint=True)
    record = gate.propose(_proposal())
    assert record.approval_id is not None


def test_lint_failure_recorded_in_audit_log() -> None:
    """Lint failures are recorded in the audit log before raising."""
    gate = ApprovalGate(enable_preview_lint=True)
    with pytest.raises(PreviewLintError):
        gate.propose(
            _proposal(
                payload={"subject": "Test", "body": "Hello {{name}}!"},
                after_text="Hello {{name}}!",
            )
        )
    
    audit_log = gate.list_audit_log()
    lint_events = [e for e in audit_log if e.event_type == "preview_lint_failed"]
    assert len(lint_events) == 1
    assert "issues" in lint_events[0].details
    assert len(lint_events[0].details["issues"]) > 0


def test_multiple_lint_issues_reported_together() -> None:
    """When multiple lint issues exist, all are reported in one error."""
    gate = ApprovalGate(enable_preview_lint=True)
    with pytest.raises(PreviewLintError) as exc_info:
        gate.propose(
            _proposal(
                payload={"subject": "Test", "body": "Hello {{user}}\u2014welcome to [SITE]!"},
                after_text="Hello {{user}}\u2014welcome to [SITE]!",
            )
        )
    error_msg = str(exc_info.value)
    assert "Mustache" in error_msg
    assert "em dash" in error_msg
    assert "bracket" in error_msg
