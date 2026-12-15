"""The Agent — event handling cycle per spec §4.10."""
from __future__ import annotations

import json
import time
import typing
from datetime import datetime

if typing.TYPE_CHECKING:
    from ares.core.memory.base import BaseMemory
    from ares.core.tasks.store import TaskStore

from ares.core.context import (  # noqa: F401  (re-exported for tests)
    _CHARS_PER_TOKEN, _DEFAULT_OUTPUT_RESERVE, _MIN_INPUT_BUDGET, _cap_content, estimate_tokens,
    fit_context, message_tokens, sanitize_tool_name,
)
from ares.core.event import Event
from ares.core.llm.client import LLMClient, LLMCreditError
from ares.core.prompt import (
    NON_READING_TOOLS, PROGRESS_NUDGE, READ_FIRST_NOTE, RULES_REMINDER, WRAP_UP_NOTE,
    build_system_prompt, is_ignore, with_tool_record,
)
from ares.core.router import ResponseRouter
from ares.core.session import SessionManager
from ares.core.tool import ToolContext, ToolRegistry, ToolResult, run_tool
from ares.core.trace import NullTracer, Tracer
from ares.core.utils.logging import get_logger
from ares.core.utils.text import unspoken_final

log = get_logger(__name__)

USER_INITIATED_TYPES = {
    "speech",
    "sip_message",
    "cli_input",
    "call_speech",
    "web_message",
}

# Reinject the RULES reminder every N tool iterations during a long loop.
_REMINDER_EVERY = 20
# Nudge for a progress update after this many tool rounds in a row without `speak`.
_UPDATE_EVERY = 4
# Stop tool use and report after this long; the dispatcher abandons a turn at
# 900 s, and this leaves one slow round plus the final answer to fit before it.
TURN_WRAP_UP_S = 720.0
# Out of LLM credit, every event fails; push the operator at most this often.
CREDIT_ALERT_EVERY_S = 6 * 3600
CREDIT_ALERT = ("ARES is out of LLM credit and cannot answer anything until the "
                "OpenRouter balance is topped up.")



class Agent:
    """Coordinates LLM calls, tool execution, and reply delivery for one event."""

    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        sessions: SessionManager,
        tasks: TaskStore,
        memory: BaseMemory,
        router: ResponseRouter,
        services: dict[str, object],
        persona: str,
        max_tool_iterations: int = 10,
        context_window: int = 128000,
        max_output_tokens: int | None = None,
        tracer: Tracer | None = None,
        turn_wrap_up_s: float = TURN_WRAP_UP_S,
    ) -> None:
        """Store collaborators needed to process events."""
        self.llm = llm
        self.registry = registry
        self.sessions = sessions
        self.tasks = tasks
        self.memory = memory
        self.router = router
        self.services = services
        self.persona = persona
        self.max_tool_iterations = max_tool_iterations
        self.context_window = context_window
        # Reserve room for the model's reply out of the window (§4.10).
        self._output_reserve = max_output_tokens or _DEFAULT_OUTPUT_RESERVE
        # Cap any single tool result at ~1/8 of the window so one dump can't
        # crowd out everything else before fit_context even runs.
        self._tool_result_char_cap = max(8000, (context_window // 8) * _CHARS_PER_TOKEN)
        self.tracer = tracer or NullTracer()
        self.turn_wrap_up_s = turn_wrap_up_s
        self._credit_alert_at: float | None = None

    def _input_budget(self, tools: list[dict] | None) -> int:
        """Estimated input-token budget for one call, after reserving output and
        the tool-schema tokens (which also count against the window)."""
        budget = self.context_window - self._output_reserve
        if tools:
            budget -= estimate_tokens(json.dumps(tools))
        return max(budget, _MIN_INPUT_BUDGET)

    async def _flush_held(self, user_id: str, held: list[str], spoken_texts: list[str]) -> None:
        """Deliver held `speak` messages: the turn went on, so they were progress."""
        for text in held:
            await self.router.speak(user_id, text)
            spoken_texts.append(text)
        held.clear()

    async def _chat(self, messages: list[dict], tools: list[dict] | None) -> dict:
        """Fit `messages` to the input budget (system prompt always kept), then
        call the LLM. Trimming is recomputed each call from the full list."""
        return await self.llm.chat(fit_context(messages, self._input_budget(tools)), tools)

    async def handle(self, event: Event) -> None:
        """Process a single event end-to-end per spec §4.10."""
        user_initiated = False
        try:
            # STEP 1: session was already touched by the Dispatcher per §4.6.
            session = self.sessions.get(event.user_id)

            # STEP 2
            open_tasks = await self.tasks.list_open(event.user_id)

            # In-flight background runs (§20.5), so the agent sees what it has
            # already delegated on every cycle without spending a tool call.
            subagents: list[dict] = []
            manager = self.services.get("subagents")
            if manager is not None:
                try:
                    subagents = [
                        r
                        for r in await manager.list_runs(event.user_id)
                        if r.get("status") == "running"
                    ]
                except Exception:
                    log.exception("could not list subagent runs for the prompt")

            # STEP 3
            system = build_system_prompt(
                self.persona,
                datetime.now().astimezone(),
                session,
                open_tasks,
                subagents,
            )

            # STEP 4
            user_initiated = event.type in USER_INITIATED_TYPES
            if user_initiated:
                event_text = (
                    event.payload.get("text") or event.payload.get("transcript") or ""
                )
            else:
                payload_json = json.dumps(event.payload, separators=(",", ":"), default=str)
                event_text = f"[EVENT source={event.source} type={event.type}]\n{payload_json}"

            # STEP 5
            messages = [system] + list(session.history) + [
                {"role": "user", "content": event_text}
            ]

            self.tracer.emit(
                "event",
                event_id=event.id,
                source=event.source,
                type=event.type,
                user_id=event.user_id,
                priority=getattr(event.priority, "name", str(event.priority)),
                room=event.room,
                channel=str(session.active_channel),
                user_initiated=user_initiated,
                history_len=len(session.history),
                text=event_text,
            )

            # STEP 6
            # Tools found by search_tools stay loaded for the conversation. Loaded
            # per turn only, the model saw its own earlier control_device calls in
            # history, no such tool in hand, and concluded it had none (§5).
            active = self.registry.core_tools()
            active_names = {t.name for t in active}
            for loaded in sorted(session.loaded_tools):
                if loaded not in active_names and (t := self.registry.get(loaded)) is not None:
                    active.append(t)
                    active_names.add(loaded)
            iterations, started = 0, time.monotonic()
            quiet_rounds, nudged = 0, False
            spoke = False
            spoken_texts: list[str] = []
            ran: list[tuple[str, dict | None, bool]] = []  # for the history record
            updates: set[str] = set()  # spoken in answer to a nudge: progress, not answers
            notified = False
            final_text = ""
            must_read = event.type == "task_check" and event.payload.get("task_type") == "monitoring"
            # A round whose only calls are `speak` is usually the answer, said one
            # round before the model writes it again as its final: the final was
            # then dropped as a repeat, though it was the better-worded reply.
            # Hold such speech one round; a final supersedes it (§4.10 step 8).
            held: list[str] = []

            # STEP 7 — the loop
            while True:
                reply = await self._chat(messages, self.registry.to_oai_schema(active))
                tool_calls = reply.get("tool_calls")

                self.tracer.emit(
                    "reply", event_id=event.id, content=reply.get("content") or "",
                    thinking=reply.get("reasoning_content") or reply.get("reasoning") or "",
                    tool_calls=[{"name": tc.get("function", {}).get("name"),
                                 "arguments": tc.get("function", {}).get("arguments")}
                                for tc in (tool_calls or [])], usage=getattr(self.llm, "last_usage", None))

                if held and tool_calls:  # the model kept working: it was progress
                    await self._flush_held(event.user_id, held, spoken_texts)
                    spoke = True
                if not tool_calls:
                    if must_read and not any(n not in NON_READING_TOOLS for n, _, _ in ran):
                        must_read = False  # send it back once to look before answering
                        if reply.get("content"):
                            messages.append({"role": "assistant", "content": reply["content"]})
                        messages.append({"role": "user", "content": READ_FIRST_NOTE})
                        continue
                    final_text = reply.get("content") or ""
                    break

                messages.append(reply)
                spoken_before = len(spoken_texts)
                hold = user_initiated and all(
                    tc.get("function", {}).get("name") == "speak" for tc in tool_calls)

                for tc in tool_calls:
                    name = tc["function"]["name"]

                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except Exception:
                        args = None

                    if args is None:
                        result = ToolResult(False, "error: could not parse arguments")
                    elif hold and str(args.get("message") or "").strip() and not is_ignore(
                            str(args.get("message"))):
                        held.append(str(args["message"]))
                        result = ToolResult(True, "Delivered.")
                    else:
                        tool = self.registry.get(name)
                        if tool is None:
                            # Retry once against a cleaned name before giving up.
                            cleaned = sanitize_tool_name(name)
                            if cleaned and cleaned != name:
                                tool = self.registry.get(cleaned)
                                if tool is not None:
                                    log.warning("recovered malformed tool name %r -> %r",
                                                name, cleaned)
                                    name = cleaned
                        if tool is None:
                            result = ToolResult(False, f"error: unknown tool {name}")
                        else:
                            ctx = ToolContext(
                                user_id=event.user_id, event=event, session=session,
                                router=self.router, memory=self.memory, tasks=self.tasks,
                                registry=self.registry, services=self.services,
                            )
                            result = await run_tool(tool, ctx, args)
                            if name not in active_names:  # called by name: keep it loaded
                                active.append(tool)
                                active_names.add(name)
                                session.loaded_tools.add(name)

                    self.tracer.emit("tool", event_id=event.id, name=name, arguments=args,
                                     ok=result.ok, result=result.content)
                    ran.append((name, args, result.ok))

                    if name in ("speak", "announce") and result.ok and not hold:
                        spoke = True
                        spoken_texts.append((args or {}).get("message") or "")
                    notified = notified or (name == "send_notification" and result.ok)

                    if name == "search_tools" and args is not None:
                        for t in self.registry.search(args.get("query", "")):
                            if t.name not in active_names:
                                active.append(t)
                                active_names.add(t.name)
                            session.loaded_tools.add(t.name)

                    messages.append({
                        "role": "tool", "tool_call_id": tc.get("id"),
                        "content": _cap_content(result.content, self._tool_result_char_cap),
                    })

                iterations += 1

                # Reinject the trust-boundary reminder during long loops, so the
                # injection defense stays salient after many tool outputs (§4.10).
                if iterations % _REMINDER_EVERY == 0:
                    messages.append({"role": "system", "content": RULES_REMINDER})

                # A person waiting on a long turn gets progress, not silence. An update
                # written as text beside a tool call is never delivered: say it here.
                update = (reply.get("content") or "").strip()
                if nudged and update and len(spoken_texts) == spoken_before:
                    await self.router.speak(event.user_id, update)
                    spoken_texts.append(update)
                    spoke = True
                if nudged:
                    updates.update(spoken_texts[spoken_before:])
                said = len(spoken_texts) > spoken_before or (hold and bool(held))
                quiet_rounds = 0 if said else quiet_rounds + 1
                nudged = user_initiated and quiet_rounds >= _UPDATE_EVERY
                if nudged:
                    messages.append({"role": "user", "content": PROGRESS_NUDGE})
                    quiet_rounds = 0

                out_of_time = time.monotonic() - started >= self.turn_wrap_up_s
                if iterations >= self.max_tool_iterations or out_of_time:
                    messages.append({"role": "user", "content": WRAP_UP_NOTE if out_of_time
                                     else "Tool budget exhausted. Respond now without tools."})
                    messages.append({"role": "system", "content": RULES_REMINDER})
                    if out_of_time:  # all spoken so far was progress: the report must go out
                        updates.update(spoken_texts)
                    final_reply = await self._chat(messages, tools=None)
                    final_text = final_reply.get("content") or ""
                    self.tracer.emit("reply", event_id=event.id, content=final_text,
                                     thinking=final_reply.get("reasoning_content")
                                     or final_reply.get("reasoning") or "", tool_calls=[],
                                     forced_final="time" if out_of_time else "rounds",
                                     usage=getattr(self.llm, "last_usage", None))
                    break

            # STEP 8
            # A final answer of IGNORE is the model declining to act (RULES). It
            # is a control token, never a reply: the step-8 fallback used to
            # deliver it verbatim to the user on any user-initiated turn.
            ignored = is_ignore(final_text)
            if held:
                if user_initiated and not ignored and _supersedes(final_text, held):
                    spoken_texts, updates = [], set()  # the final is the reply
                else:
                    await self._flush_held(event.user_id, held, spoken_texts)
                spoke = True
            answers = [t for t in spoken_texts if t not in updates]
            say_final = not answers or unspoken_final(final_text, answers)
            if user_initiated and not ignored and say_final:
                await self.router.speak(event.user_id, final_text)
            elif not spoke and not notified:
                log.info("agent chose silence for event %s", event.id)

            self.tracer.emit(
                "final",
                event_id=event.id,
                text=final_text,
                spoke=spoke,
                notified=notified,
                ignored=ignored,
                channel=str(session.active_channel),
            )

            # STEP 9
            self.sessions.append_history(event.user_id, "user", event_text)
            self.sessions.append_history(
                event.user_id, "assistant", with_tool_record(final_text or "<acted via tools>", ran))

        except Exception as e:
            log.exception("agent.handle failed for event %s", event.id)
            self.tracer.emit("error", event_id=event.id, error=repr(e))
            out_of_credit = isinstance(e, LLMCreditError)
            try:
                if user_initiated:
                    await self.router.speak(event.user_id, CREDIT_ALERT if out_of_credit
                                            else "Something went wrong handling that.")
                elif out_of_credit and (self._credit_alert_at is None
                                        or time.monotonic() - self._credit_alert_at
                                        >= CREDIT_ALERT_EVERY_S):
                    # Nov 2026: four days of silent 402s; no one knew ARES was down.
                    self._credit_alert_at = time.monotonic()
                    await self.router.notify(event.user_id, CREDIT_ALERT)
            except Exception:
                log.exception("could not report the failure")


def _supersedes(final_text: str, held: list[str]) -> bool:
    """True when the final reply can stand in for the held speech: a real
    message, not a one-word note-to-self or a much shorter summary of it."""
    final = (final_text or "").strip()
    return len(final.split()) >= 4 and len(final) * 2 >= len(" ".join(held))
