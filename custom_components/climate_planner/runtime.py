"""Persistent planner runtime and one-shot climate service application."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from typing import Any

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_FRIENDLY_NAME,
    ATTR_TEMPERATURE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integrations
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_HOLIDAY_REGION,
    CONF_WINDOW_LABEL,
    DEFAULT_HOLIDAY_REGION,
    DEFAULT_WINDOW_OPEN_TEMPERATURE,
    EVENT_UPDATED,
    HOLIDAY_REGIONS,
    RUNTIME_STORAGE_KEY,
    SERVICE_APPLY_ENABLED_MATCHING,
    SERVICE_APPLY_ENABLED_MODE_MATCHING,
    SERVICE_APPLY_MATCHED,
    SERVICE_SET_TEMPERATURE,
    STORAGE_KEY,
    STORAGE_VERSION,
    WINDOW_CLOSE_DELAY_SECONDS,
    WINDOW_OPEN_DELAY_SECONDS,
)
from .engine import (
    ActiveMatch,
    assignment_target_temperature,
    available_holiday_ids,
    latest_assignment_phase,
    latest_auto_event,
    next_activation,
    next_auto_date,
    next_effective_activation,
    next_effective_transition,
    select_active_mode,
    week_view,
)
from .models import (
    InvalidData,
    RevisionConflict,
    clone_planner,
    empty_planner,
    migrate_storage,
    validate_planner,
)

_LOGGER = logging.getLogger(__name__)

# Keep startup recovery bounded without making the planner depend on a
# particular climate integration. The total retry window is 90 seconds.
CLIMATE_AVAILABILITY_RETRY_DELAYS = (10, 20, 30, 30)


class PlannerRuntime:
    """Own the authoritative planner document and its scheduled evaluation."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._config_entry = config_entry
        self._window_label = str((options or {}).get(CONF_WINDOW_LABEL) or "").strip()
        configured_region = str((options or {}).get(CONF_HOLIDAY_REGION) or "").strip()
        self._holiday_region = (
            configured_region if configured_region in HOLIDAY_REGIONS else DEFAULT_HOLIDAY_REGION
        )
        self.store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, atomic_writes=True
        )
        self.runtime_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, RUNTIME_STORAGE_KEY, atomic_writes=True
        )
        self.data: dict[str, Any] = empty_planner()
        self.active: dict[str, ActiveMatch | None] = {}
        self._manual_overrides: dict[str, dict[str, Any]] = {}
        self._auto_date_actions: dict[str, str] = {}
        self._applied: dict[str, tuple | None] = {}
        self._last_activated: dict[str, dict[str, Any]] = {}
        self._pending_activations: dict[str, dict[str, float]] = {}
        self._timer_unsub = None
        self._window_unsub = None
        self._climate_unsub = None
        self._window_registry_unsubs = []
        self._window_entity_targets: dict[str, set[tuple[str, str]]] = {}
        self._window_target_entities: dict[tuple[str, str], set[str]] = {}
        self._window_overrides: dict[str, dict[str, bool]] = {}
        self._window_pending: dict[tuple[str, str], tuple[bool, Any, float]] = {}
        self._data_lock = asyncio.Lock()
        self._evaluation_lock = asyncio.Lock()
        self._availability_retry_unsub = None
        self._availability_retry_index = 0
        self._availability_retry_schedule_names: set[str] = set()
        self._availability_retry_exhausted_logged = False
        self._started = False

    def _now(self):
        """Return current time in Home Assistant's configured local zone."""

        zone = dt_util.get_time_zone(self.hass.config.time_zone)
        return dt_util.now(zone) if zone else dt_util.now()

    @property
    def window_label(self) -> str:
        """Return the integration-wide label used for window detection."""

        return self._window_label

    @property
    def window_label_name(self) -> str:
        """Return the display name of the selected window label."""

        return next(
            (
                item["name"]
                for item in self._window_label_options()
                if item["id"] == self._window_label
            ),
            "",
        )

    @property
    def holiday_region(self) -> str:
        """Return the selected German holiday region."""

        return self._holiday_region

    async def async_set_window_label(self, label_id: str) -> None:
        """Persist and apply the integration-wide window label."""

        if not isinstance(label_id, str):
            raise InvalidData("invalid_window_label")
        if self._config_entry is None:
            raise InvalidData("options_unavailable")
        normalized_label = label_id.strip()
        if normalized_label == self._window_label:
            return

        self._window_label = normalized_label
        await self._async_refresh_window_tracking()
        await self.async_evaluate()

        options = dict(self._config_entry.options)
        if normalized_label:
            options[CONF_WINDOW_LABEL] = normalized_label
        else:
            options.pop(CONF_WINDOW_LABEL, None)
        self.hass.config_entries.async_update_entry(self._config_entry, options=options)

    async def async_set_holiday_region(self, region: str) -> None:
        """Persist and apply the selected German holiday region."""

        if not isinstance(region, str) or region not in HOLIDAY_REGIONS:
            raise InvalidData("invalid_holiday_region")
        if self._config_entry is None:
            raise InvalidData("options_unavailable")
        if region == self._holiday_region:
            return

        self._holiday_region = region
        options = dict(self._config_entry.options)
        if region == DEFAULT_HOLIDAY_REGION:
            options.pop(CONF_HOLIDAY_REGION, None)
        else:
            options[CONF_HOLIDAY_REGION] = region
        self.hass.config_entries.async_update_entry(self._config_entry, options=options)
        await self.async_evaluate()

    async def async_start(self) -> None:
        raw = await self.store.async_load()
        self._migrate_legacy_window_label(raw)
        self.data = migrate_storage(raw)
        if raw is None or self.data != raw:
            await self.store.async_save(self.data)
        await self._async_restore_runtime_state()
        self._started = True
        self._setup_climate_entity_listener()
        self._setup_window_registry_listeners()
        await self._async_refresh_window_tracking()
        await self.async_evaluate()

    def _migrate_legacy_window_label(self, raw: object) -> None:
        """Move the former per-schedule label to the integration option once."""

        if self._window_label or not isinstance(raw, dict):
            return
        raw_schedules = raw.get("schedules")
        if not isinstance(raw_schedules, list):
            return
        labels = sorted(
            {
                item.get("window_label", "").strip()
                for item in raw_schedules
                if isinstance(item, dict)
                and isinstance(item.get("window_label"), str)
                and item["window_label"].strip()
            }
        )
        if not labels:
            return
        self._window_label = labels[0]
        if len(labels) > 1:
            _LOGGER.warning(
                "Multiple legacy window labels found; using %s as the central label",
                self._window_label,
            )
        if self._config_entry is not None:
            options = dict(self._config_entry.options)
            options[CONF_WINDOW_LABEL] = self._window_label
            self.hass.config_entries.async_update_entry(self._config_entry, options=options)

    async def async_shutdown(self) -> None:
        self._started = False
        self._manual_overrides.clear()
        self._auto_date_actions.clear()
        self._last_activated.clear()
        self._pending_activations.clear()
        self._clear_timer()
        self._clear_climate_availability_retry()
        if self._climate_unsub:
            self._climate_unsub()
            self._climate_unsub = None
        self._clear_window_tracking()
        self._window_overrides.clear()
        for unsubscribe in self._window_registry_unsubs:
            unsubscribe()
        self._window_registry_unsubs.clear()

    def _configured_climate_entity_ids(self) -> list[str]:
        return sorted(
            {
                entity_id
                for schedule in self.data.get("schedules", [])
                for entity_id in schedule.get("climate_entity_ids", [])
                if isinstance(entity_id, str) and entity_id
            }
        )

    def _setup_climate_entity_listener(self) -> None:
        if self._climate_unsub:
            self._climate_unsub()
            self._climate_unsub = None
        entity_ids = self._configured_climate_entity_ids()
        if entity_ids:
            self._climate_unsub = async_track_state_change_event(
                self.hass,
                entity_ids,
                self._async_climate_entity_state_changed,
            )

    async def _async_climate_entity_state_changed(self, event) -> None:
        """Re-evaluate when a target climate becomes available again."""
        if not self._started:
            return
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if entity_id is None or new_state is None:
            return
        if getattr(new_state, "state", None) in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return
        if old_state is not None and getattr(old_state, "state", None) not in (
            STATE_UNKNOWN,
            STATE_UNAVAILABLE,
        ):
            return
        for schedule in self.data.get("schedules", []):
            if entity_id in schedule.get("climate_entity_ids", []):
                self._applied[schedule["id"]] = None
        self._clear_climate_availability_retry()
        await self.async_evaluate()

    async def _async_climate_availability_retry(self, _now) -> None:
        self._availability_retry_unsub = None
        if self._started:
            await self.async_evaluate()

    def _clear_climate_availability_retry(self) -> None:
        if self._availability_retry_unsub:
            self._availability_retry_unsub()
            self._availability_retry_unsub = None
        self._availability_retry_index = 0
        self._availability_retry_schedule_names.clear()
        self._availability_retry_exhausted_logged = False

    def _schedule_climate_availability_retry(self, schedule_names: set[str]) -> None:
        if not self._started:
            return
        self._availability_retry_schedule_names.update(schedule_names)
        if self._availability_retry_unsub:
            return
        if self._availability_retry_index >= len(CLIMATE_AVAILABILITY_RETRY_DELAYS):
            if not self._availability_retry_exhausted_logged:
                _LOGGER.warning(
                    "Climate Planner stopped retrying after %s seconds because climate "
                    "entities remained unavailable: %s",
                    sum(CLIMATE_AVAILABILITY_RETRY_DELAYS),
                    ", ".join(sorted(self._availability_retry_schedule_names)),
                )
                self._availability_retry_exhausted_logged = True
            return
        delay = CLIMATE_AVAILABILITY_RETRY_DELAYS[self._availability_retry_index]
        self._availability_retry_index += 1
        self._availability_retry_unsub = async_call_later(
            self.hass,
            delay,
            self._async_climate_availability_retry,
        )

    def _assignment_for_mode(
        self,
        schedule: dict,
        mode_id: str,
        *,
        assignment_id: str | None = None,
        require_enabled: bool = True,
    ) -> dict | None:
        """Return the first matching assignment, optionally requiring automatic use."""

        return next(
            (
                assignment
                for assignment in schedule["assignments"]
                if assignment["mode_id"] == mode_id
                and (assignment_id is None or assignment["id"] == assignment_id)
                and (assignment["enabled"] or not require_enabled)
            ),
            None,
        )

    async def _async_restore_runtime_state(self) -> None:
        """Restore validated last-activation records without changing planner data."""

        raw = await self.runtime_store.async_load()
        self._auto_date_actions = {}
        assignment_ids = {
            assignment["id"]
            for schedule in self.data["schedules"]
            for assignment in schedule["assignments"]
        }
        raw_auto_date_actions = raw.get("auto_date_actions") if isinstance(raw, dict) else None
        if isinstance(raw_auto_date_actions, dict):
            self._auto_date_actions = {
                assignment_id: marker
                for assignment_id, marker in raw_auto_date_actions.items()
                if assignment_id in assignment_ids and isinstance(marker, str)
            }
        records = raw.get("last_activated") if isinstance(raw, dict) else None
        if not isinstance(records, dict):
            self._last_activated = {}
            return
        schedules = {schedule["id"]: schedule for schedule in self.data["schedules"]}
        modes = {mode["id"]: mode for mode in self.data["modes"]}
        restored: dict[str, dict[str, Any]] = {}
        for schedule_id, record in records.items():
            if not isinstance(schedule_id, str) or not isinstance(record, dict):
                continue
            schedule = schedules.get(schedule_id)
            mode_id = record.get("mode_id")
            assignment_id = record.get("assignment_id")
            activated_at = record.get("activated_at")
            target_temperature = record.get("target_temperature")
            assignment = (
                next(
                    (
                        item
                        for item in schedule["assignments"]
                        if item["id"] == assignment_id and item["mode_id"] == mode_id
                    ),
                    None,
                )
                if schedule
                else None
            )
            if (
                assignment is None
                or mode_id not in modes
                or not isinstance(activated_at, str)
                or dt_util.parse_datetime(activated_at) is None
                or isinstance(target_temperature, bool)
                or not isinstance(target_temperature, (int, float))
            ):
                continue
            phase_id = record.get("phase_id")
            restored[schedule_id] = {
                "mode_id": mode_id,
                "mode_name": modes[mode_id]["name"],
                "assignment_id": assignment_id,
                "phase_id": phase_id if isinstance(phase_id, str) else None,
                "target_temperature": float(target_temperature),
                "activated_at": activated_at,
            }
        self._last_activated = restored

    async def _async_save_runtime_state(self) -> None:
        """Persist the small runtime record separately from planner configuration."""

        await self.runtime_store.async_save(
            {
                "last_activated": deepcopy(self._last_activated),
                "auto_date_actions": deepcopy(self._auto_date_actions),
            }
        )

    def _temperature_to_celsius(self, value: Any, source_unit: UnitOfTemperature) -> float | None:
        """Normalize a climate state temperature for the panel data contract."""

        if value is None:
            return None
        try:
            return round(
                float(
                    TemperatureConverter.convert(
                        float(value), source_unit, UnitOfTemperature.CELSIUS
                    )
                ),
                1,
            )
        except (TypeError, ValueError):
            return None

    def _window_label_options(self) -> list[dict[str, str]]:
        """Return label registry IDs and names for the panel selector."""

        try:
            registry = lr.async_get(self.hass)
            entries_method = getattr(registry, "async_entries", None)
            entries = entries_method() if callable(entries_method) else None
            if entries is None:
                entries = getattr(registry, "labels", {}).values()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not read the Home Assistant label registry", exc_info=True)
            return []

        result = []
        for entry in entries:
            label_id = getattr(entry, "label_id", None) or getattr(entry, "id", None)
            name = getattr(entry, "name", None)
            if not isinstance(label_id, str) or not label_id or not isinstance(name, str):
                continue
            item = {"id": label_id, "name": name}
            for attribute in ("description", "color", "icon"):
                value = getattr(entry, attribute, None)
                if isinstance(value, str) and value:
                    item[attribute] = value
            result.append(item)
        return sorted(result, key=lambda item: (item["name"].casefold(), item["id"]))

    def _manual_match(
        self, schedule: dict, modes: list[dict], override: dict[str, Any], now: datetime
    ) -> ActiveMatch | None:
        """Build an active match for a temporary manual mode selection."""

        mode = next((item for item in modes if item["id"] == override["mode_id"]), None)
        assignment = self._assignment_for_mode(
            schedule,
            override["mode_id"],
            assignment_id=override.get("assignment_id"),
            require_enabled=False,
        )
        if mode is None or assignment is None:
            return None
        phase = {"id": "manual_override", "time": now.strftime("%H:%M")}
        if override.get("target_temperature") is not None:
            phase["target_temperature"] = override["target_temperature"]
        return ActiveMatch(
            mode=mode,
            assignment=assignment,
            phase=phase,
            occurrence=override["activated_at"],
        )

    async def snapshot(self) -> dict[str, Any]:
        """Return data safe to send to the panel."""

        now = self._now()
        modes = deepcopy(self.data["modes"])
        schedules = deepcopy(self.data["schedules"])
        active: dict[str, dict | None] = {}
        next_events: dict[str, str | None] = {}
        next_event_modes: dict[str, dict[str, Any] | None] = {}
        weeks: dict[str, dict] = {}
        for schedule in schedules:
            match = self.active.get(schedule["id"])
            override = self._manual_overrides.get(schedule["id"])
            active[schedule["id"]] = (
                {
                    "mode_id": match.mode["id"],
                    "mode_name": match.mode["name"],
                    "target_temperature": (
                        match.phase.get("target_temperature", match.mode["target_temperature"])
                        if isinstance(match.phase, dict)
                        else match.mode["target_temperature"]
                    ),
                    "assignment_id": match.assignment["id"],
                    "phase_id": match.phase.get("id") if isinstance(match.phase, dict) else None,
                    "occurrence": match.occurrence.isoformat(),
                    "manual": bool(override),
                    "override_until": (
                        override["until"].isoformat()
                        if override and override.get("until")
                        else None
                    ),
                }
                if match
                else None
            )
            next_event_modes[schedule["id"]] = None
            transition = None
            if schedule["enabled"]:
                transition = next_effective_transition(
                    schedule,
                    modes,
                    now,
                    holiday_region=self._holiday_region,
                    initial_match=match if override else None,
                    initial_until=override.get("until") if override else None,
                )
            next_event = transition[0] if transition else None
            next_match = transition[1] if transition else None
            if next_match:
                next_event_modes[schedule["id"]] = {
                    "mode_id": next_match.mode["id"],
                    "mode_name": next_match.mode["name"],
                    "target_temperature": (
                        next_match.phase.get(
                            "target_temperature", next_match.mode["target_temperature"]
                        )
                        if isinstance(next_match.phase, dict)
                        else next_match.mode["target_temperature"]
                    ),
                }
            next_events[schedule["id"]] = next_event.isoformat() if next_event else None
            weeks[schedule["id"]] = week_view(
                schedule, modes, now, holiday_region=self._holiday_region
            )
        climate_entities = await self._async_climate_entities()
        window_labels = self._window_label_options()
        window_label_name = self.window_label_name
        window_status = {
            schedule["id"]: {
                "open_entity_ids": sorted(
                    entity_id
                    for entity_id, is_open in self._window_overrides.get(schedule["id"], {}).items()
                    if is_open
                )
            }
            for schedule in schedules
        }
        window_pending: dict[str, dict[str, Any]] = {}
        now_timestamp = now.timestamp()
        for (schedule_id, climate_entity_id), (
            desired,
            _unsubscribe,
            due_at,
        ) in self._window_pending.items():
            if not desired:
                continue
            pending = window_pending.setdefault(
                schedule_id,
                {
                    "open_entity_ids": [],
                    "due_at": due_at,
                    "remaining_seconds": max(0.0, due_at - now_timestamp),
                },
            )
            pending["open_entity_ids"].append(climate_entity_id)
            pending["due_at"] = min(pending["due_at"], due_at)
            pending["remaining_seconds"] = min(
                pending["remaining_seconds"], max(0.0, due_at - now_timestamp)
            )
        for pending in window_pending.values():
            pending["open_entity_ids"].sort()
        return {
            **clone_planner(self.data),
            "active": active,
            "last_activated": deepcopy(self._last_activated),
            "pending_activations": deepcopy(self._pending_activations),
            "next_events": next_events,
            "next_event_modes": next_event_modes,
            "week_views": weeks,
            "timezone": self.hass.config.time_zone,
            "ready": self._started,
            "window_label": self._window_label,
            "window_label_name": window_label_name,
            "window_labels": window_labels,
            "holiday_region": self._holiday_region,
            "available_holidays": list(available_holiday_ids(self._holiday_region)),
            "climate_entities": climate_entities,
            "window_status": window_status,
            "window_pending": window_pending,
        }

    async def async_activate_mode(
        self, schedule_id: str, mode_id: str, assignment_id: str | None = None
    ) -> None:
        """Temporarily activate an assigned mode until the next schedule event."""

        async with self._data_lock:
            schedule = next(
                (item for item in self.data["schedules"] if item["id"] == schedule_id),
                None,
            )
            if schedule is None:
                raise InvalidData("unknown_schedule")
            mode = next((item for item in self.data["modes"] if item["id"] == mode_id), None)
            assignment = self._assignment_for_mode(
                schedule,
                mode_id,
                assignment_id=assignment_id,
                require_enabled=False,
            )
            if mode is None or assignment is None:
                raise InvalidData("unknown_mode_reference")
            now = self._now()
            until = next_activation(
                schedule, self.data["modes"], now, holiday_region=self._holiday_region
            )
            continuous = assignment.get("continuous") is True or any(
                rule.get("continuous") is True
                for rule in assignment.get("auto_rules", [])
                if isinstance(rule, dict)
            )
            latest_phase = None if continuous else latest_assignment_phase(assignment, now)
            target_temperature = (
                assignment_target_temperature(assignment, mode)
                if continuous
                else mode["target_temperature"]
            )
            if latest_phase and isinstance(latest_phase[1], dict):
                target_temperature = latest_phase[1].get("target_temperature", target_temperature)
            self._manual_overrides[schedule_id] = {
                "mode_id": mode_id,
                "assignment_id": assignment["id"],
                "activated_at": now,
                "until": until,
                "target_temperature": float(target_temperature),
            }
            # An explicit activation must reassert the mode even when its
            # mode/temperature tuple matches the previous automatic result.
            self._applied[schedule_id] = None
        await self.async_evaluate()

    async def async_set_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        """Persist the automatic enable state of one heating plan."""

        async with self._data_lock:
            candidate = deepcopy(self.data)
            schedule = next(
                (item for item in candidate["schedules"] if item["id"] == schedule_id), None
            )
            if schedule is None:
                raise InvalidData("unknown_schedule")
            reactivated = enabled and not schedule["enabled"]
            schedule["enabled"] = enabled
            normalized = validate_planner(candidate)
            normalized["revision"] = self.data["revision"] + 1
            await self.store.async_save(normalized)
            self.data = normalized
            if reactivated:
                self._manual_overrides.pop(schedule_id, None)
                self._applied[schedule_id] = None
        await self.async_evaluate()

    async def async_set_window_open_enabled(self, schedule_id: str, enabled: bool) -> None:
        """Persist whether one heating plan reacts to labelled open windows."""

        if type(enabled) is not bool:
            raise InvalidData("invalid_window_open_enabled")
        async with self._data_lock:
            candidate = deepcopy(self.data)
            schedule = next(
                (item for item in candidate["schedules"] if item["id"] == schedule_id), None
            )
            if schedule is None:
                raise InvalidData("unknown_schedule")
            schedule["window_open_enabled"] = enabled
            normalized = validate_planner(candidate)
            normalized["revision"] = self.data["revision"] + 1
            await self.store.async_save(normalized)
            self.data = normalized
        await self._async_refresh_window_tracking()
        await self.async_evaluate()

    async def async_set_assignment_enabled(
        self, schedule_id: str, assignment_id: str, enabled: bool
    ) -> None:
        """Persist the automatic enable state of one plan/mode assignment."""

        async with self._data_lock:
            candidate = deepcopy(self.data)
            schedule = next(
                (item for item in candidate["schedules"] if item["id"] == schedule_id), None
            )
            if schedule is None:
                raise InvalidData("unknown_schedule")
            assignment = next(
                (item for item in schedule["assignments"] if item["id"] == assignment_id),
                None,
            )
            if assignment is None:
                raise InvalidData("unknown_assignment")
            was_enabled = assignment["enabled"]
            assignment["enabled"] = enabled
            normalized = validate_planner(candidate)
            normalized["revision"] = self.data["revision"] + 1
            await self.store.async_save(normalized)
            self.data = normalized
            if enabled and not was_enabled:
                self._manual_overrides.pop(schedule_id, None)
                self._applied[schedule_id] = None
        await self.async_evaluate()

    async def _async_commit_configuration(self, candidate: dict[str, Any]) -> None:
        """Validate, persist, and publish an entity-driven configuration change."""

        async with self._data_lock:
            normalized = validate_planner(candidate)
            normalized["revision"] = self.data["revision"] + 1
            await self.store.async_save(normalized)
            self.data = normalized
        await self._async_refresh_window_tracking()
        await self.async_evaluate()

    async def async_set_schedule_name(self, schedule_id: str, name: str) -> None:
        """Set one heating plan name from a Home Assistant text entity."""

        candidate = deepcopy(self.data)
        schedule = next(
            (item for item in candidate["schedules"] if item["id"] == schedule_id), None
        )
        if schedule is None:
            raise InvalidData("unknown_schedule")
        schedule["name"] = name
        await self._async_commit_configuration(candidate)

    async def async_set_schedule_window_open_temperature(
        self, schedule_id: str, temperature: float
    ) -> None:
        """Set one heating plan's labelled-window setback temperature."""

        candidate = deepcopy(self.data)
        schedule = next(
            (item for item in candidate["schedules"] if item["id"] == schedule_id), None
        )
        if schedule is None:
            raise InvalidData("unknown_schedule")
        schedule["window_open_temperature"] = temperature
        await self._async_commit_configuration(candidate)

    async def async_set_schedule_climate_entities(
        self, schedule_id: str, entity_ids: list[str]
    ) -> None:
        """Set the climate entities assigned to one heating plan."""

        candidate = deepcopy(self.data)
        schedule = next(
            (item for item in candidate["schedules"] if item["id"] == schedule_id), None
        )
        if schedule is None:
            raise InvalidData("unknown_schedule")
        schedule["climate_entity_ids"] = entity_ids
        schedule["climate_entity_names"] = {
            entity_id: name
            for entity_id, name in schedule.get("climate_entity_names", {}).items()
            if entity_id in entity_ids
        }
        await self._async_commit_configuration(candidate)

    async def async_set_schedule_climate_entity_name(
        self, schedule_id: str, entity_id: str, name: str
    ) -> None:
        """Set or clear a plan-local display name for one climate entity."""

        candidate = deepcopy(self.data)
        schedule = next(
            (item for item in candidate["schedules"] if item["id"] == schedule_id), None
        )
        if schedule is None or entity_id not in schedule["climate_entity_ids"]:
            raise InvalidData("unknown_climate_entity")
        names = schedule.setdefault("climate_entity_names", {})
        if name.strip():
            names[entity_id] = name
        else:
            names.pop(entity_id, None)
        await self._async_commit_configuration(candidate)

    async def async_set_mode_setting(self, mode_id: str, key: str, value: Any) -> None:
        """Set a scalar mode-library value through its configuration entity."""

        if key not in {"name", "target_temperature", "priority", "icon", "color"}:
            raise InvalidData("invalid_mode_setting")
        candidate = deepcopy(self.data)
        mode = next((item for item in candidate["modes"] if item["id"] == mode_id), None)
        if mode is None:
            raise InvalidData("unknown_mode")
        if key in {"icon", "color"} and not str(value).strip():
            mode.pop(key, None)
        else:
            mode[key] = value
        await self._async_commit_configuration(candidate)

    async def async_set_assignment_mode(
        self, schedule_id: str, assignment_id: str, mode_id: str
    ) -> None:
        """Change the mode referenced by one plan assignment."""

        candidate = deepcopy(self.data)
        if not any(item["id"] == mode_id for item in candidate["modes"]):
            raise InvalidData("unknown_mode_reference")
        schedule = next(
            (item for item in candidate["schedules"] if item["id"] == schedule_id), None
        )
        assignment = (
            next(
                (item for item in schedule["assignments"] if item["id"] == assignment_id),
                None,
            )
            if schedule
            else None
        )
        if assignment is None:
            raise InvalidData("unknown_assignment")
        assignment["mode_id"] = mode_id
        await self._async_commit_configuration(candidate)

    @staticmethod
    def _match_temperature(match: ActiveMatch) -> float:
        """Return the mode or phase temperature before window adjustment."""

        return float(
            match.phase.get("target_temperature", match.mode["target_temperature"])
            if isinstance(match.phase, dict)
            else match.mode["target_temperature"]
        )

    def _effective_temperatures(self, schedule: dict, match: ActiveMatch) -> dict[str, float]:
        """Return one effective target per climate entity in a heating plan."""

        target_temperature = self._match_temperature(match)
        window_temperature = float(
            schedule.get("window_open_temperature", DEFAULT_WINDOW_OPEN_TEMPERATURE)
        )
        overrides = (
            self._window_overrides.get(schedule["id"], {})
            if schedule.get("window_open_enabled", True)
            else {}
        )
        return {
            entity_id: window_temperature if overrides.get(entity_id, False) else target_temperature
            for entity_id in schedule["climate_entity_ids"]
        }

    @staticmethod
    def _applied_signature(
        match: ActiveMatch, schedule: dict, effective_temperatures: dict[str, float]
    ) -> tuple:
        """Build the transition signature including per-room window overrides."""

        return (
            match.mode["id"],
            PlannerRuntime._match_temperature(match),
            tuple(schedule["climate_entity_ids"]),
            tuple(sorted(effective_temperatures.items())),
        )

    async def async_apply_matching(self, action: str, schedule_id: str | None = None) -> int:
        """Explicitly apply the currently matching configured mode.

        The three actions mirror the ioBroker adapter semantics:
        ``apply_matched`` ignores all enable switches, ``apply_enabled_matching``
        requires the schedule and per-plan mode assignment to be enabled, and
        ``apply_enabled_mode_matching`` ignores only the schedule switch.
        """

        if action not in {
            SERVICE_APPLY_MATCHED,
            SERVICE_APPLY_ENABLED_MATCHING,
            SERVICE_APPLY_ENABLED_MODE_MATCHING,
        }:
            raise InvalidData("invalid_apply_action")
        if schedule_id is not None and not any(
            schedule["id"] == schedule_id for schedule in self.data["schedules"]
        ):
            raise InvalidData("unknown_schedule")
        flags = {
            SERVICE_APPLY_MATCHED: (False, False),
            SERVICE_APPLY_ENABLED_MATCHING: (True, True),
            SERVICE_APPLY_ENABLED_MODE_MATCHING: (False, True),
        }[action]
        applied = 0
        changed = False
        async with self._evaluation_lock:
            now = self._now()
            for schedule in self.data["schedules"]:
                if schedule_id is not None and schedule["id"] != schedule_id:
                    continue
                match = select_active_mode(
                    schedule,
                    self.data["modes"],
                    now,
                    holiday_region=self._holiday_region,
                    respect_schedule_enabled=flags[0],
                    respect_assignment_enabled=flags[1],
                )
                if match:
                    target_temperature = self._match_temperature(match)
                    self._manual_overrides[schedule["id"]] = {
                        "mode_id": match.mode["id"],
                        "assignment_id": match.assignment["id"],
                        "activated_at": now,
                        "until": next_activation(
                            schedule,
                            self.data["modes"],
                            now,
                            holiday_region=self._holiday_region,
                        ),
                        "target_temperature": float(target_temperature),
                    }
                    self.active[schedule["id"]] = match
                    effective_temperatures = self._effective_temperatures(schedule, match)
                    if await self._apply_temperature(
                        schedule, match, effective_temperatures, record_activation=True
                    ):
                        applied += 1
                        self._applied[schedule["id"]] = self._applied_signature(
                            match, schedule, effective_temperatures
                        )
                    else:
                        self._applied[schedule["id"]] = None
                    changed = True
        if changed:
            self.hass.bus.async_fire(EVENT_UPDATED, {"entry_id": self.entry_id})
        _LOGGER.debug(
            "Climate Planner apply action %s applied %d heating plan(s)%s",
            action,
            applied,
            f" for {schedule_id}" if schedule_id else "",
        )
        return applied

    async def async_clear_manual_override(self, schedule_id: str) -> None:
        """Return a heating plan to its automatic schedule immediately."""

        async with self._data_lock:
            if not any(item["id"] == schedule_id for item in self.data["schedules"]):
                raise InvalidData("unknown_schedule")
            self._manual_overrides.pop(schedule_id, None)
        await self.async_evaluate()

    async def _async_climate_entities(self) -> list[dict[str, Any]]:
        """Return climate entities with integration, area, and device display names."""

        states = self.hass.states.async_all("climate")
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)
        area_registry = ar.async_get(self.hass)
        registry_entries = {
            state.entity_id: entity_registry.async_get(state.entity_id) for state in states
        }
        platforms = {entry.platform for entry in registry_entries.values() if entry is not None}
        integrations = {}
        if platforms:
            try:
                integrations = await async_get_integrations(self.hass, platforms)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not load climate integration display names", exc_info=True)
        integration_names = {
            domain: (
                getattr(integration, "manifest", {}).get("name") or domain
                if not isinstance(integration, Exception)
                else domain
            )
            for domain, integration in integrations.items()
        }
        temperature_unit = getattr(
            getattr(self.hass.config, "units", None),
            "temperature_unit",
            UnitOfTemperature.CELSIUS,
        )
        result: list[dict[str, Any]] = []
        for state in states:
            entry = registry_entries[state.entity_id]
            platform = entry.platform if entry else ""
            integration_name = integration_names.get(platform, platform)
            device = (
                device_registry.async_get(entry.device_id) if entry and entry.device_id else None
            )
            device_name = (device.name_by_user or device.name) if device else ""
            area_id = getattr(entry, "area_id", None) or getattr(device, "area_id", None)
            area = area_registry.async_get_area(area_id) if area_id else None
            area_name = area.name if area else ""
            entity_name = (
                state.attributes.get(ATTR_FRIENDLY_NAME)
                or (entry.name if entry else None)
                or state.entity_id
            )
            label_candidates = [integration_name, device_name]
            if device_name and entity_name.casefold().startswith(device_name.casefold()):
                suffix = entity_name[len(device_name) :].strip(" ·-_")
                label_candidates.append(suffix)
            else:
                label_candidates.append(entity_name)
            label_parts = []
            seen_parts = set()
            for value in label_candidates:
                normalized = value.strip()
                key = normalized.casefold()
                if normalized and key not in seen_parts:
                    label_parts.append(normalized)
                    seen_parts.add(key)
            label = " · ".join(label_parts) or state.entity_id
            result.append(
                {
                    "entity_id": state.entity_id,
                    "label": label,
                    "name": entity_name,
                    "device_name": device_name,
                    "area_name": area_name,
                    "integration": integration_name,
                    "current_temperature": self._temperature_to_celsius(
                        state.attributes.get("current_temperature"), temperature_unit
                    ),
                    "target_temperature": self._temperature_to_celsius(
                        state.attributes.get(ATTR_TEMPERATURE), temperature_unit
                    ),
                }
            )
        return sorted(result, key=lambda item: (item["label"].casefold(), item["entity_id"]))

    async def async_replace(self, candidate: dict, expected_revision: int) -> int:
        """Validate and atomically replace the planner document."""

        async with self._data_lock:
            if expected_revision != self.data["revision"]:
                raise RevisionConflict()
            previous_enabled = {
                schedule["id"]: schedule["enabled"] for schedule in self.data["schedules"]
            }
            previous_assignment_enabled = {
                schedule["id"]: {
                    assignment["id"]: assignment["enabled"]
                    for assignment in schedule["assignments"]
                }
                for schedule in self.data["schedules"]
            }
            normalized = validate_planner(candidate)
            normalized["revision"] = self.data["revision"] + 1
            await self.store.async_save(normalized)
            self.data = normalized
            for schedule in normalized["schedules"]:
                schedule_id = schedule["id"]
                assignment_was_enabled = previous_assignment_enabled.get(schedule_id, {})
                assignment_enabled = any(
                    assignment["enabled"]
                    and not assignment_was_enabled.get(assignment["id"], False)
                    for assignment in schedule["assignments"]
                )
                if assignment_enabled or (
                    schedule["enabled"] and previous_enabled.get(schedule_id) is False
                ):
                    self._manual_overrides.pop(schedule_id, None)
                    self._applied[schedule_id] = None
        self._setup_climate_entity_listener()
        self._clear_climate_availability_retry()
        await self._async_refresh_window_tracking()
        await self.async_evaluate()
        return self.data["revision"]

    def _clear_timer(self) -> None:
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None

    @staticmethod
    def _cancel_window_pending(
        pending: dict[tuple[str, str], tuple[bool, Any, float]],
    ) -> None:
        for _desired, unsubscribe, _due_at in pending.values():
            unsubscribe()

    def _clear_window_tracking(
        self, *, preserve_pending: bool = False
    ) -> dict[tuple[str, str], tuple[bool, Any, float]]:
        """Cancel window listeners and delayed open/close transitions."""

        if self._window_unsub:
            self._window_unsub()
            self._window_unsub = None
        pending = dict(self._window_pending)
        if not preserve_pending:
            self._cancel_window_pending(pending)
            pending.clear()
        self._window_pending.clear()
        self._window_entity_targets.clear()
        self._window_target_entities.clear()
        return pending

    def _setup_window_registry_listeners(self) -> None:
        """Refresh area and label matching when Home Assistant registries change."""

        if self._window_registry_unsubs:
            return
        for event_type in (
            er.EVENT_ENTITY_REGISTRY_UPDATED,
            dr.EVENT_DEVICE_REGISTRY_UPDATED,
            lr.EVENT_LABEL_REGISTRY_UPDATED,
        ):
            try:
                self._window_registry_unsubs.append(
                    self.hass.bus.async_listen(event_type, self._async_window_registry_changed)
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not listen for Home Assistant registry updates", exc_info=True)

    async def _async_window_registry_changed(self, _event) -> None:
        """Rebuild window matching after an area, device, or label change."""

        await self._async_refresh_window_tracking()
        await self.async_evaluate()

    @staticmethod
    def _registry_area_id(entity_id: str, entity_registry, device_registry) -> str | None:
        """Resolve an entity's explicit or device area without assuming either exists."""

        try:
            entry = entity_registry.async_get(entity_id)
        except Exception:  # noqa: BLE001
            entry = None
        area_id = getattr(entry, "area_id", None) if entry else None
        device_id = getattr(entry, "device_id", None) if entry else None
        if not area_id and device_id:
            try:
                device = device_registry.async_get(device_id)
            except Exception:  # noqa: BLE001
                device = None
            area_id = getattr(device, "area_id", None) if device else None
        return area_id

    @staticmethod
    def _registry_labels(entity_id: str, entity_registry, device_registry) -> set[str]:
        """Return labels assigned directly to an entity or to its device."""

        try:
            entry = entity_registry.async_get(entity_id)
        except Exception:  # noqa: BLE001
            entry = None
        labels = set(getattr(entry, "labels", ()) or ()) if entry else set()
        device_id = getattr(entry, "device_id", None) if entry else None
        if device_id:
            try:
                device = device_registry.async_get(device_id)
            except Exception:  # noqa: BLE001
                device = None
            if device:
                labels.update(getattr(device, "labels", ()) or ())
        return labels

    def _window_aggregate_state(self, entity_ids: set[str]) -> bool | None:
        """Return open, closed, or unknown for all window sensors of one climate."""

        if not entity_ids:
            return False
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        if any(getattr(state, "state", None) == "on" for state in states):
            return True
        if all(getattr(state, "state", None) == "off" for state in states):
            return False
        return None

    async def _async_refresh_window_tracking(self) -> None:
        """Resolve labelled windows to climate entities by Home Assistant area."""

        previous_overrides = self._window_overrides
        previous_pending = self._clear_window_tracking(preserve_pending=True)
        self._window_overrides = {}
        try:
            entity_registry = er.async_get(self.hass)
            device_registry = dr.async_get(self.hass)
            window_states = self.hass.states.async_all("binary_sensor")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not initialize window tracking", exc_info=True)
            self._cancel_window_pending(previous_pending)
            return

        window_metadata = {}
        for state in window_states:
            entity_id = getattr(state, "entity_id", None)
            if not entity_id:
                continue
            area_id = self._registry_area_id(entity_id, entity_registry, device_registry)
            if area_id:
                window_metadata[entity_id] = (
                    area_id,
                    self._registry_labels(entity_id, entity_registry, device_registry),
                )

        for schedule in self.data["schedules"]:
            schedule_id = schedule["id"]
            schedule_overrides: dict[str, bool] = {}
            if not schedule.get("window_open_enabled", True):
                self._window_overrides[schedule_id] = schedule_overrides
                continue
            label_id = self._window_label
            if not label_id:
                self._window_overrides[schedule_id] = schedule_overrides
                continue
            for climate_entity_id in schedule["climate_entity_ids"]:
                climate_area_id = self._registry_area_id(
                    climate_entity_id, entity_registry, device_registry
                )
                if not climate_area_id:
                    continue
                matching_windows = {
                    entity_id
                    for entity_id, (area_id, labels) in window_metadata.items()
                    if area_id == climate_area_id and label_id in labels
                }
                if not matching_windows:
                    continue
                target = (schedule_id, climate_entity_id)
                self._window_target_entities[target] = matching_windows
                for window_entity_id in matching_windows:
                    self._window_entity_targets.setdefault(window_entity_id, set()).add(target)
                # Keep the effective override across a registry/config refresh.
                # Reconcile a known sensor state through the same debounce path below.
                schedule_overrides[climate_entity_id] = previous_overrides.get(schedule_id, {}).get(
                    climate_entity_id, False
                )
            self._window_overrides[schedule_id] = schedule_overrides

        if self._window_entity_targets:
            self._window_unsub = async_track_state_change_event(
                self.hass,
                list(self._window_entity_targets),
                self._async_window_state_changed,
            )
        for target, matching_windows in self._window_target_entities.items():
            aggregate = self._window_aggregate_state(matching_windows)
            pending = previous_pending.pop(target, None)
            current = self._window_overrides[target[0]].get(target[1], False)
            if pending and aggregate == pending[0] and current != aggregate:
                self._window_pending[target] = pending
            elif pending:
                pending[1]()
            if aggregate is not None and target not in self._window_pending:
                self._schedule_window_transition(target)
        self._cancel_window_pending(previous_pending)

    async def _async_window_state_changed(self, event) -> None:
        """Debounce a changed labelled window before reapplying temperatures."""

        entity_id = event.data.get("entity_id")
        for target in self._window_entity_targets.get(entity_id, set()):
            self._schedule_window_transition(target)

    def _schedule_window_transition(self, target: tuple[str, str]) -> None:
        """Schedule a delayed aggregate open/close change for one climate entity."""

        schedule_id, climate_entity_id = target
        matching_windows = self._window_target_entities.get(target, set())
        desired = self._window_aggregate_state(matching_windows)
        current = self._window_overrides.get(schedule_id, {}).get(climate_entity_id, False)
        schedule = next((item for item in self.data["schedules"] if item["id"] == schedule_id), {})
        pending = self._window_pending.get(target)
        if desired is None or desired == current:
            if pending:
                pending[1]()
                self._window_pending.pop(target, None)
                self.hass.bus.async_fire(EVENT_UPDATED, {"entry_id": self.entry_id})
            return
        if pending and pending[0] == desired:
            return
        if pending:
            pending[1]()
        delay = (
            schedule.get("window_open_delay_seconds", WINDOW_OPEN_DELAY_SECONDS)
            if desired
            else WINDOW_CLOSE_DELAY_SECONDS
        )
        due_at = self._now().timestamp() + delay

        async def apply_transition(_when) -> None:
            active_pending = self._window_pending.get(target)
            if not active_pending or active_pending[0] != desired:
                return
            self._window_pending.pop(target, None)
            if (
                self._window_aggregate_state(self._window_target_entities.get(target, set()))
                != desired
            ):
                return
            self._window_overrides.setdefault(schedule_id, {})[climate_entity_id] = desired
            self.hass.bus.async_fire(EVENT_UPDATED, {"entry_id": self.entry_id})
            # Let the panel and planner entities observe the transition before
            # the climate service call performed by the full evaluation.
            await asyncio.sleep(0)
            await self.async_evaluate()

        unsubscribe = async_call_later(self.hass, delay, apply_transition)
        self._window_pending[target] = (desired, unsubscribe, due_at)
        self.hass.bus.async_fire(EVENT_UPDATED, {"entry_id": self.entry_id})

    async def _async_apply_due_auto_dates(self, now: datetime) -> None:
        """Apply each reached assignment auto-date event once."""

        candidate = deepcopy(self.data)
        next_auto_date_actions = dict(self._auto_date_actions)
        assignment_ids: set[str] = set()
        configuration_changed = False
        runtime_state_changed = False
        for schedule in candidate["schedules"]:
            for assignment in schedule["assignments"]:
                assignment_id = assignment["id"]
                assignment_ids.add(assignment_id)
                event = latest_auto_event(assignment, now, holiday_region=self._holiday_region)
                if event is None:
                    if assignment_id in next_auto_date_actions:
                        del next_auto_date_actions[assignment_id]
                        runtime_state_changed = True
                    continue
                marker, enabled = event
                if next_auto_date_actions.get(assignment_id) == marker:
                    continue
                next_auto_date_actions[assignment_id] = marker
                runtime_state_changed = True
                if assignment["enabled"] != enabled:
                    assignment["enabled"] = enabled
                    configuration_changed = True
        for assignment_id in set(next_auto_date_actions) - assignment_ids:
            del next_auto_date_actions[assignment_id]
            runtime_state_changed = True

        if configuration_changed:
            normalized = validate_planner(candidate)
            normalized["revision"] = self.data["revision"] + 1
            await self.store.async_save(normalized)
            self.data = normalized
        if runtime_state_changed:
            self._auto_date_actions = next_auto_date_actions
            try:
                await self._async_save_runtime_state()
            except Exception:  # noqa: BLE001
                _LOGGER.warning(
                    "Climate Planner could not persist automatic mode-date state",
                    exc_info=True,
                )

    async def async_evaluate(self) -> None:
        """Apply only transitions and schedule the next relevant point."""

        async with self._evaluation_lock:
            if not self._started:
                return
            now = self._now()
            await self._async_apply_due_auto_dates(now)
            modes = self.data["modes"]
            self.active = {}
            next_points = []
            unavailable_schedule_names: set[str] = set()
            for schedule in self.data["schedules"]:
                override = self._manual_overrides.get(schedule["id"])
                if override and override.get("until") and now >= override["until"]:
                    self._manual_overrides.pop(schedule["id"], None)
                    override = None
                match = (
                    self._manual_match(schedule, modes, override, now)
                    if override
                    else select_active_mode(
                        schedule, modes, now, holiday_region=self._holiday_region
                    )
                )
                if override and match is None:
                    self._manual_overrides.pop(schedule["id"], None)
                    match = select_active_mode(
                        schedule, modes, now, holiday_region=self._holiday_region
                    )
                self.active[schedule["id"]] = match
                if schedule["enabled"]:
                    upcoming = (
                        next_activation(schedule, modes, now, holiday_region=self._holiday_region)
                        if override
                        else next_effective_activation(
                            schedule, modes, now, holiday_region=self._holiday_region
                        )
                    )
                    if upcoming:
                        next_points.append(upcoming)
                # Automatic state changes still need a timer so their persisted
                # enable state is updated even when they do not change the
                # effective climate target.
                automatic_date = next_auto_date(schedule, now, holiday_region=self._holiday_region)
                if automatic_date:
                    next_points.append(automatic_date)
                if override and override.get("until"):
                    next_points.append(override["until"])
                desired = None
                if match and (schedule["enabled"] or override):
                    effective_temperatures = self._effective_temperatures(schedule, match)
                    desired = self._applied_signature(match, schedule, effective_temperatures)
                if desired != self._applied.get(schedule["id"]):
                    if desired:
                        previous = self._applied.get(schedule["id"])
                        record_activation = previous is None or previous[:3] != desired[:3]
                        applied = await self._apply_temperature(
                            schedule,
                            match,
                            effective_temperatures,
                            record_activation=record_activation,
                            log_unavailable=False,
                        )
                        if applied:
                            self._applied[schedule["id"]] = desired
                        else:
                            unavailable_schedule_names.add(schedule["name"])
                    else:
                        self._applied[schedule["id"]] = desired
            configured_ids = {schedule["id"] for schedule in self.data["schedules"]}
            for schedule_id in set(self._applied) - configured_ids:
                self._applied.pop(schedule_id, None)
            configured_schedules = {schedule["id"]: schedule for schedule in self.data["schedules"]}
            runtime_state_changed = False
            for schedule_id, activated in list(self._last_activated.items()):
                schedule = configured_schedules.get(schedule_id)
                if schedule is None or not any(
                    assignment["id"] == activated["assignment_id"]
                    and assignment["mode_id"] == activated["mode_id"]
                    for assignment in schedule["assignments"]
                ):
                    self._last_activated.pop(schedule_id, None)
                    runtime_state_changed = True
            if runtime_state_changed:
                try:
                    await self._async_save_runtime_state()
                except Exception:  # noqa: BLE001
                    _LOGGER.warning(
                        "Climate Planner could not persist cleaned runtime state", exc_info=True
                    )
            self._clear_timer()
            if next_points and self._started:
                next_point = min(next_points)
                self._timer_unsub = async_track_point_in_time(
                    self.hass, self._async_timer_fired, next_point
                )
            self.hass.bus.async_fire(EVENT_UPDATED, {"entry_id": self.entry_id})
            if unavailable_schedule_names:
                self._schedule_climate_availability_retry(unavailable_schedule_names)
            else:
                self._clear_climate_availability_retry()

    async def _async_timer_fired(self, _when: datetime) -> None:
        self._timer_unsub = None
        await self.async_evaluate()

    async def _apply_temperature(
        self,
        schedule: dict,
        match: ActiveMatch,
        effective_temperatures: dict[str, float],
        *,
        record_activation: bool,
        log_unavailable: bool = True,
    ) -> bool:
        entity_ids = schedule["climate_entity_ids"]
        available_entity_ids = [
            entity_id
            for entity_id in entity_ids
            if (state := self.hass.states.get(entity_id)) is not None
            and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
        ]
        if not available_entity_ids:
            if log_unavailable:
                _LOGGER.warning(
                    "Climate Planner could not apply mode for %s because all climate entities are unavailable: %s",
                    schedule["name"],
                    ", ".join(entity_ids),
                )
            return False
        self._pending_activations[schedule["id"]] = {
            entity_id: float(effective_temperatures[entity_id])
            for entity_id in available_entity_ids
        }
        # Publish this before awaiting the climate service. The panel can then
        # distinguish a planner-owned transition from a real external change,
        # even if Home Assistant updates the climate state first.
        self.hass.bus.async_fire(EVENT_UPDATED, {"entry_id": self.entry_id})
        try:
            target_unit = getattr(
                getattr(self.hass.config, "units", None),
                "temperature_unit",
                UnitOfTemperature.CELSIUS,
            )
            grouped_entity_ids: dict[float, list[str]] = {}
            for entity_id in available_entity_ids:
                target_temperature = float(effective_temperatures[entity_id])
                grouped_entity_ids.setdefault(target_temperature, []).append(entity_id)
            for target_temperature, target_entity_ids in grouped_entity_ids.items():
                service_temperature = TemperatureConverter.convert(
                    target_temperature,
                    UnitOfTemperature.CELSIUS,
                    target_unit,
                )
                await self.hass.services.async_call(
                    CLIMATE_DOMAIN,
                    SERVICE_SET_TEMPERATURE,
                    {ATTR_TEMPERATURE: service_temperature},
                    target={
                        ATTR_ENTITY_ID: (
                            target_entity_ids[0]
                            if len(target_entity_ids) == 1
                            else target_entity_ids
                        )
                    },
                    blocking=True,
                )
            if record_activation:
                target_temperature = self._match_temperature(match)
                self._last_activated[schedule["id"]] = {
                    "mode_id": match.mode["id"],
                    "mode_name": match.mode["name"],
                    "assignment_id": match.assignment["id"],
                    "phase_id": match.phase.get("id") if isinstance(match.phase, dict) else None,
                    "target_temperature": target_temperature,
                    "activated_at": self._now().isoformat(),
                }
                try:
                    await self._async_save_runtime_state()
                except Exception:  # noqa: BLE001
                    _LOGGER.warning(
                        "Climate Planner could not persist runtime state", exc_info=True
                    )
            return True
        except Exception:
            _LOGGER.exception(
                "Climate Planner failed to apply a temperature for schedule %s",
                schedule["name"],
            )
            return False
        finally:
            self._pending_activations.pop(schedule["id"], None)
