from types import SimpleNamespace

import custom_components.climate_planner as integration


def test_remove_legacy_planner_device_uses_scoped_lookup(monkeypatch):
    calls = []

    class FakeRegistry:
        def async_get_device_by_identifier(self, identifier, config_entry_id):
            calls.append(("scoped_lookup", identifier, config_entry_id))
            return SimpleNamespace(id="legacy-device")

        def async_remove_device(self, device_id):
            calls.append(("remove", device_id))

    monkeypatch.setattr(integration.dr, "async_get", lambda _hass: FakeRegistry())

    integration._remove_legacy_planner_device(SimpleNamespace(), "entry-1")

    assert calls == [
        ("scoped_lookup", (integration.DOMAIN, "entry-1"), "entry-1"),
        ("remove", "legacy-device"),
    ]


def test_remove_legacy_planner_device_supports_older_home_assistant(monkeypatch):
    calls = []

    class FakeRegistry:
        def async_get_device(self, *, identifiers):
            calls.append(("legacy_lookup", identifiers))
            return SimpleNamespace(id="legacy-device")

        def async_remove_device(self, device_id):
            calls.append(("remove", device_id))

    monkeypatch.setattr(integration.dr, "async_get", lambda _hass: FakeRegistry())

    integration._remove_legacy_planner_device(SimpleNamespace(), "entry-1")

    assert calls == [
        ("legacy_lookup", {(integration.DOMAIN, "entry-1")}),
        ("remove", "legacy-device"),
    ]
