"""Held `speak` (spec §4.10 step 8, v1.29).

Live, 2026-12-15: the model said its answer with `speak`, then wrote it again,
better worded, as its final, and the final was dropped as a repeat, so the chat
showed the speak text and never the reply. A round whose only calls are `speak`
is now held one round: a final supersedes it, more tool work flushes it first.
"""
from __future__ import annotations

from tests.test_agent import FakeLLM, build_agent, make_cli_event, make_tool_call_message

ANSWER = {"role": "assistant",
          "content": "Both thermostats are off now and I've noted that you're away."}


def two_calls(*calls):
    msg = make_tool_call_message("a", *calls[0])
    for i, (name, args) in enumerate(calls[1:]):
        msg["tool_calls"].append({**make_tool_call_message(f"b{i}", name, args)["tool_calls"][0]})
    return msg


async def test_final_supersedes_speech_said_just_before_it():
    llm = FakeLLM([make_tool_call_message("c1", "speak", {"message": "They're off, noted."}), ANSWER])
    agent, channel, _ = build_agent(llm)
    await agent.handle(make_cli_event("turn off the thermostats"))
    assert channel.messages == [ANSWER["content"]]


async def test_held_speech_goes_out_when_the_turn_keeps_working():
    llm = FakeLLM([
        make_tool_call_message("c1", "speak", {"message": "Checking the thermostats now."}),
        make_tool_call_message("c2", "get_active_tasks", {}),
        ANSWER,
    ])
    agent, channel, _ = build_agent(llm)
    await agent.handle(make_cli_event("turn off the thermostats"))
    assert channel.messages == ["Checking the thermostats now.", ANSWER["content"]]


async def test_speech_beside_other_work_is_not_held():
    llm = FakeLLM([
        two_calls(("speak", {"message": "On it."}), ("get_active_tasks", {})),
        {"role": "assistant", "content": "x"},
    ])
    agent, channel, _ = build_agent(llm)
    await agent.handle(make_cli_event("hi"))
    assert channel.messages[0] == "On it."


async def test_a_short_note_to_self_does_not_replace_the_answer():
    spoken = "Both thermostats are off, and I'll tell you if either turns back on while you're away."
    llm = FakeLLM([make_tool_call_message("c1", "speak", {"message": spoken}),
                   {"role": "assistant", "content": "Done."}])
    agent, channel, _ = build_agent(llm)
    await agent.handle(make_cli_event("turn off the thermostats"))
    assert channel.messages == [spoken]
