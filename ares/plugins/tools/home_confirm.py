"""Helpers for the Home Assistant tools: error text, attribute rendering,
service-field mapping, and reading a device back after a command (spec §6.2).

Split out of home_tools.py to keep it under 400 lines.
"""
from __future__ import annotations

import asyncio
import typing

import httpx


def _describe_error(e: Exception) -> str:
    """Render an exception for the model, never as an empty string.

    httpx's timeout/transport exceptions carry an empty `str()`, which used to
    surface as a bare "Home error: " — the model could not tell a timeout from a
    refused connection, so it retried blindly. A timed-out service call is the
    dangerous case: HA may well have applied it, so say so and point at the
    check rather than inviting a repeat.
    """
    if isinstance(e, httpx.TimeoutException):
        return (
            "timed out waiting for Home Assistant. The command may still have "
            "been applied — check the entity with get_home_state before sending "
            "it again."
        )
    text = str(e).strip()
    return text or f"{type(e).__name__} (no detail)"


def _fmt_attr_value(value: typing.Any, limit: int = 200) -> str:
    """Render one HA attribute value, truncating runaway lists/strings so a
    single noisy entity (e.g. a light's `effect_list`) can't flood the reply."""
    s = str(value)
    if len(s) > limit:
        s = s[:limit] + "…"
    return s


# Home Assistant services take NAMED parameters, and the name differs per
# service. The old code mapped a bare `value` to a literal `"value"` field for
# everything except set_temperature — a field almost no HA service accepts — so
# every `set_hvac_mode(value="off")` was a guaranteed 400 Bad Request. The live
# trace shows the model then brute-forcing variants (`value`, `{"hvac_mode":..}`
# nested under value, `data` and `value` together), burning a cycle each time.
# Mapping the convenience field to the service's real parameter removes the
# whole class of failure.
_SERVICE_VALUE_FIELD: dict[str, str] = {
    "set_temperature": "temperature",
    "set_hvac_mode": "hvac_mode",
    "set_fan_mode": "fan_mode",
    "set_preset_mode": "preset_mode",
    "set_swing_mode": "swing_mode",
    "set_humidity": "humidity",
    "set_percentage": "percentage",
    "set_direction": "direction",
    "set_cover_position": "position",
    "set_cover_tilt_position": "tilt_position",
    "select_option": "option",
    "select_source": "source",
    "volume_set": "volume_level",
    "set_value": "value",  # number/input_number genuinely takes `value`
}


def _entity_attrs(state_obj: object) -> dict:
    """Attributes of a state payload, tolerating None/malformed responses."""
    if not isinstance(state_obj, dict):
        return {}
    attrs = state_obj.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def _climate_off_hint(attrs: dict) -> str:
    """Suggest the working way to switch a climate entity off.

    Grounded in the live trace: this household's AC reports
    `supported_features: 9` — no `turn_off` service at all, so every
    `climate.turn_off` returned HTTP 500. When `hvac_modes` lists `off`, name
    the call that actually works instead of leaving the model to guess.
    """
    modes = attrs.get("hvac_modes")
    if isinstance(modes, list) and "off" in modes:
        return (
            f" This entity's hvac_modes are {modes}; switch it off with "
            "action='set_hvac_mode', data={'hvac_mode':'off'} — it has no "
            "working turn_off service."
        )
    return ""


# --- Read-back after a command ----------------------------------------------
# HA accepts a service call before the device acts on it, and this household's
# bedroom AC often doesn't. The trace has ARES saying "both units are off" and
# closing the task while the bedroom kept cooling (Sep 25, Oct 7), and the 5am
# heating restore on Dec 6 needing a second command. Reading the entity back
# turns "sent" into "confirmed" or "NOT confirmed" before the model speaks.
# "Not confirmed" is pending, not failed: on 2026-12-15 both thermostats took
# ~50 s to switch off, and ARES resent, reported failure, then corrected itself.
CONFIRM_DELAYS_S: tuple[float, ...] = (1.5, 3.0)

# service -> attribute the requested value should appear in ("state" = the state)
_EXPECT_FIELD: dict[str, tuple[str, str]] = {
    "set_hvac_mode": ("hvac_mode", "state"),
    "set_temperature": ("temperature", "temperature"),
    "set_fan_mode": ("fan_mode", "fan_mode"),
    "set_preset_mode": ("preset_mode", "preset_mode"),
    "set_swing_mode": ("swing_mode", "swing_mode"),
}
_EXPECT_STATE: dict[str, str] = {
    "turn_off": "off", "lock": "locked", "unlock": "unlocked",
}
_SUMMARY_KEYS = ("temperature", "fan_mode", "preset_mode", "current_temperature")


def expected_after(domain: str, action: str, data: dict) -> dict[str, str]:
    """What the entity should show once `action` has taken effect."""
    want: dict[str, str] = {}
    if action in _EXPECT_FIELD:
        field, where = _EXPECT_FIELD[action]
        if data.get(field) is not None:
            want[where] = str(data[field])
    if action == "set_temperature" and data.get("hvac_mode") is not None:
        want["state"] = str(data["hvac_mode"])
    if action in _EXPECT_STATE:
        want["state"] = _EXPECT_STATE[action]
    elif action == "turn_on" and domain in ("light", "switch", "fan", "input_boolean"):
        want["state"] = "on"
    return want


def _same(got: typing.Any, want: str) -> bool:
    try:
        return float(got) == float(want)
    except (TypeError, ValueError):
        return str(got).lower() == want.lower()


def _mismatches(state_obj: object, want: dict[str, str]) -> list[str]:
    attrs = _entity_attrs(state_obj)
    state = state_obj.get("state") if isinstance(state_obj, dict) else None
    out = []
    for key, value in want.items():
        got = state if key == "state" else attrs.get(key)
        if not _same(got, value):
            out.append(f"{key} {got!r} (wanted {value!r})")
    return out


def _summary(state_obj: object) -> str:
    attrs = _entity_attrs(state_obj)
    state = state_obj.get("state") if isinstance(state_obj, dict) else None
    parts = [f"state '{state}'"] + [f"{k} {attrs[k]}" for k in _SUMMARY_KEYS if k in attrs]
    return ", ".join(parts)


async def confirm_change(svc: typing.Any, entity_id: str, domain: str, action: str,
                         data: dict, delays: typing.Sequence[float] | None = None) -> str:
    """Read the entity back after a service call; a sentence for the tool result."""
    want = expected_after(domain, action, data)
    after: object = None
    wrong: list[str] = []
    waited = 0.0
    for delay in (CONFIRM_DELAYS_S if delays is None else delays):
        await asyncio.sleep(delay)
        waited += delay
        try:
            after = await svc.get_state(entity_id)
        except Exception as e:
            return f" Could not read it back to confirm ({_describe_error(e)})."
        wrong = _mismatches(after, want)
        if not wrong:
            break
    if after is None:
        return ""
    if not want:
        return f" Read back: {_summary(after)}."
    if wrong:
        return (
            f" NOT confirmed yet: after {waited:g} s it still shows {', '.join(wrong)}. "
            "These devices can take a minute or more, and a home state_change event "
            "arrives when it lands. Don't resend now and don't call it a failure: say "
            "it is sent and not yet confirmed. If it must land, open a task due in a "
            "few minutes to check and resend once."
        )
    return f" Confirmed: {_summary(after)}."
