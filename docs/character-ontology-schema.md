# Character Ontology and Structured Tables

**Status: schema and initial importer implemented.** Startup now creates these
tables and imports authored character profiles from the Markdown snapshot in
`authored_documents`. Runtime character reads have not yet been switched to
these typed tables.

## Model

Every individual actor is a row in `characters`. The table does not distinguish
players from NPCs. A character's species, reusable template, and class
memberships are independent relationships. Who controls the character (human,
LLM, or system) is a session/runtime assignment, not part of its identity.

| Table | Purpose | Key relationships |
|---|---|---|
| `creature_types` | Broad biological/game categories such as Humanoid, Beast, or Monstrosity. | One creature type can have many species. |
| `species` | Shared traits of a kind of being: human, elf, horse, shadowbeast, and so on. | `creature_type_id` references `creature_types`; a species can have many individual characters and templates. |
| `species_abilities` | One row per inherited species trait or ability, with structured parameters. | `species_id` references `species`. |
| `identity_profiles` | Parsed, mostly static identity material imported from an `IDENTITY.md`. | Characters and reusable templates may reference a profile. Preserve source document path for provenance. |
| `soul_profiles` | Behavioral and point-of-view instructions imported from a `SOUL.md`. | Characters and reusable templates may reference a profile; instance-specific profiles override template defaults. |
| `character_templates` | Reusable defaults from creature definitions or NPC archetypes: base statistics, attacks, features, and optional default identity/soul profiles. | Optional `species_id`; optional profile references. Examples include horse, shadowbeast, drow mage, and bandit. |
| `characters` | Individual beings, regardless of whether a human, LLM, or system acts for them. | `species_id` (nullable for legacy records without enough information); optional `template_id` and instance identity/soul profiles. Mutable location and condition remain in world state during this increment. |
| `character_classes` | Reusable class definitions for adventuring classes and NPC occupations/roles. Examples include Fighter, Magic-User, Miller, Soldier, and Spy. | A class can be associated with many characters. |
| `character_class_memberships` | Many-to-many association between individuals and their classes. Holds class-specific level or rank and whether a membership is concealed. | Composite key `(character_id, class_id)`; `character_id` references `characters`, `class_id` references `character_classes`. |

## Examples

| Individual | Species | Template | Class memberships |
|---|---|---|---|
| Bramble | Horse | Horse | none required |
| Aeliana | Wood Elf | optional | Ranger, level 2 |
| Aldren | Human | optional | Mayor (occupation/role) |
| A named shadowbeast | Shadowbeast | Shadowbeast | none required |
| A named drow mage | Drow | Drow Mage | optional; the stat template may already supply its combat profile |
| A tailor who is secretly a spy | Human | optional | Tailor; Spy (concealed) |

The `character_templates` table is not a second character table: it stores
reusable defaults. A named monster is an individual character row that points
to a species and usually a template. Template defaults can be overridden by
instance identity, soul, or mutable world state.

## Migration order

1. Add the tables and foreign-key relationships without changing runtime
   loading.
2. Import the `horse` definition and the Bramble/Thistle individual profiles
   as a pilot of templates, species, identity, and soul.
3. Import the remaining creature definitions and archetypes, then player and
   NPC identity/soul profiles as individual characters using the same tables.
4. Compare imported records with the current loaders, then switch runtime reads
   from Markdown parsing to structured rows.
5. Add character-control assignments separately so a human- or LLM-controlled
   character can change controller without changing the character record.

`character_state` is seeded with authored resident locations where `PLACE.md`
provides them. Character movement and other runtime reads/writes have not yet
been migrated to this typed state table; the existing `world_state` path still
serves runtime persistence. Player class fields and the primary NPC role phrase
are imported as class memberships; the full authored role wording remains in
the profile JSON. NPC secondary roles and concealed-role conventions still
need normalization.
