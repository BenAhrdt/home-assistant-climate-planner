# Changelog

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
