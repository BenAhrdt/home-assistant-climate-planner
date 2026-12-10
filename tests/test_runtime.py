import asyncio
import tempfile
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import UnitOfTemperature

import custom_components.climate_planner.runtime as runtime_module
from custom_components.climate_planner.const import (
    CONF_HOLIDAY_REGION,
    CONF_WINDOW_LABEL,
    SERVICE_APPLY_ENABLED_MATCHING,
    SERVICE_APPLY_ENABLED_MODE_MATCHING,
    SERVICE_APPLY_MATCHED,
)
from custom_components.climate_planner.runtime import PlannerRuntime

ZONE = ZoneInfo("Europe/Berlin")


class FakeStore:
    values = {}

    def __init__(self, _hass, _version, key, **_kwargs):
        self.key = key

    async def async_load(self):
        return deepcopy(type(self).values.get(self.key))

    async def async_save(self, value):
        type(self).values[self.key] = deepcopy(value)


class FakeStates:
    def __init__(self):
        self.values = {}

    def get(self, entity_id):
        return self.values.get(entity_id)

    def async_all(self, domain):
        return [
            state
            if hasattr(state, "entity_id")
            else SimpleNamespace(
                entity_id=entity_id,
                state=state.state,
                attributes=getattr(state, "attributes", {}),
            )
            for entity_id, state in self.values.items()
            if entity_id.startswith(f"{domain}.")
        ]


class FakeServices:
    def __init__(self):
        self.calls = []
        self.error = None

    async def async_call(self, domain, service, data, *, target, blocking):
        if self.error:
            raise self.error
        self.calls.append((domain, service, data, target, blocking))


class FakeBus:
    def __init__(self):
        self.events = []

    def async_listen(self, *_args, **_kwargs):
        return lambda: None

    def async_fire(self, event, data):
        self.events.append((event, data))


class FakeEntityRegistry:
    def async_get(self, _entity_id):
        return None


class FakeHass:
    def __init__(self):
        self.config = SimpleNamespace(
            config_dir=tempfile.mkdtemp(prefix="climate-planner-tests-"),
            time_zone="Europe/Berlin",
            units=SimpleNamespace(temperature_unit=UnitOfTemperature.CELSIUS),
        )
        self.data = {}
        self.states = FakeStates()
        self.services = FakeServices()
        self.bus = FakeBus()


def planner_payload():
    return {
        "modes": [{"id": "mode_home", "name": "Home", "target_temperature": 21}],
        "schedules": [
            {
                "id": "schedule_living",
                "name": "Living",
                "climate_entity_id": "climate.living",
                "enabled": True,
                "assignments": [
                    {
                        "id": "assignment_home",
                        "mode_id": "mode_home",
                        "enabled": True,
                        "weekday_rules": {
                            "monday": ["00:00"],
                            "tuesday": ["00:00"],
                            "wednesday": ["00:00"],
                            "thursday": ["00:00"],
                            "friday": ["00:00"],
                            "saturday": ["00:00"],
                            "sunday": ["00:00"],
                        },
                    }
                ],
            }
        ],
    }


@pytest.fixture
def fake_runtime(monkeypatch):
    FakeStore.values = {}
    monkeypatch.setattr(runtime_module, "Store", FakeStore)
    monkeypatch.setattr(
        runtime_module.er,
        "async_get",
        lambda _hass: FakeEntityRegistry(),
    )
    monkeypatch.setattr(
        runtime_module,
        "async_track_point_in_time",
        lambda *_args, **_kwargs: lambda: None,
    )
    monkeypatch.setattr(
        runtime_module,
        "async_track_state_change_event",
        lambda *_args, **_kwargs: lambda: None,
    )
    monkeypatch.setattr(
        runtime_module,
        "async_call_later",
        lambda *_args, **_kwargs: lambda: None,
    )
    return FakeHass()


@pytest.mark.asyncio
async def test_initial_evaluation_applies_temperature_once(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert len(fake_runtime.services.calls) == 1
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    assert fake_runtime.services.calls[-1][3] == {"entity_id": "climate.living"}
    assert runtime._last_activated["schedule_living"]["mode_id"] == "mode_home"
    assert runtime._last_activated["schedule_living"]["target_temperature"] == 21.0
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_lower_priority_phase_does_not_reapply_active_high_priority_mode(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["modes"] = [
        {"id": "mode_low", "name": "Low", "target_temperature": 19, "priority": 0},
        {"id": "mode_high", "name": "High", "target_temperature": 18, "priority": 10},
    ]
    payload["schedules"][0]["assignments"] = [
        {
            "id": "assignment_high",
            "mode_id": "mode_high",
            "enabled": True,
            "weekday_rules": {
                day: ["00:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
        },
        {
            "id": "assignment_low",
            "mode_id": "mode_low",
            "enabled": True,
            "weekday_rules": {"monday": ["21:45"]},
        },
    ]
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 9, 8, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert fake_runtime.services.calls[-1][2]["temperature"] == 18.0

    fake_runtime.services.calls.clear()
    runtime._now = lambda: datetime(2026, 11, 9, 21, 46, tzinfo=ZONE)
    await runtime.async_evaluate()

    assert fake_runtime.services.calls == []
    assert (await runtime.snapshot())["next_events"]["schedule_living"] is None
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_manual_high_priority_mode_hides_ineffective_next_phase(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["modes"] = [
        {"id": "mode_play", "name": "Spielen", "target_temperature": 21.5, "priority": 0},
        {
            "id": "mode_absence",
            "name": "Absenken bei Abwesenheit",
            "target_temperature": 18.5,
            "priority": 100,
        },
    ]
    every_day = {
        day: ["01:00"]
        for day in (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        )
    }
    payload["schedules"][0]["assignments"] = [
        {
            "id": "assignment_absence",
            "mode_id": "mode_absence",
            "enabled": True,
            "weekday_rules": every_day,
        },
        {
            "id": "assignment_play",
            "mode_id": "mode_play",
            "enabled": True,
            "weekday_rules": {"monday": ["09:00"]},
        },
    ]
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 9, 7, 51, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_activate_mode("schedule_living", "mode_absence", "assignment_absence")

    snapshot = await runtime.snapshot()
    assert snapshot["next_events"]["schedule_living"] is None
    assert snapshot["next_event_modes"]["schedule_living"] is None
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_labelled_window_is_matched_by_area_and_debounced(fake_runtime, monkeypatch):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    fake_runtime.states.values["climate.bedroom"] = SimpleNamespace(state="heat")
    fake_runtime.states.values["binary_sensor.living_window"] = SimpleNamespace(
        entity_id="binary_sensor.living_window", state="off"
    )
    entries = {
        "climate.living": SimpleNamespace(area_id="living", device_id=None, labels=set()),
        "climate.bedroom": SimpleNamespace(area_id="bedroom", device_id=None, labels=set()),
        "binary_sensor.living_window": SimpleNamespace(
            area_id="living", device_id=None, labels={"fenster"}
        ),
    }
    monkeypatch.setattr(
        runtime_module.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=entries.get),
    )
    monkeypatch.setattr(
        runtime_module.dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: None),
    )
    monkeypatch.setattr(
        runtime_module,
        "async_track_state_change_event",
        lambda *_args, **_kwargs: lambda: None,
    )
    delayed = []

    def fake_call_later(_hass, delay, callback):
        delayed.append((delay, callback))
        return lambda: None

    monkeypatch.setattr(runtime_module, "async_call_later", fake_call_later)

    async def no_climate_entities():
        return []

    payload = planner_payload()
    payload["schedules"][0].update(
        {
            "climate_entity_ids": ["climate.living", "climate.bedroom"],
            "window_open_temperature": 18.5,
            "window_open_delay_seconds": 60,
        }
    )
    payload["schedules"][0].pop("climate_entity_id")
    runtime = PlannerRuntime(fake_runtime, "entry", options={CONF_WINDOW_LABEL: "fenster"})
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0

    fake_runtime.states.values["binary_sensor.living_window"].state = "on"
    await runtime._async_window_state_changed(
        SimpleNamespace(data={"entity_id": "binary_sensor.living_window"})
    )
    assert delayed[-1][0] == 60
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    monkeypatch.setattr(runtime, "_async_climate_entities", no_climate_entities)
    snapshot = await runtime.snapshot()
    assert snapshot["window_pending"]["schedule_living"]["open_entity_ids"] == ["climate.living"]
    assert (
        snapshot["window_pending"]["schedule_living"]["due_at"] > datetime.now(tz=ZONE).timestamp()
    )
    assert snapshot["window_pending"]["schedule_living"]["remaining_seconds"] > 0
    await delayed[-1][1](datetime.now(tz=ZONE))
    assert {call[2]["temperature"] for call in fake_runtime.services.calls[-2:]} == {18.5, 21.0}
    assert runtime._window_overrides["schedule_living"]["climate.living"] is True
    assert "climate.bedroom" not in runtime._window_overrides["schedule_living"]

    fake_runtime.states.values["binary_sensor.living_window"].state = "unavailable"
    await runtime._async_window_state_changed(
        SimpleNamespace(data={"entity_id": "binary_sensor.living_window"})
    )
    assert runtime._window_overrides["schedule_living"]["climate.living"] is True

    fake_runtime.states.values["binary_sensor.living_window"].state = "off"
    await runtime._async_window_state_changed(
        SimpleNamespace(data={"entity_id": "binary_sensor.living_window"})
    )
    assert delayed[-1][0] == 5
    await delayed[-1][1](datetime.now(tz=ZONE))
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    await runtime.async_set_window_open_enabled("schedule_living", False)
    assert runtime.data["schedules"][0]["window_open_enabled"] is False
    assert runtime._window_target_entities == {}
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_already_open_window_uses_open_delay_after_tracking_refresh(
    fake_runtime, monkeypatch
):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    fake_runtime.states.values["binary_sensor.living_window"] = SimpleNamespace(
        entity_id="binary_sensor.living_window", state="on"
    )
    entries = {
        "climate.living": SimpleNamespace(area_id="living", device_id=None, labels=set()),
        "binary_sensor.living_window": SimpleNamespace(
            area_id="living", device_id=None, labels={"fenster"}
        ),
    }
    monkeypatch.setattr(
        runtime_module.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=entries.get),
    )
    monkeypatch.setattr(
        runtime_module.dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: None),
    )
    monkeypatch.setattr(
        runtime_module,
        "async_track_state_change_event",
        lambda *_args, **_kwargs: lambda: None,
    )
    delayed = []

    def fake_call_later(_hass, delay, callback):
        delayed.append((delay, callback))
        return lambda: None

    monkeypatch.setattr(runtime_module, "async_call_later", fake_call_later)
    payload = planner_payload()
    payload["schedules"][0]["window_open_delay_seconds"] = 60
    runtime = PlannerRuntime(fake_runtime, "entry", options={CONF_WINDOW_LABEL: "fenster"})

    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    assert delayed[-1][0] == 60
    pending_callback = delayed[-1][1]
    await runtime._async_refresh_window_tracking()
    assert delayed[-1][1] is pending_callback
    assert len(delayed) == 1
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    await delayed[-1][1](datetime.now(tz=ZONE))
    assert fake_runtime.services.calls[-1][2]["temperature"] == 18.5
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_service_temperature_uses_home_assistant_unit(fake_runtime):
    fake_runtime.config.units.temperature_unit = UnitOfTemperature.FAHRENHEIT
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert fake_runtime.services.calls[-1][2]["temperature"] == pytest.approx(69.8)
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_unavailable_climate_does_not_abort(fake_runtime):
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert fake_runtime.services.calls == []
    assert runtime._last_activated == {}
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_unavailable_climate_retries_until_entity_is_available(fake_runtime, monkeypatch):
    delayed = []

    def fake_call_later(_hass, delay, callback):
        delayed.append((delay, callback))
        return lambda: None

    monkeypatch.setattr(runtime_module, "async_call_later", fake_call_later)
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    assert [delay for delay, _callback in delayed] == [10]
    assert fake_runtime.services.calls == []
    assert runtime._applied["schedule_living"] is None

    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    await delayed[-1][1](datetime.now(tz=ZONE))

    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    assert runtime._availability_retry_unsub is None
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_unavailable_climate_retry_window_is_bounded(fake_runtime, monkeypatch):
    delayed = []

    def fake_call_later(_hass, delay, callback):
        delayed.append((delay, callback))
        return lambda: None

    monkeypatch.setattr(runtime_module, "async_call_later", fake_call_later)
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    index = 0
    while index < len(delayed):
        callback = delayed[index][1]
        index += 1
        await callback(datetime.now(tz=ZONE))

    assert [delay for delay, _callback in delayed] == [10, 20, 30, 30]
    assert runtime._availability_retry_unsub is None
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_climate_becoming_available_reapplies_pending_mode(fake_runtime):
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    await runtime._async_climate_entity_state_changed(
        SimpleNamespace(
            data={
                "entity_id": "climate.living",
                "old_state": SimpleNamespace(state="unavailable"),
                "new_state": SimpleNamespace(state="heat"),
            }
        )
    )

    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_explicit_activation_reasserts_and_records_unchanged_mode(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert len(fake_runtime.services.calls) == 1

    await runtime.async_activate_mode("schedule_living", "mode_home")

    assert len(fake_runtime.services.calls) == 2
    assert runtime._last_activated["schedule_living"]["mode_name"] == "Home"
    assert runtime._last_activated["schedule_living"]["assignment_id"] == "assignment_home"
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_snapshot_marks_planner_temperature_while_service_is_pending(
    fake_runtime, monkeypatch
):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    runtime = PlannerRuntime(fake_runtime, "entry")

    async def no_climate_entities():
        return []

    monkeypatch.setattr(runtime, "_async_climate_entities", no_climate_entities)
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    service_started = asyncio.Event()
    release_service = asyncio.Event()
    original_async_call = fake_runtime.services.async_call

    async def delayed_async_call(domain, service, data, *, target, blocking):
        service_started.set()
        await release_service.wait()
        await original_async_call(domain, service, data, target=target, blocking=blocking)

    fake_runtime.services.async_call = delayed_async_call
    activation = asyncio.create_task(runtime.async_activate_mode("schedule_living", "mode_home"))
    await service_started.wait()

    snapshot = await runtime.snapshot()

    assert snapshot["pending_activations"] == {"schedule_living": {"climate.living": 21.0}}
    release_service.set()
    await activation
    assert (await runtime.snapshot())["pending_activations"] == {}
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_store_persists_validated_planner(fake_runtime):
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_shutdown()
    restored = PlannerRuntime(fake_runtime, "entry")
    await restored.async_start()
    assert restored.data["modes"][0]["name"] == "Home"
    assert restored.data["schedules"][0]["climate_entity_ids"] == ["climate.living"]
    await restored.async_shutdown()


@pytest.mark.asyncio
async def test_last_activated_mode_survives_restart_for_paused_schedule(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_set_schedule_enabled("schedule_living", False)
    calls_before_restart = len(fake_runtime.services.calls)
    await runtime.async_shutdown()

    restored = PlannerRuntime(fake_runtime, "entry")
    await restored.async_start()

    assert restored.data["schedules"][0]["enabled"] is False
    assert restored._last_activated["schedule_living"]["mode_id"] == "mode_home"
    assert len(fake_runtime.services.calls) == calls_before_restart
    await restored.async_shutdown()


@pytest.mark.asyncio
async def test_service_error_is_logged_and_does_not_raise(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    fake_runtime.services.error = RuntimeError("boom")
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_central_mode_temperature_change_reapplies_active_mode(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    changed = planner_payload()
    changed["modes"][0]["target_temperature"] = 22
    await runtime.async_replace(
        {**changed, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert [call[2]["temperature"] for call in fake_runtime.services.calls] == [21.0, 22.0]
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_manual_assignment_activation_uses_phase_temperature_override(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["assignments"][0]["weekday_rules"]["monday"] = [
        {"id": "phase_home", "time": "00:00", "target_temperature": 22.5}
    ]
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 16, 12, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    fake_runtime.services.calls.clear()

    await runtime.async_activate_mode("schedule_living", "mode_home", "assignment_home")

    assert fake_runtime.services.calls[-1][2]["temperature"] == 22.5
    assert runtime._last_activated["schedule_living"]["target_temperature"] == 22.5
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_multiple_climate_entities_receive_same_temperature(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    fake_runtime.states.values["climate.bedroom"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    schedule = payload["schedules"][0]
    schedule.pop("climate_entity_id")
    schedule["climate_entity_ids"] = ["climate.living", "climate.bedroom"]
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert fake_runtime.services.calls[-1][3] == {
        "entity_id": ["climate.living", "climate.bedroom"]
    }
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_manual_mode_activation_overrides_schedule_until_next_event(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["modes"].append({"id": "mode_away", "name": "Away", "target_temperature": 17})
    payload["schedules"][0]["assignments"].append(
        {
            "id": "assignment_away",
            "mode_id": "mode_away",
            "enabled": False,
            "weekday_rules": {
                day: ["12:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_activate_mode("schedule_living", "mode_away")
    assert runtime.active["schedule_living"] is not None
    assert runtime.active["schedule_living"].mode["id"] == "mode_away"
    assert runtime._manual_overrides["schedule_living"]["mode_id"] == "mode_away"
    assert runtime._manual_overrides["schedule_living"]["assignment_id"] == "assignment_away"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 17.0
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_manual_mode_activation_is_allowed_when_schedule_is_paused(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["enabled"] = False
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert fake_runtime.services.calls == []

    await runtime.async_activate_mode("schedule_living", "mode_home")

    assert runtime.active["schedule_living"].mode["id"] == "mode_home"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0

    await runtime.async_set_schedule_enabled("schedule_living", True)

    assert "schedule_living" not in runtime._manual_overrides
    assert len(fake_runtime.services.calls) == 2
    assert runtime._last_activated["schedule_living"]["mode_id"] == "mode_home"
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_continuous_assignment_manual_activation_uses_local_temperature(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["enabled"] = False
    payload["schedules"][0]["assignments"][0].update(
        {"continuous": True, "target_temperature": 22, "weekday_rules": {}}
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    await runtime.async_activate_mode("schedule_living", "mode_home")

    assert fake_runtime.services.calls[-1][2]["temperature"] == 22.0
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_enabling_assignment_clears_manual_override_and_reselects_mode(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["modes"].append(
        {"id": "mode_off", "name": "Off", "target_temperature": 18.5, "priority": 100}
    )
    payload["schedules"][0]["assignments"].append(
        {
            "id": "assignment_off",
            "mode_id": "mode_off",
            "enabled": False,
            "weekday_rules": {
                day: ["01:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 16, 20, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_activate_mode("schedule_living", "mode_home")
    fake_runtime.services.calls.clear()

    changed = deepcopy(runtime.data)
    changed["schedules"][0]["assignments"][1]["enabled"] = True
    await runtime.async_replace(
        {**changed, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    assert "schedule_living" not in runtime._manual_overrides
    assert runtime.active["schedule_living"].mode["id"] == "mode_off"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 18.5
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_panel_reactivation_clears_override_and_applies_current_schedule(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["enabled"] = False
    payload["modes"].append({"id": "mode_away", "name": "Away", "target_temperature": 17})
    payload["schedules"][0]["assignments"].append(
        {
            "id": "assignment_away",
            "mode_id": "mode_away",
            "enabled": False,
            "weekday_rules": {"monday": ["12:00"]},
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_activate_mode("schedule_living", "mode_away")
    assert runtime._last_activated["schedule_living"]["mode_id"] == "mode_away"

    changed = deepcopy(payload)
    changed["schedules"][0]["enabled"] = True
    await runtime.async_replace(
        {**changed, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    assert "schedule_living" not in runtime._manual_overrides
    assert runtime._last_activated["schedule_living"]["mode_id"] == "mode_home"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_entity_enable_mutations_persist_per_plan(fake_runtime):
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**planner_payload(), "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_set_assignment_enabled("schedule_living", "assignment_home", False)
    assert runtime.data["schedules"][0]["assignments"][0]["enabled"] is False
    await runtime.async_set_schedule_enabled("schedule_living", False)
    assert runtime.data["schedules"][0]["enabled"] is False
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_auto_dates_apply_in_order_and_manual_toggle_remains_independent(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["assignments"][0].update(
        {
            "auto_rules": [
                {"id": "off", "action": "off", "kind": "date", "date": "2026-11-10"},
                {"id": "on", "action": "on", "kind": "date", "date": "2026-11-20"},
            ]
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 15, 12, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    assignment_value = runtime.data["schedules"][0]["assignments"][0]
    assert assignment_value["enabled"] is False
    assert runtime._auto_date_actions["assignment_home"] == "auto_rule:off:off:2026-11-10"

    await runtime.async_set_assignment_enabled("schedule_living", "assignment_home", True)
    assert runtime.data["schedules"][0]["assignments"][0]["enabled"] is True

    runtime._now = lambda: datetime(2026, 11, 21, 12, tzinfo=ZONE)
    await runtime.async_evaluate()
    assert runtime.data["schedules"][0]["assignments"][0]["enabled"] is True
    assert runtime._auto_date_actions["assignment_home"] == "auto_rule:on:on:2026-11-20"

    await runtime.async_set_assignment_enabled("schedule_living", "assignment_home", False)
    assert runtime.data["schedules"][0]["assignments"][0]["enabled"] is False
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_manual_enable_reactivates_continuous_assignment_after_auto_off(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    assignment_value = payload["schedules"][0]["assignments"][0]
    assignment_value.update(
        {
            "enabled": True,
            "continuous": True,
            "weekday_rules": {"monday": ["23:00"]},
            "auto_rules": [
                {
                    "id": "cycle",
                    "name": "Cycle",
                    "kind": "date",
                    "date": "2026-11-10",
                    "actions": {
                        "on": {"time": "09:00"},
                        "off": {"time": "18:00"},
                    },
                }
            ],
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 10, 20, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    assert runtime.data["schedules"][0]["assignments"][0]["enabled"] is False
    assert runtime.active["schedule_living"] is None
    fake_runtime.services.calls.clear()

    await runtime.async_set_assignment_enabled("schedule_living", "assignment_home", True)

    assert runtime.active["schedule_living"] is not None
    assert runtime.active["schedule_living"].mode["id"] == "mode_home"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0

    await runtime.async_set_assignment_enabled("schedule_living", "assignment_home", False)

    assert runtime.active["schedule_living"] is None
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_manual_mode_activation_applies_paused_plan_and_assignment(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["enabled"] = False
    payload["modes"] = [{"id": "mode_off", "name": "Off", "target_temperature": 18.5}]
    payload["schedules"][0]["assignments"] = [
        {
            "id": "assignment_off",
            "mode_id": "mode_off",
            "enabled": False,
            "weekday_rules": {
                day: ["01:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
        }
    ]
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 16, 20, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    fake_runtime.services.calls.clear()

    await runtime.async_activate_mode("schedule_living", "mode_off", "assignment_off")

    assert runtime.active["schedule_living"].mode["id"] == "mode_off"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 18.5
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_auto_priority_mode_waits_for_daily_phase_and_returns_after_auto_off(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["modes"].append(
        {"id": "mode_birthday", "name": "Birthday", "target_temperature": 22, "priority": 10}
    )
    payload["schedules"][0]["assignments"].append(
        {
            "id": "assignment_birthday",
            "mode_id": "mode_birthday",
            "enabled": False,
            "weekday_rules": {
                day: ["07:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
            "auto_rules": [
                {
                    "id": "birthday-window",
                    "kind": "date",
                    "name": "Birthday",
                    "actions": {
                        "on": {"time": "06:00"},
                        "off": {"time": "21:30"},
                    },
                    "date": "2026-11-20",
                }
            ],
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    runtime._now = lambda: datetime(2026, 11, 20, 6, 30, tzinfo=ZONE)
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )

    assert runtime.active["schedule_living"].mode["id"] == "mode_home"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0

    runtime._now = lambda: datetime(2026, 11, 20, 7, 0, tzinfo=ZONE)
    await runtime.async_evaluate()
    assert runtime.active["schedule_living"].mode["id"] == "mode_birthday"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 22.0

    runtime._now = lambda: datetime(2026, 11, 20, 21, 31, tzinfo=ZONE)
    await runtime.async_evaluate()
    assert runtime.active["schedule_living"].mode["id"] == "mode_home"
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_duplicate_mode_assignments_can_be_activated_independently(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["assignments"].append(
        {
            "id": "assignment_home_late",
            "mode_id": "mode_home",
            "enabled": False,
            "weekday_rules": {
                day: ["18:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_activate_mode("schedule_living", "mode_home", "assignment_home_late")
    assert runtime._manual_overrides["schedule_living"]["assignment_id"] == "assignment_home_late"
    assert runtime.active["schedule_living"].assignment["id"] == "assignment_home_late"
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_apply_matching_actions_follow_enable_switch_semantics(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["enabled"] = False
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    fake_runtime.services.calls.clear()
    assert (
        await runtime.async_apply_matching(SERVICE_APPLY_ENABLED_MATCHING, "schedule_living")
    ) == 0
    assert fake_runtime.services.calls == []
    assert (
        await runtime.async_apply_matching(SERVICE_APPLY_ENABLED_MODE_MATCHING, "schedule_living")
    ) == 1
    assert len(fake_runtime.services.calls) == 1
    assert runtime.active["schedule_living"].mode["id"] == "mode_home"
    assert (await runtime.async_apply_matching(SERVICE_APPLY_MATCHED, "schedule_living")) == 1
    assert len(fake_runtime.services.calls) == 2
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_apply_matching_uses_priority_after_applying_enable_filters(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["enabled"] = False
    payload["modes"].append(
        {"id": "mode_away", "name": "Away", "target_temperature": 17, "priority": 10}
    )
    payload["schedules"][0]["assignments"].append(
        {
            "id": "assignment_away",
            "mode_id": "mode_away",
            "enabled": False,
            "weekday_rules": {
                day: ["00:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    fake_runtime.services.calls.clear()

    assert (
        await runtime.async_apply_matching(SERVICE_APPLY_ENABLED_MODE_MATCHING, "schedule_living")
    ) == 1
    assert fake_runtime.services.calls[-1][2]["temperature"] == 21.0

    assert (await runtime.async_apply_matching(SERVICE_APPLY_MATCHED, "schedule_living")) == 1
    assert fake_runtime.services.calls[-1][2]["temperature"] == 17.0
    assert runtime.active["schedule_living"].mode["id"] == "mode_away"
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_pausing_a_plan_assignment_does_not_cancel_manual_override(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["modes"].append({"id": "mode_away", "name": "Away", "target_temperature": 17})
    payload["schedules"][0]["assignments"].append(
        {
            "id": "assignment_away",
            "mode_id": "mode_away",
            "enabled": True,
            "weekday_rules": {
                day: ["12:00"]
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            },
        }
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    await runtime.async_activate_mode("schedule_living", "mode_away")
    changed = deepcopy(payload)
    changed["schedules"][0]["assignments"][1]["enabled"] = False
    await runtime.async_replace(
        {**changed, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert runtime._manual_overrides["schedule_living"]["mode_id"] == "mode_away"
    assert runtime.active["schedule_living"].mode["id"] == "mode_away"
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_phase_temperature_override_is_applied(fake_runtime):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(state="heat")
    payload = planner_payload()
    payload["schedules"][0]["assignments"][0]["weekday_rules"] = {
        day: [{"id": f"phase_warm_{day}", "time": "00:00", "target_temperature": 22}]
        for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    }
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    await runtime.async_replace(
        {**payload, "revision": runtime.data["revision"]}, runtime.data["revision"]
    )
    assert fake_runtime.services.calls[-1][2]["temperature"] == 22.0
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_snapshot_includes_integration_area_and_device_labels(fake_runtime, monkeypatch):
    fake_runtime.states.values["climate.living"] = SimpleNamespace(
        entity_id="climate.living",
        state="heat",
        attributes={
            "friendly_name": "Living climate",
            "current_temperature": 20.5,
            "temperature": 21.0,
            "target_temperature": 20.0,
            "target_temperature_set": 21.5,
            "target_temperature_status": 20.5,
        },
    )
    entity_entry = SimpleNamespace(platform="demo", device_id="device_1", area_id=None, name=None)
    device_entry = SimpleNamespace(
        name_by_user="Living thermostat", name="Thermostat", area_id="living_room"
    )
    monkeypatch.setattr(
        runtime_module.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _entity_id: entity_entry),
    )
    monkeypatch.setattr(
        runtime_module.dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: device_entry),
    )
    monkeypatch.setattr(
        runtime_module.ar,
        "async_get",
        lambda _hass: SimpleNamespace(
            async_get_area=lambda _area_id: SimpleNamespace(name="Living room")
        ),
    )
    monkeypatch.setattr(
        runtime_module,
        "async_get_integrations",
        lambda _hass, _domains: _integration_result(),
    )
    runtime = PlannerRuntime(fake_runtime, "entry")
    await runtime.async_start()
    snapshot = await runtime.snapshot()
    assert snapshot["last_activated"] == {}
    assert snapshot["climate_entities"] == [
        {
            "entity_id": "climate.living",
            "label": "Demo Integration · Living thermostat · Living climate",
            "name": "Living climate",
            "device_name": "Living thermostat",
            "area_name": "Living room",
            "integration": "Demo Integration",
            "current_temperature": 20.5,
            "target_temperature": 21.0,
        }
    ]
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_snapshot_includes_window_label_names(fake_runtime, monkeypatch):
    monkeypatch.setattr(
        runtime_module.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _entity_id: None),
    )
    monkeypatch.setattr(
        runtime_module.dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: None),
    )
    monkeypatch.setattr(
        runtime_module.ar,
        "async_get",
        lambda _hass: SimpleNamespace(async_get_area=lambda _area_id: None),
    )
    monkeypatch.setattr(
        runtime_module.lr,
        "async_get",
        lambda _hass: SimpleNamespace(
            async_entries=lambda: [
                SimpleNamespace(
                    label_id="window_contacts",
                    name="Fensterkontakte",
                    description="Fensterkontakte",
                    color="#e91e63",
                    icon="mdi:window-open",
                )
            ]
        ),
    )
    runtime = PlannerRuntime(
        fake_runtime,
        "entry",
        options={CONF_WINDOW_LABEL: "window_contacts", CONF_HOLIDAY_REGION: "sn"},
    )
    await runtime.async_start()

    snapshot = await runtime.snapshot()

    assert snapshot["window_label"] == "window_contacts"
    assert snapshot["holiday_region"] == "sn"
    assert "reformation_day" in snapshot["available_holidays"]
    assert "epiphany" not in snapshot["available_holidays"]
    assert snapshot["window_label_name"] == "Fensterkontakte"
    assert snapshot["window_labels"] == [
        {
            "id": "window_contacts",
            "name": "Fensterkontakte",
            "description": "Fensterkontakte",
            "color": "#e91e63",
            "icon": "mdi:window-open",
        }
    ]
    await runtime.async_shutdown()


async def _integration_result():
    return {"demo": SimpleNamespace(manifest={"name": "Demo Integration"})}
