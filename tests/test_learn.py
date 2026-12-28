"""Reading history from the recorder: when Home Assistant was down."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import RecorderRuns, States, StatesMeta
from homeassistant.components.recorder.util import session_scope
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.appliance_guard.detector import DeviceConfig, DeviceDetector, Profile
from custom_components.appliance_guard.learn import async_load_readings, async_load_relay
from custom_components.appliance_guard.model import Model

POWER = "sensor.fridge_power"
OTHER = "sensor.something_else"
RELAY = "switch.fridge"
MIN = 60.0


@pytest.fixture(autouse=True)
def auto_enable(recorder_mock, enable_custom_integrations):
    yield


async def _crash(hass: HomeAssistant, *, closed: bool) -> dict[str, float]:
    """The night of 2026-12-28, ending now: the fridge stops, 44 min later the host
    kills Home Assistant, and it is started again 7.6 h after that."""
    back = get_instance(hass).recorder_runs_manager.recording_start - timedelta(seconds=1)
    b = back.timestamp()
    t = {"run": b - 528 * MIN, "idle": b - 500 * MIN, "crash": b - 456 * MIN, "back": b}

    def write() -> None:
        with session_scope(hass=hass) as session:
            rows = {POWER: [(t["run"], "90"), (t["idle"], "0"), (b + 0.5, "0")],
                    OTHER: [(t["crash"], "21")],
                    RELAY: [(t["run"], "on"), (b + 0.5, "on")]}
            if not closed:  # read before this start has saved anything
                rows = {e: [r for r in rs if r[0] < b] for e, rs in rows.items()}
            for entity, states in rows.items():
                meta = StatesMeta(entity_id=entity)
                session.add(meta)
                session.flush()
                session.add_all(States(metadata_id=meta.metadata_id, state=v,
                                       last_updated_ts=ts) for ts, v in states)
            session.add(RecorderRuns(start=back - timedelta(days=1),
                                     end=back if closed else None,
                                     closed_incorrect=closed, created=back))

    await get_instance(hass).async_add_executor_job(write)
    return t


async def test_a_crash_is_unknown_time_from_the_last_state_saved(hass: HomeAssistant):
    t = await _crash(hass, closed=True)
    readings = await async_load_readings(hass, POWER, 10)
    assert [ts for ts, w in readings if w is None] == [pytest.approx(t["crash"], abs=1)]
    _, downs = await async_load_relay(hass, RELAY, 10)
    assert downs == [pytest.approx(t["crash"], abs=1)]


async def test_a_crashed_run_the_recorder_has_not_closed_yet_counts(hass: HomeAssistant):
    t = await _crash(hass, closed=False)
    _, downs = await async_load_relay(hass, RELAY, 10)
    assert downs == [pytest.approx(t["crash"], abs=1)]


async def test_the_running_session_is_not_a_crash(hass: HomeAssistant):
    hass.states.async_set(POWER, "90")
    await async_wait_recording_done(hass)
    readings = await async_load_readings(hass, POWER, 10)
    assert readings and all(w is not None for _, w in readings)


async def test_a_night_down_after_a_crash_is_not_a_fridge_that_wont_start(hass: HomeAssistant):
    t = await _crash(hass, closed=True)
    model = Model(idle_w=0, run_w=90, threshold_w=45, runs=100,
                  max_pause_s=61 * MIN, p99_pause_s=60 * MIN)
    det = DeviceDetector(DeviceConfig("Fridge", Profile.CYCLING, critical=True), model)
    for ts, watts in await async_load_readings(hass, POWER, 10):
        assert det.feed(ts, watts) == []
    assert det.tick(t["back"] + 2 * MIN) == []
    # Still not starting: the time seen idle, 44 min before and 60 after, does count.
    found = det.tick(t["back"] + 60 * MIN)
    assert [f.check for f in found] == ["N2"]
    assert "no start for 104 min" in found[0].summary
