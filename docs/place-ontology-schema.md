# Place Ontology and Structured Tables

**Status: schema and initial importer implemented.** Startup creates the
recursive zone and spatial tables and imports place hierarchy, authored facts,
resident starting positions, planar map outlines, landmarks, and resolvable
impassable regions, visibility ranges, and map connections from the Markdown
snapshot in `authored_documents`. Runtime
place, movement, visibility, and collision reads have not yet been switched to
these typed tables.

## Core idea

Use one recursive `zones` table as the location hierarchy. A town, building,
room, wilderness region, or map subregion is a zone with an optional parent
zone. `PLACE.md` supplies a zone's narrative and semantic description;
`GEOMETRY.md` supplies one or more spatial frames and volumes for zones in
that place. There is no separate `places` table in this proposal.

Containment, traversal, visibility, and map geometry are different relations:

- A zone **contains** child zones and has characters or things currently
  located within its scope.
- A connection says that travel or transition is possible between two zones.
- A visibility relation says what can be seen between zones and at what range.
- A volume places a zone in 3D space; geographic features can use volumes,
  surfaces, polylines, or points in the same frame.

Containment alone does not imply adjacency, visibility, or travel.

A zone's closed polyhedral boundary classifies its volume; it does not imply
that every face is a wall. Face semantics separately say whether a boundary
blocks movement or sight, or simply separates spatial regions. Connections
can represent passage through a doorway or transition between adjacent zones.

## Proposed tables

| Table | Purpose | Important fields and relationships |
|---|---|---|
| `zones` | Recursive location hierarchy for regions, towns, buildings, rooms, outdoor areas, and map subregions. | `zone_id` primary key; nullable `parent_zone_id` references `zones`; `zone_kind`, name, description, source path. A `PLACE.md` location and its named geometry zones are represented in this hierarchy. |
| `zone_facts` | Discrete shared facts or lore attached to a location. | `fact_id`, `zone_id`, text, and optional visibility/knowledge scope. |
| `spatial_frames` | A 3D coordinate system used by one map or local scene. | `frame_id`, owning `zone_id`, origin, dimensions, elevation, units, and optional transform to a parent/world frame. Town-map coordinates and a tavern-interior map can use different frames. |
| `spatial_geometries` | A geometry record in a frame. | `geometry_id`, `frame_id`, and kind (`polyhedron`, `surface`, `polyline`, or `point`). A zone volume must reference a closed polyhedron. |
| `zone_volumes` | One or more closed polyhedra defining the 3D volume of a zone. | `zone_id`, `geometry_id`. One semantic zone may have a volume in more than one frame, such as a building on the town map and its interior scene. |
| `zone_outlines` | Legacy planar outlines retained until an authored vertical extent can define a volume. | `zone_id`, `geometry_id`, and source path. Current XY polygons are imported as surfaces on a neutral scene plane; they are not treated as volumes or walls. |
| `geometry_vertices` | 3D points used by geometries. | `(geometry_id, vertex_id)` key; each row stores `x`, `y`, and `z`. Vertex counts are unrestricted. |
| `geometry_faces` | Polygonal faces in a polyhedron or surface. | `(geometry_id, face_id)` key. Each face links to its ordered vertices through `geometry_face_vertices`; face vertex counts are unrestricted. |
| `geometry_face_vertices` | Ordered membership of vertices in polygonal faces. | `(geometry_id, face_id, ordinal)` key referencing `geometry_vertices`. No fixed-size coordinate arrays or assumed face vertex counts. |
| `geometry_face_rules` | Optional behavior attached to a face, separate from geometric closure. | References `(geometry_id, face_id)`; can specify whether a face blocks movement or sight, acts as a portal, or carries a boundary effect. |
| `geometry_paths` | Open or closed point/line paths for geographic features. | `(geometry_id, path_id)` with optional closed flag. |
| `geometry_path_vertices` | Ordered membership of vertices in a path. | `(geometry_id, path_id, ordinal)` key referencing `geometry_vertices`. |
| `zone_connections` | Directed or bidirectional travel/transition edges between zones. | `connection_id`, `from_zone_id`, `to_zone_id`, kind, name, optional 3D portal/anchor geometry, and traversal conditions. A road or doorway can motivate a connection, but the connection is the actual topology. |
| `zone_visibility` | Visibility limits between zones. | `(from_zone_id, to_zone_id)` and maximum range or other sight constraints. Visibility can be asymmetric. |
| `spatial_features` | Static geographic or map features such as roads, rivers, bridges, docks, landmarks, impassable areas, and magical boundaries. These are not movable Things. | `feature_id`, kind, name, description, and properties. A feature may have geometry in one or more frames. |
| `feature_geometries` | Geometry records for spatial features, including features that cross map/zone boundaries. | `feature_id`, `geometry_id`, and optional segment order. Several geometries can represent one long road or river across frames. |
| `character_state` | Current mutable state for each individual character, including its current zone. | `character_id` primary key; `zone_id` references `zones`; position, HP, and other runtime state. Authored resident/position data seeds the initial row. |
| `thing_state` | Current mutable state for each individual Thing, including its current zone or possession/container relation. | `thing_id` primary key; nullable `zone_id` references `zones`; optional `holder_id` or `container_id`; position and mutable item state. |

Characters and Things remain the same individual entities defined by the
character and item ontology. A character or Thing has one current zone through
its state row; a carried Thing follows its holder, and a contained Thing can
refer to its container. Authored starting placements from `PLACE.md` and
`GEOMETRY.md` seed those rows. Runtime movement updates them. Connections are
not child zones: each has endpoint zones and can have a map anchor in its
source zone.

## Classification examples

| Current concept | Database representation |
|---|---|
| Driftmoor Town | A zone with child zones, a description, facts, and a town spatial frame. Its volume can extend above and below the mapped terrain. |
| Broken Lantern | A child zone of Driftmoor. Its building volume can be represented in the town frame; its interior can own a local frame with child room/visibility zones. |
| Fey Glade's `POOL` and `TRAIL` | Child zones with closed volumes in the Fey Glade frame; containment is independent of adjacency and visibility rules. |
| `to_tavern` or a trail exit | A `zone_connections` row with source and destination zones and an optional anchor. |
| Greywater River or a road | A geographic `spatial_feature` with one or more 3D paths, surfaces, or volumes; it may also support separate travel connections. |
| A carved stone that can be examined or moved | A Thing instance located in a zone, not a geographic feature. |
| A magical barrier | A spatial feature with boundary behavior/rules, rather than a connection or a movable Thing. |

## Migration sequence

1. **Done:** Resolve stable place IDs and parent/child containment from place
   directories; import named `PLACE.md` zones and facts.
2. **Done:** Import resident character references and starting positions,
   scene frames, 2D outlines as surfaces, landmarks, impassable regions,
   visibility ranges, and resolvable map connections.
3. **Remaining:** Author vertical extents and polygon faces, then import closed
   polyhedral volumes, authored boundary behavior, and geographic features
   with their appropriate 3D geometry.
4. **Remaining:** Link movable Things to starting zones and positions.
5. Switch loaders and transition/map code to the structured records, keeping
   the current Markdown parser only as the import path.

This keeps geography out of the Things catalog while allowing Roads and Rivers
to be represented as both visible features and, where appropriate, travel
routes. A route is a graph edge; the road or river's drawn course is spatial
feature geometry.

## 3D geometry policy

Zones use closed polyhedral volumes made from polygonal faces. Every face has
any number of ordered 3D vertices; geometry is not limited to a fixed number
of points. A closed volume must have a valid closed boundary. Roads, rivers,
trails, sight boundaries, and other features may instead use open 3D paths or
surfaces. Their visual geometry is separate from any travel connections.

Existing Markdown often provides 2D outlines or a render layer, without a
floor-to-ceiling extent. The importer preserves arbitrary-count outline points
as surfaces at the scene's neutral z plane. It does not treat `render_z` as
physical elevation or infer physical walls. Those outlines can become closed
volumes after vertical bounds and face topology are authored. The runtime can
continue using top-down projections while movement, collision, and visibility
logic later adopts the full 3D geometry.
