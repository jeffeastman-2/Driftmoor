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
database without importing those files again. The current schema version is 2.
Structured content is imported once from the stored Markdown snapshot.
Turn checkpoints and session transcripts remain outside this database.

## Tables

| Table | Role | Key and important fields |
|---|---|---|
| `world_meta` | Database metadata such as schema version and bootstrap completion. | `key` primary key; `value` stores text. |
| `authored_documents` | Immutable-at-runtime copy of each authored Markdown document used by the game. | `path` primary key; full content, SHA-256 digest, and import time. |
| `world_state` | Latest mutable state for each world entity; current runtime restore path. | `(entity_type, entity_id)` primary key; place, JSON state, update time. |
| `world_events` | Append-only history of state changes written by `save_states`. | `event_id` primary key; event type, entity identity, place, source, timestamp, and state payload. |
| `creature_types` | Broad categories such as Humanoid, Beast, or Monstrosity. | `creature_type_id` primary key; unique name. |
| `species` | Shared species definitions referenced by individual characters and templates. | `species_id` primary key; optional creature type and source path. |
| `species_abilities` | Traits inherited by members of a species. | `(species_id, ability_id)` primary key; description, parameters, source path. Not populated by the initial importer. |
| `identity_profiles` | Parsed identity facts and original source text for an individual or template. | `identity_id` primary key; unique source path references `authored_documents`. |
| `soul_profiles` | Behavioral instructions imported from `SOUL.md`. | `soul_id` primary key; unique source path references `authored_documents`. |
| `character_templates` | Reusable creature or NPC archetype defaults. | `template_id` primary key; optional species, creature type, identity, and soul references; imported profile JSON. |
| `characters` | Individual beings with a common structure for player characters, NPCs, and named creatures. | `character_id` primary key; optional species, template, identity, and soul references; imported profile JSON. |
| `character_classes` | Reusable adventuring classes and future NPC occupations or roles. | `class_id` primary key; unique name and class kind. |
| `character_class_memberships` | Many-to-many links from characters to classes. | `(character_id, class_id)` primary key; level, specialization, rank, concealed flag. Initial import handles player class fields and the primary NPC role phrase. |
| `zones` | Recursive hierarchy of world regions, places, rooms, and logical subzones. | `zone_id` primary key; optional parent zone, kind, narrative description, source path, metadata. |
| `zone_facts` | Shared authored facts or lore attached to a zone. | `fact_id` primary key; owning zone, text, visibility, source order. |
| `spatial_frames` | Coordinate systems for a place map or local scene. | `frame_id` primary key; owning zone, origin, dimensions, units, transform metadata, source path. |
| `spatial_geometries` | Typed geometry container within a coordinate frame. | `geometry_id` primary key; frame reference; kind is polyhedron, surface, polyline, or point. |
| `zone_volumes` | Associates a zone with closed polyhedral geometries. | `(zone_id, geometry_id)` primary key. Not yet populated by the importer. |
| `zone_outlines` | Legacy map outlines retained before vertical extents are authored. | `(zone_id, geometry_id)` primary key; source path. Current XY outlines are stored as surfaces, not volumes. |
| `geometry_vertices` | Arbitrary-count 3D vertices used by geometries. | `(geometry_id, vertex_id)` primary key; each row stores XYZ coordinates. |
| `geometry_faces` | Polygonal faces in a polyhedron or surface. | `(geometry_id, face_id)` primary key. |
| `geometry_face_vertices` | Ordered vertex membership for each polygonal face. | `(geometry_id, face_id, ordinal)` primary key; references the face and vertices. |
| `geometry_face_rules` | Optional movement, sight, portal, or effect semantics for a face. | `(geometry_id, face_id)` primary key; behavior is separate from geometric closure. |
| `geometry_paths` | Ordered paths for outlines, points, polylines, or closed surface boundaries. | `(geometry_id, path_id)` primary key; closed flag. |
| `geometry_path_vertices` | Ordered vertex membership for a geometry path. | `(geometry_id, path_id, ordinal)` primary key; references path and vertices. |
| `zone_connections` | Travel or transition links between zones. | `connection_id` primary key; from/to zone, kind, direction, optional anchor geometry, conditions. |
| `zone_visibility` | Authored visibility constraints between zones. | `(from_zone_id, to_zone_id)` primary key; max range and source path. |
| `spatial_features` | Static map features such as landmarks, impassable regions, rivers, roads, and boundaries. | `feature_id` primary key; kind, name, description, properties, source path. Current import creates landmark points and planar impassable regions. |
| `feature_geometries` | Links spatial features to geometry, including multi-part features. | `(feature_id, geometry_id)` primary key; segment order. |
| `character_state` | Typed starting/current location and position for an individual character. | `character_id` primary key; optional zone and XYZ position, state JSON, update time. Import seeds authored resident locations. |

`world_state.state_json` remains the current mutable runtime store. For an item
it currently holds ownership/holder, position, zone, mutable item state, carry
state, discovery information, and definitions for items created during play.
For a character it holds place position, inventory, hit points, held items, and
the game-clock snapshot. `character_state` is populated as structured seed
data but has not yet replaced the current runtime state path.

## Explicit indexes

| Index | Table and columns | Role |
|---|---|---|
| `world_state_place_idx` | `world_state(place_id, entity_type)` | Loads mutable state for entities in a place, optionally filtered by type. |
| `world_events_entity_idx` | `world_events(entity_type, entity_id, event_id)` | Reads an entity's events in event order. |
| `zones_parent_idx` | `zones(parent_zone_id)` | Finds direct child zones. |
| `zone_facts_zone_idx` | `zone_facts(zone_id, source_order)` | Loads a zone's facts in authored order. |
| `zone_connections_from_idx` | `zone_connections(from_zone_id)` | Finds connections leaving a zone. |
| `zone_connections_to_idx` | `zone_connections(to_zone_id)` | Finds connections entering a zone. |
| `character_state_zone_idx` | `character_state(zone_id)` | Finds characters assigned to a zone. |

SQLite also creates implicit indexes for primary keys and unique constraints.

## Persistence boundary

`authored_documents` supplies the authored baseline. Typed character and place
tables contain a one-time structured import; runtime loaders still read the
Markdown snapshots. `world_state` supplies the latest mutable runtime state and
`world_events` keeps its change history. Session JSON checkpoints remain
responsible for turn-level resume data and per-player session history.
