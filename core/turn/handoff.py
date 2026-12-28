"""Handoff/continuation document templates for worker continuation and fork fallback."""

from __future__ import annotations

from typing import Any

from core.media.text_extract import message_text

HANDOFF_TEMPLATE = """CRITICAL: This is a text-only summarization task. Do NOT call any tools (no bash, read, grep, glob, or any other tool); your entire reply must be the handoff document body itself. Tool calls will be rejected and will waste your only turn.

Compress the conversation above into a handoff document for a new agent to take over and continue the task.
Output only the structured content; do not include the original conversation or any extra explanation.
Use short bullet items for each section; write "None" if a section has no content.
Keep every `## ` section heading exactly as written below — do not translate, renumber, or rename them. The body text may be in whatever language fits the material.

## Original User Requests
(The user's initial and subsequent requests in chronological order; preserve the user's own words where possible — do not write only a paraphrase.)

## Current Goal
(The main requirements and expected outcome of the original task.)

## Success Criteria
(What counts as done.)

## Explicit User Requirements / Preferences
(Constraints, style preferences, prohibitions, etc.)

## Confirmed Context
(Verified facts, key information, and locations of existing artifacts.)

## Completed Work
(Key actions completed and their conclusions.)

## Current Status
(Where work has progressed and where it is blocked.)

## Verification Status
- Verified: (commands/tests actually run and their results)
- Unverified: (checks planned but not yet executed)

## Relevant Files / Directories / Tools
(Paths and their purpose.)

## Decisions Made
(Choices made and the reasoning that still matters.)

## Failed Attempts to Avoid Repeating
(Approaches that failed; keep the new agent from repeating them.)

## Open Questions
(Unresolved questions or disagreements.)

## Next-Phase Tasks (Execute Immediately)
{next_steps}

## Reason for Handoff
{reason}

Reminder: do NOT call any tools — start directly with the first `## ` heading and output the complete handoff document.
"""


def build_handoff_document(next_steps: str, reason: str = "") -> str:
    """Fill the handoff template with replace (user text may contain braces)."""
    doc = HANDOFF_TEMPLATE.replace("{next_steps}", (next_steps or "None").strip())
    return doc.replace("{reason}", (reason or "None").strip())


def user_input_text(user_input: Any) -> str:
    """Extract plain text from a string or multimodal block list."""
    if not isinstance(user_input, (str, list)):
        return ""
    return message_text(user_input)




