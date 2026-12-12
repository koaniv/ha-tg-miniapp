"""HTTP endpoints of the Telegram Mini App."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
import math
from pathlib import Path
import time
from typing import Any

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.const import CONF_API_KEY
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .auth import InitDataError, validate_init_data
from .const import (
    ACTIONS_PER_MINUTE,
    API_ACTION_URL,
    API_STATE_URL,
    CONF_EXTRA_USER_IDS,
    DOMAIN,
    EXPOSED_ATTRS,
    INIT_DATA_HEADER,
    HOLIDAY_DEFAULT_DAYS,
    HOLIDAY_MAX_DAYS,
    INIT_DATA_MAX_AGE,
    LAST_MODE_SAVE_DELAY,
    PAGE_URL,
    REFRESH_COOLDOWN,
    TELEGRAM_DOMAIN,
    away_switch,
    climate_entities,
    readable_entities,
    switch_entities,
    water_heater_entities,
    zone_entities,
)
from .pending import (
    PendingStore,
    async_update_entities,
    expected_result,
    sync_remaining,
)

_LOGGER = logging.getLogger(__name__)

WWW = Path(__file__).parent / "www"

# Telegram Web opens Mini Apps in an iframe. A CSP frame-ancestors header
# overrides the X-Frame-Options: SAMEORIGIN that HA adds to every response.
# The rest of the policy limits the page to its own inline code, the Telegram
# SDK and its own API, so injected markup cannot load or send anything.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; "
        "script-src 'unsafe-inline' https://telegram.org; "
        "style-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    ),
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
API_HEADERS = {"Cache-Control": "no-store"}


def _allowed_user_ids(hass: HomeAssistant) -> set[int]:
    """Private chat IDs allowed in the telegram_bot integration + extra IDs."""
    ids: set[int] = set()
    for entry in hass.config_entries.async_entries(TELEGRAM_DOMAIN):
        for sub in entry.subentries.values():
            try:
                chat_id = int(sub.data.get("chat_id"))
            except (TypeError, ValueError):
                continue
            if chat_id > 0:  # negative IDs are groups/channels, not people
                ids.add(chat_id)
    for entry in hass.config_entries.async_entries(DOMAIN):
        for raw in str(entry.options.get(CONF_EXTRA_USER_IDS, "")).replace(";", ",").split(","):
            raw = raw.strip()
            if raw.lstrip("-").isdigit() and int(raw) > 0:
                ids.add(int(raw))
    return ids


def _bot_tokens(hass: HomeAssistant) -> list[str]:
    return [
        entry.data[CONF_API_KEY]
        for entry in hass.config_entries.async_entries(TELEGRAM_DOMAIN)
        if entry.data.get(CONF_API_KEY)
    ]


def _error(code: str, status: int) -> web.Response:
    return web.json_response({"code": code}, status=status, headers=API_HEADERS)


def _active(hass: HomeAssistant) -> bool:
    """False once the config entry is unloaded or removed (routes cannot be)."""
    return bool(hass.data.get(DOMAIN, {}).get("active"))


def authenticate(hass: HomeAssistant, request: web.Request) -> dict | web.Response:
    """Return the Telegram user dict, or a ready error response.

    A forged signature raises HTTPUnauthorized, so HA's IP-ban counts it as a
    failed login. Expired or missing initData is answered without raising,
    so a family member with an old session is never banned.
    """
    if not _active(hass):
        return _error("disabled", 404)
    init_data = request.headers.get(INIT_DATA_HEADER, "")
    if not init_data:
        return _error("no_init_data", 403)
    reasons: list[str] = []
    for token in _bot_tokens(hass):
        try:
            user = validate_init_data(init_data, token, INIT_DATA_MAX_AGE)
            break
        except InitDataError as err:
            reasons.append(str(err))
    else:
        if "expired" in reasons:
            return _error("expired", 403)
        _LOGGER.warning("Mini App: bad initData from %s (%s)", request.remote, reasons)
        raise web.HTTPUnauthorized(headers=API_HEADERS)
    if user["id"] not in _allowed_user_ids(hass):
        _LOGGER.warning(
            "Mini App: rejected Telegram user %s (%s)", user["id"], user.get("username")
        )
        return _error("forbidden", 403)
    return user


def _layout(hass: HomeAssistant) -> dict:
    return hass.data[DOMAIN]["layout"]


def _pending(hass: HomeAssistant) -> PendingStore:
    data = hass.data[DOMAIN]
    if "pending" not in data:
        data["pending"] = PendingStore(hass)
    return data["pending"]


def _state_dict(hass: HomeAssistant, entity_id: str) -> dict | None:
    """State for the client. "p": 1 marks a requested value HA has not confirmed yet."""
    st = hass.states.get(entity_id)
    if st is None:
        return None
    if entity_id in zone_entities(_layout(hass)):
        _remember_mode(hass, entity_id, st.state, st.attributes.get("hvac_modes") or [])
    out = {
        "s": st.state,
        "a": {k: st.attributes[k] for k in EXPOSED_ATTRS if k in st.attributes},
        "lc": st.last_changed.isoformat(),
    }
    return _pending(hass).overlay(entity_id, out)


def _remember_mode(hass: HomeAssistant, entity_id: str, mode: str, modes: list) -> None:
    if mode == "off" or mode not in modes:
        return
    data = hass.data[DOMAIN]
    last = data.setdefault("last_mode", {})
    if last.get(entity_id) == mode:
        return
    last[entity_id] = mode
    if (store := data.get("last_mode_store")) is not None:
        store.async_delay_save(lambda: {"last_mode": dict(last)}, LAST_MODE_SAVE_DELAY)


def _resume_mode(hass: HomeAssistant, entity_id: str, modes: list) -> str | None:
    """Mode to turn a zone back on with: its last one, else schedule (auto)."""
    last = hass.data[DOMAIN].get("last_mode", {}).get(entity_id)
    if last in modes:
        return last
    if "auto" in modes:
        return "auto"
    return next((m for m in modes if m != "off"), None)


class PageView(HomeAssistantView):
    """Serves the single-page Mini App."""

    url = PAGE_URL
    extra_urls = [PAGE_URL + "/"]
    name = "tg_miniapp:page"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        if not _active(hass):
            return web.Response(status=404)
        html = await hass.async_add_executor_job(
            (WWW / "index.html").read_text, "utf-8"
        )
        return web.Response(
            text=html, content_type="text/html", charset="utf-8", headers=PAGE_HEADERS
        )


class StateView(HomeAssistantView):
    """Returns the layout and the current state of every listed entity."""

    url = API_STATE_URL
    name = "tg_miniapp:state"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        user = authenticate(hass, request)
        if isinstance(user, web.Response):
            return user
        return self.json(
            {
                "user": {"id": user["id"], "first_name": user.get("first_name", "")},
                "layout": (layout := _layout(hass)),
                "states": {e: _state_dict(hass, e) for e in sorted(readable_entities(layout))},
                "sync": sync_remaining(hass),
                "ts": time.time(),
            },
            headers=API_HEADERS,
        )


class ActionView(HomeAssistantView):
    """Runs one whitelisted action."""

    url = API_ACTION_URL
    name = "tg_miniapp:action"
    requires_auth = False

    def __init__(self) -> None:
        self._hits: dict[int, deque[float]] = defaultdict(deque)

    def _rate_ok(self, uid: int) -> bool:
        now = time.monotonic()
        q = self._hits[uid]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= ACTIONS_PER_MINUTE:
            return False
        q.append(now)
        return True

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        user = authenticate(hass, request)
        if isinstance(user, web.Response):
            return user
        if not self._rate_ok(user["id"]):
            return self.json_message("too many actions", 429, headers=API_HEADERS)
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json_message("bad json", 400, headers=API_HEADERS)
        if not isinstance(body, dict):
            return self.json_message("bad json", 400, headers=API_HEADERS)

        if body.get("action") == "refresh":
            return await self._refresh(hass)

        try:
            plan = _build_plan(hass, body)
        except Locked as err:
            return self.json({"code": err.code, "message": str(err)}, 409, headers=API_HEADERS)
        except ValueError as err:
            return self.json_message(str(err), 400, headers=API_HEADERS)

        who = str(user.get("first_name") or user["id"])
        for domain, service, data in plan.calls:
            _LOGGER.info(
                "Mini App: %s (%s) -> %s.%s %s", who, user["id"], domain, service, data,
            )
            # One context per call, also used for a logbook entry, so HA's
            # logbook shows which Telegram user made the change.
            context = Context()
            _logbook(hass, who, domain, service, data, context)
            try:
                await hass.services.async_call(domain, service, data, blocking=True, context=context)
            except (HomeAssistantError, ValueError) as err:
                # Details go to the log, not to the client.
                _LOGGER.warning("Mini App: %s.%s failed: %s", domain, service, err)
                return self.json_message("action failed", 502, headers=API_HEADERS)
        pending = _pending(hass)
        for entity_id, state, attrs in plan.expect:
            pending.add(entity_id, state, attrs)
        states = {e: _state_dict(hass, e) for e, _, _ in plan.expect}
        return self.json(
            {"ok": True, "state": next(iter(states.values()), None), "states": states},
            headers=API_HEADERS,
        )

    async def _refresh(self, hass: HomeAssistant) -> web.Response:
        """Poll every entity of the layout now (at most once per REFRESH_COOLDOWN)."""
        data = hass.data[DOMAIN]
        now = time.monotonic()
        if now - data.get("last_refresh", -REFRESH_COOLDOWN) < REFRESH_COOLDOWN:
            return self.json({"ok": True, "skipped": True}, headers=API_HEADERS)
        data["last_refresh"] = now
        await async_update_entities(hass, readable_entities(_layout(hass)), timeout=20)
        return self.json({"ok": True}, headers=API_HEADERS)


def _logbook(hass: HomeAssistant, who: str, domain: str, service: str, data: dict,
             context: Context) -> None:
    if not hass.services.has_service("logbook", "log"):
        return
    details = ", ".join(f"{k}={v}" for k, v in data.items() if k != "entity_id")
    entry = {
        "name": "Telegram Mini App",
        "message": f"{who}: {domain}.{service}" + (f" ({details})" if details else ""),
        "entity_id": data["entity_id"],
    }
    hass.async_create_task(
        hass.services.async_call("logbook", "log", entry, blocking=False, context=context),
        eager_start=True,
    )


class Locked(ValueError):
    """The action is not allowed in the current mode (e.g. away mode is on)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Plan:
    """Service calls for one action and what HA should report afterwards."""

    calls: list[tuple[str, str, dict]] = field(default_factory=list)
    expect: list[tuple[str, str | None, dict]] = field(default_factory=list)

    def add(self, domain: str, service: str, data: dict) -> Plan:
        self.calls.append((domain, service, data))
        self.expect.append((data["entity_id"], *expected_result(domain, service, data)))
        return self


def _check_unlocked(hass: HomeAssistant, layout: dict) -> None:
    """Zones and hot water cannot be changed in away mode or while it is changing."""
    sw = away_switch(layout)
    if sw:
        st = hass.states.get(sw)
        requested = _pending(hass).expected_state(sw)
        if requested == "on" or (st is not None and st.state == "on" and requested != "off"):
            raise Locked("away_mode", "away mode is on")
        if requested == "off":
            raise Locked("syncing", "away mode is being turned off")
    if sync_remaining(hass):
        raise Locked("syncing", "heating state is being refreshed")


def _build_plan(hass: HomeAssistant, body: dict) -> Plan:
    """Validate a request body against the whitelist and build the service calls."""
    layout = _layout(hass)
    action = body.get("action")

    if action in ("zones_on", "zones_off"):
        _check_unlocked(hass, layout)
        plan = Plan()
        for entity_id in sorted(zone_entities(layout)):
            st = hass.states.get(entity_id)
            if st is None:
                continue
            modes = st.attributes.get("hvac_modes") or []
            if action == "zones_off" and st.state != "off" and "off" in modes:
                _remember_mode(hass, entity_id, st.state, modes)
                plan.add("climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": "off"})
            elif action == "zones_on" and st.state == "off":
                if mode := _resume_mode(hass, entity_id, modes):
                    plan.add("climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": mode})
        if not plan.calls:
            raise ValueError("nothing to change")
        return plan

    if action == "away_on":
        sw = away_switch(layout)
        if not sw or hass.states.get(sw) is None:
            raise ValueError("no away switch")
        days = body.get("days")
        if days is not None and (
            isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= HOLIDAY_MAX_DAYS
        ):
            raise ValueError("bad days")
        target = next(iter(sorted(zone_entities(layout))), None)
        if target is None or not hass.services.has_service("mypyllant", "set_holiday"):
            if days is None:  # plain switch: no holiday service to call
                return Plan().add(sw.split(".", 1)[0], "turn_on", {"entity_id": sw})
            raise ValueError("holiday duration not supported")
        plan = Plan()
        plan.calls.append(("mypyllant", "set_holiday", {"entity_id": target, **_holiday_window(days)}))
        plan.expect.append((sw, "on", {}))
        return plan

    entity_id = body.get("entity_id")
    if not isinstance(entity_id, str):
        raise ValueError("entity_id required")
    st = hass.states.get(entity_id)
    if st is None:
        raise ValueError("unknown entity")

    if action in ("switch_on", "switch_off"):
        if entity_id not in switch_entities(layout):
            raise ValueError("entity not allowed")
        domain = entity_id.split(".", 1)[0]  # switch or input_boolean
        return Plan().add(domain, "turn_on" if action == "switch_on" else "turn_off",
                          {"entity_id": entity_id})

    if entity_id in water_heater_entities(layout):
        if action == "set_temperature":
            _check_unlocked(hass, layout)
            temp = _clamp_temperature(st, body.get("temperature"), default_step=1.0)
            return Plan().add("water_heater", "set_temperature",
                              {"entity_id": entity_id, "temperature": temp})
        if action == "set_operation_mode":
            mode = body.get("operation_mode")
            if mode not in (st.attributes.get("operation_list") or []):
                raise ValueError("mode not supported")
            _check_unlocked(hass, layout)
            return Plan().add("water_heater", "set_operation_mode",
                              {"entity_id": entity_id, "operation_mode": mode})
        raise ValueError("unknown action")

    if entity_id not in climate_entities(layout):
        raise ValueError("entity not allowed")
    if entity_id in zone_entities(layout) and action in (
        "set_temperature", "set_hvac_mode", "set_fan_mode"
    ):
        _check_unlocked(hass, layout)

    if action == "set_temperature":
        temp = _clamp_temperature(st, body.get("temperature"), default_step=0.5)
        return Plan().add("climate", "set_temperature", {"entity_id": entity_id, "temperature": temp})

    if action == "set_hvac_mode":
        mode = body.get("hvac_mode")
        if mode not in (st.attributes.get("hvac_modes") or []):
            raise ValueError("mode not supported")
        if entity_id in zone_entities(layout):
            _remember_mode(hass, entity_id, st.state, st.attributes.get("hvac_modes") or [])
        return Plan().add("climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": mode})

    if action == "set_fan_mode":
        mode = body.get("fan_mode")
        if mode not in (st.attributes.get("fan_modes") or []):
            raise ValueError("fan mode not supported")
        return Plan().add("climate", "set_fan_mode", {"entity_id": entity_id, "fan_mode": mode})

    raise ValueError("unknown action")


def _holiday_window(days: int | None) -> dict[str, str]:
    """Start/end for mypyllant.set_holiday, written in UTC.

    myPyllant sends the wall-clock time of the datetime it is given with a "Z"
    appended and no conversion. Its own default start is "now" in the home
    time zone, so in Kyiv (UTC+2) a holiday started 2 hours late. Passing the
    times in UTC makes the wall clock and the "Z" agree.
    """
    start = datetime.now(UTC).replace(second=0, microsecond=0)
    end = start + timedelta(days=days or HOLIDAY_DEFAULT_DAYS)
    return {"start": start.isoformat(), "end": end.isoformat()}


def _clamp_temperature(st, value, default_step: float) -> float:
    """Round to the entity's step and clamp to its own min/max."""
    try:
        temp = float(value)
    except (TypeError, ValueError) as err:
        raise ValueError("temperature required") from err
    if not math.isfinite(temp):
        raise ValueError("bad temperature")
    try:
        lo = float(st.attributes.get("min_temp", 7))
        hi = float(st.attributes.get("max_temp", 35))
        step = float(st.attributes.get("target_temp_step") or default_step)
    except (TypeError, ValueError) as err:
        raise ValueError("entity has no temperature limits") from err
    return round(min(max(round(temp / step) * step, lo), hi), 2)
