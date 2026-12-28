"""Read a power sensor's history from the recorder, in the form the core expects."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.components.recorder import get_instance, history
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

Reading = tuple[float, float | None]


def to_watts(state: State | None, unit: str | None = None) -> float | None:
    """The reading in W. `unit` overrides the state's own (history is read without)."""
    if state is None:
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None  # unavailable, unknown, or not a number
    unit = unit or state.attributes.get("unit_of_measurement")
    return value * 1000 if unit == "kW" else value


async def async_load_readings(hass: HomeAssistant, entity_id: str, days: float) -> list[Reading]:
    """Readings for the last `days`, with an unknown reading wherever HA went down.

    The recorder writes nothing while Home Assistant is down, so without the markers
    a pause spanning a restart would look like one long known pause.
    """
    end = dt_util.utcnow()
    start = end - timedelta(days=days)
    rec = get_instance(hass)
    states = await rec.async_add_executor_job(_states, hass, entity_id, start, end)
    stops = await rec.async_add_executor_job(_downs, hass, start)
    now = hass.states.get(entity_id)
    unit = now.attributes.get("unit_of_measurement") if now else None
    readings: list[Reading] = [(s.last_updated_timestamp, to_watts(s, unit)) for s in states]
    readings += [(t, None) for t in stops]
    readings.sort(key=lambda r: r[0])
    return readings


async def async_load_relay(hass: HomeAssistant, entity_id: str,
                           days: float) -> tuple[list[tuple[float, str]], list[float]]:
    """A relay's raw states for the last `days`, and the times HA went down."""
    end = dt_util.utcnow()
    start = end - timedelta(days=days)
    rec = get_instance(hass)
    states = await rec.async_add_executor_job(_states, hass, entity_id, start, end)
    stops = await rec.async_add_executor_job(_downs, hass, start)
    return [(s.last_updated_timestamp, s.state) for s in states], stops


def _states(hass: HomeAssistant, entity_id: str, start: datetime, end: datetime) -> list[State]:
    found = history.state_changes_during_period(
        hass, start, end, entity_id, no_attributes=True, include_start_time_state=True)
    return found.get(entity_id, [])


def _downs(hass: HomeAssistant, start: datetime) -> list[float]:
    """When Home Assistant went down, by a normal shutdown or not."""
    return sorted(_stops(hass, start) + _crashes(hass, start))


def _stops(hass: HomeAssistant, start: datetime) -> list[float]:
    """Times of homeassistant_stop events. Recorder internals, so best effort."""
    try:
        from homeassistant.components.recorder.db_schema import Events, EventTypes
        from homeassistant.components.recorder.util import session_scope

        with session_scope(hass=hass, read_only=True) as session:
            rows = (
                session.query(Events.time_fired_ts)
                .join(EventTypes, Events.event_type_id == EventTypes.event_type_id)
                .filter(EventTypes.event_type == EVENT_HOMEASSISTANT_STOP)
                .filter(Events.time_fired_ts >= start.timestamp())
                .all()
            )
        return [r[0] for r in rows]
    except Exception:  # noqa: BLE001 - learning still works, only less precisely
        _LOGGER.debug("Could not read HA stop events from the recorder", exc_info=True)
        return []


def _crashes(hass: HomeAssistant, start: datetime) -> list[float]:
    """When HA went down without a stop event: a crash, a power cut, a killed VM.

    The recorder closes such a run at the next start, so the last state saved before
    that is the best record of when it went down. Recorder internals, best effort.
    """
    try:
        from homeassistant.components.recorder.db_schema import RecorderRuns, States
        from homeassistant.components.recorder.models import process_timestamp
        from homeassistant.components.recorder.util import session_scope
        from sqlalchemy import func, or_

        this_start = get_instance(hass).recorder_runs_manager.recording_start
        downs: list[float] = []
        with session_scope(hass=hass, read_only=True) as session:
            # The run before this one may not be closed yet this early in the start.
            runs = (
                session.query(RecorderRuns.end)
                .filter(or_(RecorderRuns.closed_incorrect.is_(True), RecorderRuns.end.is_(None)))
                .filter(RecorderRuns.start < this_start)
                .filter(or_(RecorderRuns.end.is_(None), RecorderRuns.end >= start))
                .all()
            )
            for (end,) in runs:
                back = process_timestamp(end) if end else this_start
                last = (
                    session.query(func.max(States.last_updated_ts))
                    .filter(States.last_updated_ts < back.timestamp())
                    .scalar()
                )
                if last is not None:
                    downs.append(last)
        return downs
    except Exception:  # noqa: BLE001 - learning still works, only less precisely
        _LOGGER.debug("Could not read unclean shutdowns from the recorder", exc_info=True)
        return []
