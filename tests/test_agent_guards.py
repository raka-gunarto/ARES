"""Agent guards from the v1.25 trace review: out-of-credit alerts and
monitoring checks that must read before they answer (spec §4.10)."""
from __future__ import annotations

from ares.core.agent import CREDIT_ALERT
from ares.core.event import Event, Priority
from ares.core.llm.client import LLMCreditError, LLMError
from ares.core.utils.ids import new_id
from tests.test_agent import FakeLLM, build_agent, make_cli_event, make_tool_call_message


class BrokeLLM:
    """Every call fails the way OpenRouter did in Nov 2026."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def chat(self, messages, tools=None, temperature=0.7):
        raise self.error


def ambient_event() -> Event:
    return Event(id=new_id(), source="home_assistant", type="state_change",
                 payload={"entity_id": "climate.bedroom"}, priority=Priority.NORMAL)


async def test_out_of_credit_pushes_one_alert_not_one_per_event():
    agent, channel, _ = build_agent(BrokeLLM(LLMCreditError("HTTP 402")))
    for _ in range(3):
        await agent.handle(ambient_event())
    assert channel.messages == [CREDIT_ALERT]


async def test_out_of_credit_tells_a_waiting_user_why():
    agent, channel, _ = build_agent(BrokeLLM(LLMCreditError("HTTP 402")))
    await agent.handle(make_cli_event("heat the rooms to 24"))
    assert channel.messages == [CREDIT_ALERT]


async def test_other_llm_failures_on_ambient_events_stay_quiet():
    agent, channel, _ = build_agent(BrokeLLM(LLMError("HTTP 500")))
    await agent.handle(ambient_event())
    assert channel.messages == []


def watch_check(task_type: str = "monitoring") -> Event:
    return Event(id=new_id(), source="scheduler", type="task_check",
                 payload={"task_id": "t1", "task_type": task_type, "title": "Heat to 24C",
                          "trigger": "climate.living_room reaches 24", "detail": "",
                          "final": False}, priority=Priority.NORMAL)


def notes(llm: FakeLLM) -> list[str]:
    return [m["content"] for c in llm.calls for m in c["messages"]
            if m.get("role") == "user" and "timed check on a watch" in (m.get("content") or "")]


async def test_watch_check_answered_blind_is_sent_back_to_read_once():
    llm = FakeLLM([{"role": "assistant", "content": "IGNORE"},
                   make_tool_call_message("c1", "get_active_tasks", {}),
                   {"role": "assistant", "content": "IGNORE"}])
    agent, _, _ = build_agent(llm)
    await agent.handle(watch_check())
    assert len(llm.calls) == 3
    assert len(set(notes(llm))) == 1


async def test_blind_answer_is_accepted_after_one_nudge():
    llm = FakeLLM([{"role": "assistant", "content": "IGNORE"},
                   {"role": "assistant", "content": "IGNORE"}])
    agent, _, _ = build_agent(llm)
    await agent.handle(watch_check())
    assert len(llm.calls) == 2


async def test_watch_check_that_read_something_is_not_nudged():
    llm = FakeLLM([make_tool_call_message("c1", "get_active_tasks", {}),
                   {"role": "assistant", "content": "IGNORE"}])
    agent, _, _ = build_agent(llm)
    await agent.handle(watch_check())
    assert len(llm.calls) == 2 and not notes(llm)


async def test_speaking_alone_does_not_count_as_reading():
    llm = FakeLLM([make_tool_call_message("c1", "speak", {"message": "Still 22 degrees."}),
                   {"role": "assistant", "content": "done"},
                   {"role": "assistant", "content": "done"}])
    agent, _, _ = build_agent(llm)
    await agent.handle(watch_check())
    assert len(notes(llm)) == 1


async def test_other_events_are_never_nudged():
    for event in (watch_check("reminder_pending"), ambient_event()):
        llm = FakeLLM([{"role": "assistant", "content": "IGNORE"}])
        agent, _, _ = build_agent(llm)
        await agent.handle(event)
        assert len(llm.calls) == 1
