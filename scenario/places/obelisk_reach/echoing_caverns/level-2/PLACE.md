# PLACE.md — The Freight Quarter of the Echoing Caverns

## Description and Atmosphere
The Freight Quarter is a series of storage and labor chambers carved into the
cavern wall near the level transition points. The air smells of damp earth,
old grain, and the faint sulfurous tang of beast pens. Torches burn in wall
brackets along the main corridors, but side chambers dim quickly. The broken
lift shaft connects to level 1 above; the gate of two peoples leads down to
level 3.

## Resident NPCs and Creatures

### freight_master_goblin
- **type:** creature
- **creature_file:** scenario/creatures/intelligent/goblin/freight_master/CREATURE.md
- **soul_file:** scenario/creatures/intelligent/goblin/freight_master/SOUL.md
- **identity_file:** scenario/creatures/intelligent/goblin/freight_master/IDENTITY.md
- **scene_handle:** the freight master
- **position:** 26, 134, 0
- **activation:** zone_entry:Factor's Office
- **faction:** neutral

### freight_spider
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/giant_spider/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/giant_spider/IDENTITY.md
- **soul:** A solitary freight-quarter spider. Hunt small animals among the stores, maintain sensing webs, and withdraw from serious injury. No automatic chamber-entry attack.
- **scene_handle:** the freight-quarter spider
- **position:** 103, 140, 0
- **faction:** predator

### cave_rat_1
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/cave_rat/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/cave_rat/IDENTITY.md
- **soul_file:** scenario/creatures/miscellaneous/cave_rat/SOUL.md
- **scene_handle:** a cave rat
- **position:** 96, 137, 0
- **faction:** neutral

### cave_rat_2
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/cave_rat/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/cave_rat/IDENTITY.md
- **soul_file:** scenario/creatures/miscellaneous/cave_rat/SOUL.md
- **scene_handle:** another cave rat
- **position:** 57, 110, 0
- **faction:** neutral

### cave_cricket_1
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/cave_cricket/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/cave_cricket/IDENTITY.md
- **soul_file:** scenario/creatures/miscellaneous/cave_cricket/SOUL.md
- **scene_handle:** a giant cave cricket
- **position:** 114, 140, 0
- **faction:** neutral

### cave_cricket_2
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/cave_cricket/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/cave_cricket/IDENTITY.md
- **soul_file:** scenario/creatures/miscellaneous/cave_cricket/SOUL.md
- **scene_handle:** another giant cave cricket
- **position:** 36, 61, 0
- **faction:** neutral

### pen_lizard_1
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/giant_lizard/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/giant_lizard/IDENTITY.md
- **soul_file:** scenario/creatures/miscellaneous/giant_lizard/SOUL.md
- **scene_handle:** a chained giant lizard
- **position:** 91, 55, 0
- **faction:** neutral
- **movement_radius:** 5

### pen_lizard_2
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/giant_lizard/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/giant_lizard/IDENTITY.md
- **soul_file:** scenario/creatures/miscellaneous/giant_lizard/SOUL.md
- **scene_handle:** a second chained giant lizard
- **position:** 104, 70, 0
- **faction:** neutral
- **movement_radius:** 5

### pen_lizard_3
- **type:** creature
- **creature_file:** scenario/creatures/miscellaneous/giant_lizard/CREATURE.md
- **identity_file:** scenario/creatures/miscellaneous/giant_lizard/IDENTITY.md
- **soul_file:** scenario/creatures/miscellaneous/giant_lizard/SOUL.md
- **scene_handle:** a third chained giant lizard
- **position:** 105, 52, 0
- **faction:** neutral
- **movement_radius:** 5

### freight_shadowbeast
- **type:** creature
- **creature_file:** scenario/creatures/monsters/shadowbeast/CREATURE.md
- **identity_file:** scenario/creatures/monsters/shadowbeast/IDENTITY.md
- **soul_file:** scenario/creatures/monsters/shadowbeast/SOUL.md
- **scene_handle:** a shadowbeast scout
- **position:** 63, 34, 0
- **faction:** hostile

## Who Is Normally Here
- Freight master and two goblin underlings (Factor's Office)
- One or two beast handlers (Cistern/Cold Larder)
- Three tethered giant lizards in the pens; rats and cave crickets forage among stores and feed
- A solitary spider maintains sensing webs in the fungal stores
- Occasional shadowbeast scouts exploring from level 3

## Scene Introductions

### freight_master_goblin
A wiry goblin in patched leather greets you with a toothy smile that doesn't
reach his eyes. He stands near a heavy oak desk, a ledger open before him.
The air smells of damp parchment and old ink. Behind him, a metal door with a
rusted keyhole leads deeper into the facilities.

"Welcome, welcome, travelers! Just passing through, I expect? The freight
master is always happy to assist honest folk. Though..." His eyes flick to
the beast pens beyond. "There are rules. Must follow the rules. Now, what
brings you to the Freight Quarter?"

## Connections
- Level 1: broken lift shaft (DC 12 Strength to climb the collapsed lift cage)
- Level 3: gate of two peoples (requires turning the rusted gate lever)

## Dynamic State
*(Updated by monitor agent)*

- **Current status:** Active — freight operations in progress, beasts agitated
- **Recent events:** None yet — session not started
- **Active conditions:** Lift shaft partially collapsed; beasts growing restless

## Ecology Mechanics

The three penned lizards are explicit residents; the former creature-group
placeholder is removed. Rodents and large cave crickets provide smaller prey.
The spider is an additional resident, not the Level-1 vault spider relocated.
All resident z coordinates are heights above their local floor. Existing
mentions of underlings/handlers remain atmosphere unless separately authored.
Web items are defined in the zone files and GEOMETRY.md; WEBS.md gives their
contact volumes and durability. They initially transmit contact and slow
non-web-walkers, without automatic restraint or nutritional depletion.

Tethered lizards have an authored 5 ft movement radius. The gate lever puzzle
is descriptive; this ecology setup does not claim a working release mechanism.

The former draft puzzle blocks are retained as Narrative Challenges. Their
unsupported puzzle kinds previously prevented the entire puzzle registry
from loading; they are not executable gate, hazard or lock mechanisms yet.

Ecology placements follow the corrected Level-2 layout from Driftmoor main.
