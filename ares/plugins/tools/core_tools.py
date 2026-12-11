from __future__ import annotations

import time

from ares.core.prompt import is_ignore
from ares.core.tasks.store import check_schedule
from ares.core.tool import BaseTool, ToolContext, ToolResult
from ares.core.utils.logging import get_logger

log = get_logger(__name__)


# --- Duplicate-task guard ---------------------------------------------------
# 5 of the 21 tasks in the live store are duplicate pairs created minutes apart
# ("Call Raka on Phone" twice, "Turn on cooling to 21C at 3pm" twice, ...): the
# model creates a task, loses track of the confirmation, and creates it again.
# Two reminders then fire for one intention. Exact title matching catches only
# one of the five pairs, so compare token sets instead.
_SIMILARITY_THRESHOLD = 0.6


def _title_tokens(title: str) -> set[str]:
    """Lowercase alphanumeric tokens of a task title."""
    cleaned = "".join(c if c.isalnum() else " " for c in (title or "").lower())
    return {t for t in cleaned.split() if t}


def _similarity(a: str, b: str) -> float:
    """Jaccard overlap of two titles' token sets (0.0 - 1.0)."""
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _find_duplicate(existing: list, type_: str, title: str, due_at: str | None):
    """Return an open task that looks like a re-creation of this one, else None.

    Requires the same task type, and — when both carry a due time — the same
    due time, so "turn the cooling on at 3pm" today and tomorrow stay distinct.
    """
    for task in existing:
        if task.type != type_:
            continue
        if task.due_at and due_at and task.due_at != due_at:
            continue
        if _similarity(task.title, title) >= _SIMILARITY_THRESHOLD:
            return task
    return None


class Speak(BaseTool):
    """Speak to the user via the active channel."""

    name = "speak"
    description = "Send a message to the user through their active channel (chat, voice, etc)."
    keywords = ()
    parameters = {
        "type": "object",
        "properties": {
            "message": {"type": "string"}
        },
        "required": ["message"]
    }
    core = True

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        """Deliver a message to the user."""
        message = kwargs["message"]
        # The IGNORE sentinel is a control token for the agent loop, not speech.
        # The trace caught it being spoken 3 times, once on a live call.
        if is_ignore(message):
            return ToolResult(
                ok=False,
                content=(
                    "IGNORE is the control word for 'this event needs no action' "
                    "— it is never spoken. To ignore the event, make no tool call "
                    "and reply with IGNORE as your final answer. To say something, "
                    "call speak with the actual words."
                ),
            )
        await ctx.router.speak(ctx.user_id, message)
        return ToolResult(ok=True, content="Delivered.")


class Announce(BaseTool):
    """Say something out loud in the house, when ARES judges it worth it."""

    name = "announce"
    description = (
        "Say a message OUT LOUD on the speakers in the house, for everyone in the "
        "room to hear. `speak` never does this: it replies on the person's own "
        "channel (chat, call, or their phone). Use announce only when hearing it "
        "aloud now is worth interrupting the room for — something time-critical "
        "while they are home, or a request to say it out loud. Never for routine "
        "status, progress, or anything at night unless it is urgent."
    )
    keywords = ()
    parameters = {
        "type": "object",
        "properties": {
            "message": {"type": "string"}
        },
        "required": ["message"]
    }
    core = True

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        """Play the message on every house announcer if someone is home."""
        message = kwargs["message"]
        if is_ignore(message):
            return ToolResult(ok=False, content="IGNORE is a control word, never spoken.")
        announcers = ctx.services.get("announcers") or []
        if not announcers:
            return ToolResult(ok=False, content="No house speaker is set up. Use speak instead.")
        presence = ctx.services.get("presence")
        if presence is not None and not await presence():
            return ToolResult(
                ok=False,
                content="No one is home, so nothing was played. Use speak or send_notification.",
            )
        played = 0
        for announce in announcers:
            try:
                played += bool(await announce(message))
            except Exception:
                log.exception("announce: an announcer failed")
        if not played:
            return ToolResult(ok=False, content="The speaker did not play it. Use speak instead.")
        return ToolResult(ok=True, content="Announced out loud in the house.")


class SendNotification(BaseTool):
    """Send a notification to the user."""

    name = "send_notification"
    description = "Send a notification message to the user (often asynchronous, outside the current conversation)."
    keywords = ()
    parameters = {
        "type": "object",
        "properties": {
            "message": {"type": "string"}
        },
        "required": ["message"]
    }
    core = True

    # Oct 9: a watch pushed the same "booking page is down" text 20 times in
    # two hours. A near-repeat within the hour is refused, not sent.
    REPEAT_WINDOW_S = 3600.0

    def __init__(self) -> None:
        self._sent: dict[str, list[tuple[float, str]]] = {}

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        """Send a notification to the user."""
        message = kwargs["message"]
        now = time.monotonic()
        recent = [(t, m) for t, m in self._sent.get(ctx.user_id, [])
                  if now - t < self.REPEAT_WINDOW_S]
        for t, earlier in recent:
            if _similarity(earlier, message) >= _SIMILARITY_THRESHOLD:
                return ToolResult(
                    ok=False,
                    content=(
                        f"Not sent: you sent nearly the same notification "
                        f"{int((now - t) // 60)} min ago: '{earlier}'. Notify again "
                        f"only when something has changed."
                    ),
                )
        await ctx.router.notify(ctx.user_id, message)
        self._sent[ctx.user_id] = recent + [(now, message)]
        return ToolResult(ok=True, content="Sent.")


class SearchTools(BaseTool):
    """Search for available tools by keyword."""

    name = "search_tools"
    description = "Search for tools by name or keyword to extend your capabilities."
    keywords = ()
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"}
        },
        "required": ["query"]
    }
    core = True

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        """Search for tools matching the query."""
        query = kwargs["query"]
        matches = ctx.registry.search(query)
        if matches:
            content = "\n".join(f"{t.name} — {t.description}" for t in matches)
        else:
            content = "No tools matched. Try different words."
        return ToolResult(ok=True, content=content)


class GetActiveTasks(BaseTool):
    """List the user's open tasks."""

    name = "get_active_tasks"
    description = "Retrieve the user's currently open tasks with their ids, types, titles, and due dates."
    keywords = ()
    parameters = {
        "type": "object",
        "properties": {}
    }
    core = True

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        """Get open tasks for the user."""
        tasks = await ctx.tasks.list_open(ctx.user_id)
        if tasks:
            lines = []
            for t in tasks:
                line = f"[{t.type}] {t.title} (id={t.id}, due={t.due_at})"
                lines.append(line)
            content = "\n".join(lines)
        else:
            content = "No open tasks."
        return ToolResult(ok=True, content=content)


class CreateTask(BaseTool):
    """Create a new task for follow-up."""

    name = "create_task"
    description = (
        "Create a task to track something you are waiting on or need to remember. "
        "For anything time-based — a reminder, an alarm, or a 'remind me / call me at "
        "<time>' request — use type 'reminder_pending' with a due_at; it fires then."
    )
    keywords = ()
    parameters = {
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "enum": ["awaiting_response", "monitoring", "reminder_pending", "multi_step", "deferred"],
                "description": (
                    "Task kind. 'reminder_pending' = fires at due_at (use for any "
                    "time-based reminder/alarm/scheduled call). 'awaiting_response' = "
                    "waiting on a person. 'monitoring' = watching a condition. "
                    "'multi_step' = an ongoing multi-step job. 'deferred' = do later."
                ),
            },
            "title": {"type": "string", "description": "Short summary of the task."},
            "detail": {
                "type": "string",
                "description": (
                    "What to do when it fires, including how to reach the person if "
                    "relevant, e.g. 'call the user to remind them to head home'."
                ),
            },
            "due_at": {
                "type": "string",
                "description": (
                    "Absolute due time as an ISO-8601 UTC timestamp, e.g. "
                    "'2026-07-14T10:30:00Z'. REQUIRED for 'reminder_pending' — without it "
                    "the reminder never fires. Convert the person's local time to UTC "
                    "using the 'UTC now' value shown in your context."
                ),
            },
            "trigger": {
                "type": "string",
                "description": (
                    "For condition-based tasks (monitoring/awaiting_response): a short "
                    "description of the event that resolves it. Omit for plain reminders."
                ),
            },
            "check_every_minutes": {
                "type": "integer",
                "description": (
                    "Re-check this task on a timer, every N minutes (minimum 5). "
                    "REQUIRED if you intend to watch something on your own — without "
                    "it a monitoring task is only a passive note you happen to "
                    "reconsider when some unrelated event wakes you, which may be "
                    "hours or never. Set it whenever you tell someone you will keep "
                    "checking. Combine with due_at to stop checking at a given time. "
                    "Ignored for reminder_pending, which fires once at due_at."
                ),
            },
            "force": {
                "type": "boolean",
                "description": (
                    "Create even if a similar open task already exists. Only set "
                    "this when you have checked the existing task and genuinely "
                    "need a second one."
                ),
            },
        },
        "required": ["type", "title"]
    }
    core = True

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        """Create a new task."""
        due_at = kwargs.get("due_at")
        # A reminder with no due time silently never fires — reject it so the model
        # gets immediate feedback and retries with a computed UTC timestamp.
        if kwargs["type"] == "reminder_pending" and not due_at:
            return ToolResult(
                ok=False,
                content=(
                    "reminder_pending requires due_at (ISO-8601 UTC, e.g. "
                    "2026-07-14T10:30:00Z). Compute it from the 'UTC now' in your "
                    "context and call create_task again."
                ),
            )
        # Re-creating a task the model already opened means two reminders fire
        # for one intention. Point it at the existing task instead.
        if not kwargs.get("force"):
            existing = await ctx.tasks.list_open(ctx.user_id)
            dup = _find_duplicate(existing, kwargs["type"], kwargs["title"], due_at)
            if dup is not None:
                return ToolResult(
                    ok=False,
                    content=(
                        f"An open {dup.type} task already covers this: "
                        f"'{dup.title}' (id={dup.id}, due={dup.due_at}). Use it, "
                        f"update it with update_task, or pass force=true if you "
                        f"really need a second one."
                    ),
                )

        # A reminder fires once at due_at; a recurring check would double up.
        interval_min = kwargs.get("check_every_minutes")
        schedule = {}
        if interval_min and kwargs["type"] != "reminder_pending":
            schedule = check_schedule(int(interval_min) * 60)

        task = await ctx.tasks.create(
            ctx.user_id,
            type=kwargs["type"],
            title=kwargs["title"],
            detail=kwargs.get("detail", ""),
            due_at=due_at,
            trigger=kwargs.get("trigger"),
            data=schedule or None,
        )
        when = f" (due {due_at})" if due_at else ""
        if schedule:
            every = schedule["check_interval_s"] // 60
            until = f", stopping at {due_at}" if due_at else ""
            return ToolResult(
                ok=True,
                content=(
                    f"Task {task.id} created; I will re-check it every {every} "
                    f"minutes{until}."
                ),
            )
        note = ""
        if kwargs["type"] == "monitoring":
            note = (
                " NOTE: no timer set — this is a passive note, not an active watch. "
                "Do not tell anyone you will keep checking. Pass check_every_minutes "
                "if you meant to watch it."
            )
        return ToolResult(ok=True, content=f"Task {task.id} created{when}.{note}")


class CloseTask(BaseTool):
    """Close a task that is no longer needed."""

    name = "close_task"
    description = "Mark a task as complete or resolved."
    keywords = ()
    parameters = {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
            "resolution": {"type": "string"}
        },
        "required": ["task_id", "resolution"]
    }
    core = True

    async def run(self, ctx: ToolContext, **kwargs) -> ToolResult:
        """Close a task."""
        task = await ctx.tasks.close(kwargs["task_id"], kwargs["resolution"])
        if task is not None:
            return ToolResult(ok=True, content="Task closed.")
        else:
            return ToolResult(ok=False, content="No such open task.")


CORE_TOOLS: list[BaseTool] = [
    Speak(),
    Announce(),
    SendNotification(),
    SearchTools(),
    GetActiveTasks(),
    CreateTask(),
    CloseTask()
]
