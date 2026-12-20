"""`get_home_history`: Home Assistant's recorded state changes (spec §6.3, v1.30).

Asked "when were the thermostats last on?", ARES had only the live state and
its own notes, searched for a history tool four times, and told the operator to
open the HA history page. The recorder already keeps every change.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ares.core.tool import BaseTool, ToolContext, ToolResult
from ares.plugins.tools.home_confirm import _describe_error

MAX_HOURS = 24 * 31
MAX_LINES = 150


def _parse(value: str) -> datetime:
    moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.astimezone()  # the daemon's local zone, like the prompt clock
    return moment


def _local(stamp: str) -> str:
    try:
        return _parse(stamp).astimezone().strftime("%a %d %b %H:%M")
    except ValueError:
        return stamp


def format_history(entity_id: str, rows: list[dict]) -> list[str]:
    """One line per change, merging repeats of the same state (HA records
    attribute-only updates as rows too)."""
    out: list[str] = []
    last = None
    for row in rows:
        state = row.get("state")
        if state == last:
            continue
        last = state
        out.append(f"  {_local(str(row.get('last_changed', '')))}  {state}")
    if not out:
        return [f"{entity_id}: no recorded changes in this period"]
    return [f"{entity_id} ({len(out)} states, first line = state at the start):"] + out


class GetHomeHistory(BaseTool):
    """Read Home Assistant's recorded state history for entities."""

    name = "get_home_history"
    description = (
        "Read Home Assistant's recorded history: when an entity changed state "
        "(e.g. when a thermostat went from heat to off), for any period the "
        "recorder still holds (usually the last 10 days). Times are local. Give "
        "entity_id (or several, comma-separated) and either `start` (ISO date or "
        "time) or `hours` back from now (default 72)."
    )
    keywords = ("history", "logbook", "recorder", "when", "last", "changed", "past", "home")
    parameters = {
        "type": "object",
        "properties": {
            "entity_id": {"type": "string", "description": "e.g. 'climate.bedroom' or 'climate.bedroom,climate.living_room'"},
            "start": {"type": "string", "description": "ISO date/time to start from, e.g. '2026-12-10' (local if no zone)"},
            "end": {"type": "string", "description": "ISO date/time to stop at (default now)"},
            "hours": {"type": "number", "description": "Hours back from now when start is not given (default 72)"},
        },
        "required": ["entity_id"],
    }
    core = True  # the home is ARES's main job: always loaded (§5)

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        svc = ctx.services.get("home_assistant")
        if svc is None:
            return ToolResult(False, "Home Assistant is not configured.")
        ids = [e.strip() for e in str(kwargs["entity_id"]).split(",") if e.strip()]
        if not ids:
            return ToolResult(False, "error: give at least one entity_id")
        try:
            end = _parse(kwargs["end"]) if kwargs.get("end") else datetime.now(timezone.utc)
            if kwargs.get("start"):
                start = _parse(kwargs["start"])
            else:
                start = end - timedelta(hours=float(kwargs.get("hours") or 72))
        except (TypeError, ValueError) as e:
            return ToolResult(False, f"error: could not read the time ({e}); use ISO, e.g. 2026-12-10T08:00")
        if start >= end:
            return ToolResult(False, "error: start must be before end")
        start = max(start, end - timedelta(hours=MAX_HOURS))
        try:
            data = await svc.get_history(ids, start.isoformat(), end.isoformat())
        except Exception as e:
            return ToolResult(False, f"Home error: {_describe_error(e)}")
        by_id = {(rows[0] or {}).get("entity_id"): rows for rows in data if rows}
        lines = [f"[history {_local(start.isoformat())} → {_local(end.isoformat())}]"]
        for eid in ids:
            lines += format_history(eid, by_id.get(eid, []))
        if len(lines) > MAX_LINES:
            cut = len(lines) - MAX_LINES
            lines = lines[:1] + [f"… {cut} older lines left out; narrow the period to see them"] + lines[-(MAX_LINES - 1):]
        return ToolResult(True, "\n".join(lines))
