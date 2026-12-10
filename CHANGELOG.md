# Changelog

## 0.1.120 — 2026-12-10

### Fixed

- Added a bounded 90-second availability retry window for configured climate
  entities during startup, with non-blocking backoff delays of 10, 20, 30, and
  30 seconds.
- Re-applied pending modes when a target climate entity changes from
  `unavailable` or `unknown` to an available state.
- Marked a mode as applied only after the climate service call succeeds, and
  cancelled all availability timers and listeners during unload.

## 0.1.118 — 2026-12-09

### Fixed

- Coalesced Climate Planner entity state writes after planner update events so
  state reporting is not performed recursively while Home Assistant dispatches
  an event.
- Switched stale-device cleanup to Home Assistant's current public
  `async_entries_for_config_entry` device-registry helper.

## 0.1.117 — 2026-12-06

### Changed

- Removed the redundant label above the next mode on heating-plan cards. The
  mode now appears directly below **Next change** and its timestamp.
