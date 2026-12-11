"""Home Assistant source and REST service, per spec §7.3.

The live WS transport is implemented: connect to `ws_url` -> authenticate
with the long-lived token -> subscribe_events (`state_changed` and
`ares_event`) -> dispatch incoming events into the existing filter methods
(`process_state_changed` / `process_ares_event`) -> reconnect forever with
exponential backoff (2s -> 60s cap) on any connection error. Requires the
optional `websockets` extra (`pip install -e ".[home_assistant]"`); without
it, `start()` raises RuntimeError.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import time

from ares.core.event import EventBus, Priority
from ares.core.session import SessionManager
from ares.core.source import BaseSource
from ares.core.utils.logging import get_logger
from ares.plugins.sources.ha_service import (  # noqa: F401  (re-exported)
    DEFAULT_BLOCKED_CONTROLS, READ_TIMEOUT, SERVICE_TIMEOUT, HAService,
)

log = get_logger(__name__)

# Guarded import of the optional websockets extra (spec §12).
try:
    import websockets

    _HAVE_WS = True
except ImportError:
    _HAVE_WS = False

_PRIORITY_MAP: dict[str, Priority] = {
    "CRITICAL": Priority.CRITICAL,
    "HIGH": Priority.HIGH,
    "NORMAL": Priority.NORMAL,
    "LOW": Priority.LOW,
}

# States that mean "the integration lost the device", not "something happened in
# the house". 1,501 of 1,730 state_change events in 46 days of trace (86.8%)
# involved one of these, and 1,490 were a single Xbox integration flapping
# off <-> unavailable. Each cost a full serialized agent cycle. The per-entity
# deny-list silenced that one integration; this silences the whole class.
_NON_STATES = frozenset({"unavailable", "unknown", "none", ""})

class HomeAssistantSource(BaseSource):
    """Filters and emits Home Assistant state_changed / ares_event events."""

    name = "home_assistant"

    def __init__(
        self,
        bus: EventBus,
        config: dict,
        service: HAService,
        sessions: SessionManager,
    ) -> None:
        """Initialize the source.

        Args:
            bus: The EventBus to publish events to.
            config: Configuration dict (spec §8 home_assistant block).
            service: HAService used for snapshot summaries.
            sessions: SessionManager updated on person.* changes.
        """
        super().__init__(bus, config)
        self.service = service
        self.sessions = sessions
        self.allowed_domains: list[str] = config.get(
            "allowed_domains", ["binary_sensor", "person", "alarm_control_panel"]
        )
        self.allowed_entities: set[str] = set(config.get("allowed_entities", []))
        self.blocked_entities: list[str] = config.get("blocked_entities", [])
        # Integrations dropping in and out are noise, not household events.
        self.emit_unavailable: bool = bool(config.get("emit_unavailable", False))
        self.debounce_seconds: float = float(config.get("debounce_seconds", 5))
        self.priority_rules: list[dict] = config.get("priority_rules", [])
        self.entity_rooms: dict[str, str] = config.get("entity_rooms", {})
        self._last_emit: dict[str, float] = {}
        # Flap limit: at most `flap_max` events per entity per `flap_window_s`.
        # Dec 2026: two thermostats sent 445 events in 40 days, each a full model
        # turn, and their heat/off flapping became repeated notifications.
        self.flap_window_s: float = float(config.get("flap_window_s", 1800))
        self.flap_max: int = int(config.get("flap_max", 3))
        self._emitted: dict[str, list[float]] = {}
        self._unreported: dict[str, int] = {}
        self._ws_url: str | None = config.get("ws_url")
        self._token: str | None = config.get("token")

    def _resolve_priority(self, entity_id: str) -> Priority:
        """First matching priority_rules glob wins; default NORMAL."""
        for rule in self.priority_rules:
            if fnmatch.fnmatch(entity_id, rule["match"]):
                return _PRIORITY_MAP.get(rule["priority"], Priority.NORMAL)
        return Priority.NORMAL

    def _flapping(self, entity_id: str, now: float, priority: Priority) -> bool:
        """True if this entity already used its event allowance for the window.

        HIGH/CRITICAL entities (alarms, smoke) are never limited. The next event
        that does go out carries `changes_not_reported`, so the agent learns the
        entity was flapping without a turn per flip.
        """
        if self.flap_max <= 0 or priority < Priority.NORMAL:
            return False
        recent = [t for t in self._emitted.get(entity_id, []) if now - t < self.flap_window_s]
        self._emitted[entity_id] = recent
        return len(recent) >= self.flap_max

    async def process_state_changed(self, data: dict) -> bool:
        """Run the filter pipeline for a single HA state_changed event.

        Returns True if an event was emitted, False if dropped (or on error).
        """
        try:
            entity_id = data["entity_id"]
            new_state = data.get("new_state")
            if new_state is None:
                return False
            domain = entity_id.split(".", 1)[0]

            # deny-list (globs) — wins over BOTH allow-lists. Chatty integrations
            # (e.g. a game console going `unavailable` and back) sit inside an
            # otherwise-wanted domain, so the only way to silence them without
            # dropping the whole domain is a per-entity block.
            if any(fnmatch.fnmatch(entity_id, pat) for pat in self.blocked_entities):
                return False

            # allow-list
            if domain not in self.allowed_domains and entity_id not in self.allowed_entities:
                return False

            old_state = data.get("old_state")
            priority = self._resolve_priority(entity_id)

            # Availability churn: an integration losing or regaining a device is
            # not something happening in the house. 86.8% of all state_change
            # events in 46 days of trace were one of these transitions, and each
            # one cost a full serialized agent cycle. HIGH/CRITICAL entities are
            # exempt — a smoke detector going offline IS worth knowing about.
            if not self.emit_unavailable and priority >= Priority.NORMAL:
                new_value = str(new_state.get("state") or "").lower()
                # `old_state is None` is a genuinely NEW entity appearing, not a
                # device dropping out — only compare the old side when there is
                # one, or the first sighting of every entity is swallowed.
                old_value = (
                    str(old_state.get("state") or "").lower() if old_state else None
                )
                if new_value in _NON_STATES or (
                    old_value is not None and old_value in _NON_STATES
                ):
                    log.debug(
                        "dropping availability churn for %s (%s -> %s)",
                        entity_id,
                        old_value if old_value is not None else "new",
                        new_value or "none",
                    )
                    return False

            # same-state drop
            if old_state and old_state.get("state") == new_state.get("state"):
                return False

            # debounce
            now = time.monotonic()
            last = self._last_emit.get(entity_id)
            if last is not None and (now - last) < self.debounce_seconds:
                return False

            # person -> session
            if domain == "person":
                away = new_state.get("state") != "home"
                room = None if away else self.entity_rooms.get(entity_id)
                self.sessions.touch("primary", None, room)

            if self._flapping(entity_id, now, priority):
                self._unreported[entity_id] = self._unreported.get(entity_id, 0) + 1
                log.info("home_assistant: %s is flapping; not reporting this change", entity_id)
                return False

            friendly = new_state.get("attributes", {}).get("friendly_name", entity_id)
            snapshot = await self.service.snapshot_summary()
            room = self.entity_rooms.get(entity_id)
            await self.emit(
                type="state_change",
                payload={
                    "entity_id": entity_id,
                    "old": old_state,
                    "new": new_state,
                    "friendly_name": friendly,
                    "snapshot": snapshot,
                    **({"changes_not_reported": self._unreported.pop(entity_id)}
                       if entity_id in self._unreported else {}),
                },
                priority=priority,
                room=room,
            )
            self._last_emit[entity_id] = now
            self._emitted.setdefault(entity_id, []).append(now)
            return True
        except Exception:
            log.exception("home_assistant: failed to process state_changed event")
            return False

    async def process_ares_event(self, data: dict) -> None:
        """Pass through a custom HA ares_event verbatim with its declared priority."""
        priority = _PRIORITY_MAP.get(data.get("priority", "NORMAL"), Priority.NORMAL)
        await self.emit(
            type="ares_event",
            payload=data,
            priority=priority,
            room=data.get("location"),
        )

    async def _authenticate(self, ws) -> bool:
        """Perform the HA WS auth handshake.

        Args:
            ws: The open websocket connection.

        Returns:
            True on `auth_ok`, False on `auth_invalid` (logged, not raised).
        """
        raw = await ws.recv()
        msg = json.loads(raw)
        if msg.get("type") != "auth_required":
            log.error(
                "home_assistant: expected auth_required, got %r", msg.get("type")
            )

        await ws.send(json.dumps({"type": "auth", "access_token": self._token}))

        raw = await ws.recv()
        msg = json.loads(raw)
        if msg.get("type") == "auth_ok":
            return True
        if msg.get("type") == "auth_invalid":
            log.error(
                "home_assistant: authentication failed: %s", msg.get("message")
            )
            return False
        log.error("home_assistant: unexpected auth reply type %r", msg.get("type"))
        return False

    async def _subscribe(self, ws) -> None:
        """Subscribe to state_changed and ares_event over the WS connection."""
        await ws.send(
            json.dumps(
                {"id": 1, "type": "subscribe_events", "event_type": "state_changed"}
            )
        )
        await ws.send(
            json.dumps(
                {"id": 2, "type": "subscribe_events", "event_type": "ares_event"}
            )
        )

    async def _receive_loop(self, ws) -> None:
        """Read events from the WS connection and dispatch into the filter pipeline.

        Loops until `_stopping` is set or `ws.recv()` raises (e.g. connection
        closed), in which case the exception propagates to `start()` for
        reconnect handling.
        """
        while not self._stopping:
            raw = await ws.recv()
            msg = json.loads(raw)
            if msg.get("type") != "event":
                continue
            event = msg.get("event", {})
            event_type = event.get("event_type")
            data = event.get("data", {})
            if event_type == "state_changed":
                await self.process_state_changed(data)
            elif event_type == "ares_event":
                await self.process_ares_event(data)
            # else: ignore (e.g. "result", "pong")

    async def start(self) -> None:
        """Connect to Home Assistant's WS API and dispatch events, per spec §7.3.

        Reconnects forever with exponential backoff (2s -> 60s cap) on any
        connection error, until `stop()` is called.

        Raises:
            RuntimeError: If the `websockets` extra is not installed.
        """
        if not _HAVE_WS:
            raise RuntimeError(
                "home_assistant: the 'websockets' extra is required for the "
                "live transport; pip install -e '.[home_assistant]'"
            )

        delay = 2
        while not self._stopping:
            try:
                async with websockets.connect(self._ws_url) as ws:
                    if await self._authenticate(ws):
                        delay = 2  # reset ONLY after a successful auth
                        await self._subscribe(ws)
                        await self._receive_loop(ws)
                    else:
                        # Bad token/creds: do NOT hammer HA every 2s — back off.
                        log.error(
                            "home_assistant: authentication rejected; backing off %ss "
                            "(check HA_TOKEN)", delay
                        )
            except websockets.exceptions.ConnectionClosed:
                # A dropped HA connection is routine; reconnect quietly (no traceback).
                log.info("home_assistant: WS connection closed; reconnecting")
            except Exception:
                log.exception("home_assistant: WS connection error")

            if self._stopping:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
