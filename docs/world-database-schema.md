# World Database Schema

This document describes the SQLite database used for one Driftmoor campaign.
The schema is created and versioned in [`engine/world_db.py`](../engine/world_db.py).
That module is the authoritative DDL; update this reference whenever a table,
index, or persisted field changes.

## Database lifecycle

By default, the database is `runtime/worlds/<world-id>/world.sqlite3`, where
`<world-id>` comes from `DRIFTMOOR_WORLD_ID` (default: `default`).
`DRIFTMOOR_WORLD_DB` can select an explicit path instead.

On first use, the runtime copies Markdown files under `scenario/` and `scenes/`
into `authored_documents` and records bootstrap metadata. Later starts reuse the
database without importing those files again. The current schema version is 1.
Turn checkpoints and session transcripts remain outside this database.

## Tables

| Table | Role | Key and important fields |
|---|---|---|
| `world_meta` | Database-level metadata: schema version, bootstrap completion time, and number of imported authored documents. | `key` is the primary key; `value` stores the value as text. |
| `authored_documents` | Immutable-at-runtime copy of each authored Markdown document used by the game. Runtime loaders address documents by repository-relative `path`. | `path` is the primary key. `content` stores the full Markdown; `sha256` records its import-time digest; `imported_at` records the import time. |
| `world_state` | Latest known mutable state for each world entity. This is the current-state view used to restore items and characters when a place is loaded. | `(entity_type, entity_id)` is the primary key. `place_id` identifies the entity's current place; `state_json` holds type-specific state; `updated_at` records the last changed state. |
| `world_events` | Append-only history of state changes written by `save_states`. Identical updates are skipped, so rows represent changes rather than every turn. | `event_id` is the primary key. Event type, entity identity, place, source, timestamp, and the changed state payload are stored in separate columns. |

`world_state.state_json` is intentionally flexible in this first phase. For an
item it currently holds ownership/holder, position, zone, mutable item state,
carry state, discovery information, and a definition when the item was created
during play. For a character it currently holds place position, inventory, hit
points, wielded/held items, and the game-clock snapshot.

## Explicit indexes

| Index | Table and columns | Role |
|---|---|---|
| `world_state_place_idx` | `world_state(place_id, entity_type)` | Supports loading the current state for all entities in a place, optionally filtered by entity type. |
| `world_events_entity_idx` | `world_events(entity_type, entity_id, event_id)` | Supports reading an entity's event history in event order. |

SQLite also creates indexes to enforce the declared primary keys. Those are
implicit indexes and are not separately named in the schema DDL.

## Persistence boundary

`authored_documents` supplies the authored baseline. `world_state` supplies the
latest mutable world state. `world_events` keeps a change history. Session JSON
checkpoints remain responsible for turn-level resume data and per-player
session history during this phase.
