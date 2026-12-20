"""Home Assistant REST client (spec §7.3), placed in services["home_assistant"].

Split out of home_assistant.py (the event source) to keep both under 400 lines.
"""
from __future__ import annotations

import tempfile
import time
from pathlib import Path

import httpx

_SNAPSHOT_TTL = 30.0

# Hard cap on the snapshot pasted into every event payload, so widening
# allowed_domains/allowed_entities cannot quietly inflate every prompt.
_SNAPSHOT_MAX_ENTITIES = 60

# Reads are local and should fail fast. Service calls actuate real hardware and
# HA does not answer until the integration does — a cloud-backed AC routinely
# needs longer than a read, and a premature timeout is worse than a slow reply
# because the command has usually been applied by then anyway.
READ_TIMEOUT = 10.0
SERVICE_TIMEOUT = 45.0

# SECURITY (§14, PATCH-3): outbound control is NOT gated by the inbound event
# allow-list. Without this, the LLM could unlock doors / disarm the alarm from a
# poisoned memory note or crafted message. These `domain.service` pairs are
# DEFAULT-DENIED for LLM-initiated `control_device`; the operator can override
# `home_assistant.blocked_controls` in config (empty list = allow all).
DEFAULT_BLOCKED_CONTROLS = (
    "lock.unlock",
    "lock.open",
    "alarm_control_panel.alarm_disarm",
)


class HAService:
    """REST client for Home Assistant, placed in services["home_assistant"]."""

    def __init__(
        self,
        rest_url: str,
        token: str,
        allowed_domains: list[str],
        blocked_controls: list[str] | None = None,
        snapshot_entities: list[str] | None = None,
    ) -> None:
        """Initialize the service.

        Args:
            rest_url: Base URL of the Home Assistant REST API.
            token: Long-lived access token.
            allowed_domains: Domains fetched by snapshot_summary().
            snapshot_entities: Extra entity_ids to include in the snapshot,
                for entities allowed individually rather than by domain.
            blocked_controls: `domain.service` pairs that LLM-initiated
                control_device must refuse (default: doors/alarm disarm).
        """
        self.rest_url = rest_url.rstrip("/")
        self.token = token
        self.allowed_domains = allowed_domains
        self.snapshot_entities = list(snapshot_entities or [])
        self.blocked_controls = frozenset(
            blocked_controls if blocked_controls is not None else DEFAULT_BLOCKED_CONTROLS
        )
        self._client = httpx.AsyncClient(timeout=READ_TIMEOUT)
        self._snap_cache: str | None = None
        self._snap_ts: float = 0.0

    def control_allowed(self, domain: str, action: str) -> bool:
        """True unless `domain.action` is on the outbound safety denylist (§14)."""
        return f"{domain}.{action}" not in self.blocked_controls

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    async def get_state(self, entity_id: str) -> dict:
        """Fetch the current state of a single entity."""
        resp = await self._client.get(
            f"{self.rest_url}/api/states/{entity_id}", headers=self._headers()
        )
        resp.raise_for_status()
        return resp.json()

    async def get_states(self, domain: str | None) -> list[dict]:
        """Fetch all entity states, optionally filtered to one domain."""
        resp = await self._client.get(
            f"{self.rest_url}/api/states", headers=self._headers()
        )
        resp.raise_for_status()
        states: list[dict] = resp.json()
        if domain:
            prefix = f"{domain}."
            states = [s for s in states if s.get("entity_id", "").startswith(prefix)]
        return states

    async def get_history(self, entity_ids: list[str], start: str, end: str) -> list[list[dict]]:
        """Recorded state changes per entity between two ISO times (HA recorder).

        `minimal_response` + `no_attributes`: each list is the entity's state at
        `start`, then one `{state, last_changed}` per change.
        """
        resp = await self._client.get(
            f"{self.rest_url}/api/history/period/{start}",
            params={"filter_entity_id": ",".join(entity_ids), "end_time": end,
                    "minimal_response": "", "no_attributes": ""},
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json()

    async def call_service(
        self, domain: str, service: str, entity_id: str, data: dict
    ) -> dict:
        """Call a Home Assistant service against a single entity."""
        body = {"entity_id": entity_id, **(data or {})}
        resp = await self._client.post(
            f"{self.rest_url}/api/services/{domain}/{service}",
            json=body,
            headers=self._headers(),
            timeout=SERVICE_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    async def snapshot_summary(self) -> str:
        """Return a cached "entity: state" summary, rebuilt at most every 30s."""
        now = time.monotonic()
        if self._snap_cache is not None and (now - self._snap_ts) < _SNAPSHOT_TTL:
            return self._snap_cache

        lines: list[str] = []
        seen: set[str] = set()
        for domain in self.allowed_domains:
            states = await self.get_states(domain)
            for s in states:
                eid = s.get("entity_id")
                if eid in seen:
                    continue
                seen.add(eid)
                lines.append(f"{eid}: {s.get('state')}")

        # Entities allowed individually (e.g. two thermostats, without opening
        # the whole climate domain) were absent from the snapshot even though
        # they generate events and are the main control targets.
        missing = [e for e in sorted(self.snapshot_entities) if e not in seen]
        for eid in missing:
            try:
                state_obj = await self.get_state(eid)
            except Exception:  # one unreachable entity must not void the snapshot
                continue
            if isinstance(state_obj, dict):
                lines.append(f"{eid}: {state_obj.get('state')}")

        if len(lines) > _SNAPSHOT_MAX_ENTITIES:
            omitted = len(lines) - _SNAPSHOT_MAX_ENTITIES
            lines = lines[:_SNAPSHOT_MAX_ENTITIES] + [f"... ({omitted} more entities)"]
        summary = "\n".join(lines)
        self._snap_cache = summary
        self._snap_ts = now
        return summary

    async def camera_snapshot(self, entity_id: str) -> Path:
        """Fetch a camera still and write it to a temp file, returning its path."""
        resp = await self._client.get(
            f"{self.rest_url}/api/camera_proxy/{entity_id}", headers=self._headers()
        )
        resp.raise_for_status()
        with tempfile.NamedTemporaryFile(
            suffix=".jpg", delete=False, dir=tempfile.gettempdir()
        ) as f:
            f.write(resp.content)
            path = Path(f.name)
        return path

    async def aclose(self) -> None:
        """Close the underlying httpx client."""
        await self._client.aclose()
