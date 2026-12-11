"""Context guard for one LLM call (spec §4.10): token estimates, trimming,
and tool-result capping. Split out of agent.py to keep it under 400 lines."""
from __future__ import annotations

# --- Context guard (§4.10) ---------------------------------------------------
# Cheap, dependency-free token estimate (spec §12 forbids a tokenizer dep): ~4
# chars/token, rounded up so the guard errs toward keeping headroom.
_CHARS_PER_TOKEN = 4
_MSG_OVERHEAD_TOKENS = 4  # per-message role/formatting overhead
# Tokens reserved for the model's own output when `max_tokens` isn't configured.
_DEFAULT_OUTPUT_RESERVE = 4096
# Never let the fitted input budget collapse below this (keeps the guard sane if
# context_window is misconfigured tiny).
_MIN_INPUT_BUDGET = 2048
def estimate_tokens(text: str) -> int:
    """Rough token count for a string (ceil of chars / 4)."""
    if not text:
        return 0
    return (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN


def message_tokens(msg: dict) -> int:
    """Rough token count for one OAI message dict (content + tool_calls)."""
    total = _MSG_OVERHEAD_TOKENS
    content = msg.get("content")
    if isinstance(content, str):
        total += estimate_tokens(content)
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function", {}) or {}
        total += estimate_tokens(fn.get("name", "")) + estimate_tokens(fn.get("arguments") or "")
    return total


def fit_context(messages: list[dict], budget: int) -> list[dict]:
    """Trim `messages` to ~`budget` estimated input tokens for one LLM call.

    Invariants: messages[0] (the system prompt) is ALWAYS kept — the guard drops
    from the oldest non-system messages and keeps the most recent ones, so the
    system prompt and its RULES block can never be squeezed out on our side. The
    returned suffix never begins with an orphan `tool` message (a tool result
    whose assistant `tool_calls` turn was trimmed), which would violate the OAI
    contract. At least the most recent message is always kept, even if the two of
    them exceed `budget` (nothing safe to drop).
    """
    if len(messages) <= 1:
        return list(messages)
    system = messages[0]
    rest = messages[1:]
    used = message_tokens(system)
    kept_rev: list[dict] = []
    for m in reversed(rest):
        t = message_tokens(m)
        if kept_rev and used + t > budget:
            break
        used += t
        kept_rev.append(m)
    kept = list(reversed(kept_rev))
    # Drop leading orphan tool results (their assistant turn was trimmed away).
    while kept and kept[0].get("role") == "tool":
        kept.pop(0)
    return [system] + kept


def sanitize_tool_name(name: str) -> str:
    """Recover a tool name from a malformed function-call name.

    Some providers leak their own control tokens into the `name` field. The
    live trace has one call arriving as
    `get_home_state>\n<|DSML|>parameter name="attributes"...`, which resolved to
    no tool and cost the cycle. Truncating at the first character that cannot
    appear in a tool name recovers the intended call.
    """
    out = []
    for ch in (name or ""):
        if ch.isalnum() or ch == "_":
            out.append(ch)
        else:
            break
    return "".join(out)


def _cap_content(text: str, char_cap: int) -> str:
    """Truncate a tool result so a single dump can't dominate the context."""
    if char_cap <= 0 or len(text) <= char_cap:
        return text
    return text[:char_cap] + f"\n…[truncated: {len(text) - char_cap} chars omitted]"
