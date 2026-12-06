"""The marks around the per-turn context that routes/chat.py puts in the newest user turn.

The chat route opens the newest user turn with Friday's retrieved context (clock, memories, wiki
matches, continuity, pinned situation) between these two marks (routes/chat.turn_context_block).
Code that must judge only the owner's own words (services/kg_fastpath) leaves that block out.
"""
from __future__ import annotations

TURN_CONTEXT_OPEN = "[CONTEXT FOR THIS TURN — retrieved by Friday, not written by the user]"
TURN_CONTEXT_CLOSE = "[END OF CONTEXT]"


def without_turn_context(text: str) -> str:
    """`text` with a leading per-turn context block removed. Only a block that opens the text and is
    closed counts; anything else (a mark the owner typed, a block cut short) is returned unchanged."""
    s = str(text or "")
    head = s.lstrip()
    if not head.startswith(TURN_CONTEXT_OPEN):
        return s
    end = head.find(TURN_CONTEXT_CLOSE)
    if end < 0:
        return s
    return head[end + len(TURN_CONTEXT_CLOSE):].strip()
