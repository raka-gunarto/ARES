"""get_home_history (spec §6.3, v1.30): HA's recorder, read-only."""
from __future__ import annotations

from types import SimpleNamespace

from ares.plugins.tools.home_history import MAX_LINES, GetHomeHistory
from ares.plugins.tools.home_tools import HOME_TOOLS


class FakeHA:
    def __init__(self, data):
        self.data, self.calls = data, []

    async def get_history(self, ids, start, end):
        self.calls.append((ids, start, end))
        return self.data


def ctx(svc):
    return SimpleNamespace(services={"home_assistant": svc})


def rows(eid, states):
    out = [{"entity_id": eid, "state": states[0][1], "last_changed": states[0][0]}]
    out += [{"state": s, "last_changed": t} for t, s in states[1:]]
    return out


async def test_registered_and_core():
    tool = next(t for t in HOME_TOOLS if t.name == "get_home_history")
    assert tool.core


async def test_merges_repeats_and_reads_both_entities():
    data = [rows("climate.bedroom", [("2026-12-13T06:32:00+00:00", "heat"),
                                    ("2026-12-13T07:00:00+00:00", "heat"),
                                    ("2026-12-15T02:04:41+00:00", "off")]),
            rows("climate.living_room", [("2026-12-15T02:04:39+00:00", "off")])]
    ha = FakeHA(data)
    r = await GetHomeHistory().run(ctx(ha), entity_id="climate.bedroom, climate.living_room",
                                   start="2026-12-13")
    assert r.ok
    bedroom = r.content.split("climate.living_room")[0]
    assert bedroom.count(" heat") == 1 and " off" in bedroom
    assert "climate.living_room (1 states" in r.content
    assert ha.calls[0][0] == ["climate.bedroom", "climate.living_room"]


async def test_keeps_the_newest_lines_when_long():
    states = [(f"2026-12-{10 + i // 100:02d}T{(i % 24):02d}:00:00+00:00", "heat" if i % 2 else "off")
              for i in range(400)]
    r = await GetHomeHistory().run(ctx(FakeHA([rows("climate.bedroom", states)])),
                                   entity_id="climate.bedroom", hours=500)
    lines = r.content.splitlines()
    assert len(lines) <= MAX_LINES + 1 and "older lines left out" in lines[1]


async def test_bad_time_is_refused_before_any_request():
    ha = FakeHA([])
    r = await GetHomeHistory().run(ctx(ha), entity_id="climate.bedroom", start="../config")
    assert not r.ok and "ISO" in r.content and not ha.calls
