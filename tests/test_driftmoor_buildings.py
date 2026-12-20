"""Data-driven integration audit for every enterable Driftmoor building."""

import re
from pathlib import Path

import pytest

from engine.md_loader import configure_from_place_path, parse_scene_introductions
from engine.session import (
    _driftmoor_enter_doorway,
    _driftmoor_source_doorways,
    _entry_point_from_target_geometry,
    _infer_driftmoor_venue_transition,
    _infer_movement_destination,
    _next_zone_toward,
    _place_identity_metadata,
    _waypoint_for_zone,
)
from engine.geometry import _check_boundary_crossing, _check_impassable
from models.game_init import INITIAL_LOCATIONS
from models.geometry_loader import load_geometry
from models.space_time import Position


ROOT = Path(__file__).parent.parent
DRIFTMOOR = ROOT / "scenario" / "places" / "driftmoor"
NPCS = ROOT / "scenario" / "people" / "npcs"


def _town_buildings():
    """Every first-class building is discovered from Driftmoor's door table."""
    return tuple(_driftmoor_source_doorways("places/driftmoor"))


def test_every_authored_driftmoor_place_is_enterable():
    """A PLACE.md must not advertise a runtime place without geometry."""
    for place_file in DRIFTMOOR.glob("**/PLACE.md"):
        assert (place_file.parent / "GEOMETRY.md").is_file(), (
            f"{place_file.parent.relative_to(DRIFTMOOR)} has PLACE.md but no "
            "GEOMETRY.md; model it as an area in its parent or author an "
            "enterable scene"
        )


def test_forge_wall_marks_are_investigable_lore_bearing_item():
    cfg = configure_from_place_path("places/driftmoor/forge")
    marks = cfg.items["forge_wall_marks"]

    assert marks.position is not None
    assert marks.zone == "FORGE"
    assert marks.pickable is False
    assert "cold" in marks.description.lower()
    assert marks.find_interaction("examine") is not None
    assert marks.find_interaction("search") is not None
    assert (DRIFTMOOR / "forge" / "LORE.md").is_file()


def test_stable_clawed_tracks_are_an_investigable_scene_item():
    cfg = configure_from_place_path("places/driftmoor/stables")
    tracks = cfg.items["clawed_tracks"]

    assert tracks.position is not None
    assert tracks.position == Position(23.334, 4.768)
    assert tracks.zone == "STABLES"
    assert tracks.pickable is False
    assert "mistwood" in tracks.description.lower()
    assert tracks.find_interaction("examine") is not None
    assert tracks.find_interaction("investigate") is not None
    assert tracks.find_interaction("follow") is not None


def test_forge_and_stables_share_reciprocal_south_north_doorway():
    forge = load_geometry(DRIFTMOOR / "forge" / "GEOMETRY.md")
    stables = load_geometry(DRIFTMOOR / "stables" / "GEOMETRY.md")

    assert forge.connections["forge_to_stables"] == Position(22, 0)
    assert stables.connections["stable_to_forge"] == Position(22, 56.5)


def test_stables_render_both_authored_connection_doors():
    visuals = (DRIFTMOOR / "stables" / "VISUALS.md").read_text(
        encoding="utf-8")

    assert re.search(
        r"^\| street_door_visual \| \.\./floor_assets/door\.svg "
        r"\| stable_entrance \| [^|]+ \| 0 \|",
        visuals,
        re.MULTILINE,
    )
    assert (
        "| forge_door_visual | ../floor_assets/door.svg | "
        "forge_door | 22 | 56.5 |"
    ) in visuals

    geometry = load_geometry(DRIFTMOOR / "stables" / "GEOMETRY.md")
    assert geometry.landmarks["stable_entrance"] == Position(22, 0)
    assert geometry.connections["stable_to_street"] == Position(22, 0)


def test_moved_corral_connection_and_child_origin_share_town_footprint():
    town = load_geometry(DRIFTMOOR / "GEOMETRY.md")
    corral = load_geometry(DRIFTMOOR / "corral" / "GEOMETRY.md")
    doorway = town.connections["to_corral"]

    assert town.zone_at(doorway) == "CORRAL"
    footprint = town.zones["CORRAL"]
    xs = [vertex[0] for vertex in footprint.vertices]
    ys = [vertex[1] for vertex in footprint.vertices]
    assert max(xs) - min(xs) == 90
    assert max(ys) - min(ys) == 88
    assert corral.origin == Position(678, 10)


def test_forge_heat_zone_is_hidden_but_warns_on_entry():
    from types import SimpleNamespace

    forge_path = DRIFTMOOR / "forge" / "GEOMETRY.md"
    forge = load_geometry(forge_path)
    from engine.map_renderer import parse_geometry

    # It remains an engine boundary but is absent from presentation geometry.
    assert len(forge.boundaries) == 1
    assert parse_geometry(forge_path.read_text(encoding="utf-8"))["boundaries"] == []

    allowed, damage, log, stop = _check_boundary_crossing(
        "gilthaness", (15, 7, "FORGE"), (6.5, 13, "FORGE"),
        SimpleNamespace(race="wood elf", character_type="player"),
        forge.boundaries, None,
    )
    assert allowed and damage == 0 and stop is None
    assert "enters Forge Heat Zone" in log[0]
    assert "extreme heat" in log[0]


@pytest.mark.parametrize(
    "place_id,connection_name,door_x,door_y",
    _town_buildings(),
    ids=lambda value: str(value),
)
def test_driftmoor_building_is_enterable_and_loads_its_npcs(
    place_id, connection_name, door_x, door_y
):
    place_dir = DRIFTMOOR / place_id
    assert (place_dir / "PLACE.md").is_file()
    assert (place_dir / "GEOMETRY.md").is_file()
    place_type, aliases = _place_identity_metadata(place_dir / "PLACE.md")
    assert place_type
    assert aliases

    # Connection names are the public generic aliases used on the map:
    # to_fishmonger -> "enter the fishmonger", etc.
    alias = connection_name.removeprefix("to_").replace("_", " ")
    phrase = f"I enter the {alias}"
    assert _infer_driftmoor_venue_transition(
        phrase, "places/driftmoor", "TOWN_COMMON"
    ) == place_id
    assert _driftmoor_enter_doorway(
        phrase, "places/driftmoor", "TOWN_COMMON", None
    ) == (place_id, (door_x, door_y, ""))

    cfg = configure_from_place_path(f"places/driftmoor/{place_id}")
    assert cfg.scene_geometry is not None
    assert cfg.scene_geometry.place_path == f"places/driftmoor/{place_id}"
    assert set(cfg.characters) <= set(cfg.scene_geometry.starting_positions)
    for resident_id in cfg.characters:
        start = cfg.scene_geometry.starting_positions[resident_id]
        assert cfg.scene_geometry.zone_at(start)
        assert not any(
            obstacle.contains(start)
            for obstacle in cfg.scene_geometry.impassable
        )

    # The interior must author a reciprocal exit/arrival point back to town.
    assert _entry_point_from_target_geometry(
        f"places/driftmoor/{place_id}",
        "places/driftmoor",
        cfg.scene_geometry,
    ) is not None

    # Every initialized NPC assigned to this building must be instantiated by
    # its PLACE.md. Player starting locations are intentionally excluded.
    expected_npcs = {
        npc_dir.name
        for npc_dir in NPCS.iterdir()
        if npc_dir.is_dir() and INITIAL_LOCATIONS.get(npc_dir.name) == place_id
    }
    assert expected_npcs <= set(cfg.characters)

    introductions = parse_scene_introductions(
        (place_dir / "PLACE.md").read_text(encoding="utf-8")
    )
    assert expected_npcs <= set(introductions)

    # Every bold name under "Who Is Normally Here" must correspond to a
    # structured resident. This catches prose-only characters that disappear
    # when the place is loaded.
    text = (place_dir / "PLACE.md").read_text(encoding="utf-8")
    who_match = re.search(
        r"^## Who Is Normally Here\s*$\n(.*?)(?=^## |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    named_here = (
        re.findall(r"^\s*-\s*\*\*(.+?)\*\*", who_match.group(1), re.MULTILINE)
        if who_match
        else []
    )
    accepted_names = set()
    for resident_id, session in cfg.characters.items():
        accepted_names.add(resident_id.lower())
        display_name = session.character.name.lower()
        accepted_names.add(display_name)
        accepted_names.add(display_name.split()[0])
    for display_name in named_here:
        assert display_name.lower() in accepted_names


@pytest.mark.parametrize(
    "place_id,connection_name,door_x,door_y",
    _town_buildings(),
    ids=lambda value: str(value),
)
def test_driftmoor_child_origins_are_parent_local(
    place_id, connection_name, door_x, door_y
):
    town = load_geometry(DRIFTMOOR / "GEOMETRY.md")
    child = load_geometry(DRIFTMOOR / place_id / "GEOMETRY.md")

    footprint_name = town.zone_at(Position(door_x, door_y))
    assert footprint_name is not None
    footprint = town.zones[footprint_name]
    expected_x = min(vertex[0] for vertex in footprint.vertices)
    expected_y = min(vertex[1] for vertex in footprint.vertices)

    assert child.origin.x == pytest.approx(expected_x)
    assert child.origin.y == pytest.approx(expected_y)
    assert child.origin.z == pytest.approx(child.z_level - town.z_level)


def test_weary_traveler_upstairs_origin_is_parent_local():
    ground = load_geometry(DRIFTMOOR / "weary_traveler" / "GEOMETRY.md")
    upstairs = load_geometry(
        DRIFTMOOR / "weary_traveler" / "upstairs" / "GEOMETRY.md"
    )

    assert upstairs.origin == Position(0, 0, 9)
    assert upstairs.z_level == pytest.approx(ground.z_level + upstairs.origin.z)


def test_town_building_height_occludes_sight_across_common_ground():
    town = load_geometry(DRIFTMOOR / "GEOMETRY.md")
    # The barber shop stands directly between these two common-ground points.
    assert town.zone_at(Position(414, 340)) == "TOWN_COMMON"
    assert town.zone_at(Position(414, 430)) == "TOWN_COMMON"
    assert town.zone_ceiling_z["BARBER"] > 5
    assert not town.can_see(Position(414, 340), Position(414, 430))
    # The wall itself is visible, but a creature at the interior centroid is not.
    facade = town.zones["BARBER"].nearest_point(Position(414, 340))
    assert town.can_see(Position(414, 340), facade)
    assert not town.can_see(Position(414, 340), Position(414, 390))
    # A short unobstructed line across the street remains visible.
    assert town.can_see(Position(400, 340), Position(500, 340))


def test_broken_lantern_subplaces_have_geometry_and_reciprocal_entries():
    parent_path = "places/driftmoor/broken_lantern"
    parent = configure_from_place_path(parent_path)
    assert parent.scene_geometry is not None
    assert parent.scene_geometry.boundaries == []
    assert {
        "MAIN_ROOM", "BAR", "KITCHEN",
        "MEETING_ROOM", "STORAGE_ROOM", "STAIRWAY",
    } <= set(parent.scene_geometry.zones)

    expected = {
        "meeting_room": ("I enter the meeting room", (8.0, 25.0), (0, 23, 0)),
        "storage_room": ("I enter the storage room", (35.0, 30.0), (21.5, 23, 0)),
        "upstairs": ("I go upstairs", (23.399, 28.291), (0, 0, 9)),
    }
    for child_id, (phrase, doorway_xy, expected_origin) in expected.items():
        child_path = f"{parent_path}/{child_id}"
        child = configure_from_place_path(child_path)
        assert child.scene_geometry is not None
        assert child.scene_geometry.origin == Position(*expected_origin)
        assert _infer_driftmoor_venue_transition(
            phrase, parent_path, "MAIN_ROOM"
        ) == child_id
        doorway = _driftmoor_enter_doorway(
            phrase, parent_path, "MAIN_ROOM", parent.scene_geometry
        )
        assert doorway is not None
        assert doorway[0] == child_id
        assert doorway[1][:2] == doorway_xy
        assert _entry_point_from_target_geometry(
            child_path, parent_path, child.scene_geometry
        ) is not None
        assert _infer_driftmoor_venue_transition(
            "I exit", child_path, next(iter(child.scene_geometry.zones))
        ) == "broken_lantern"


def test_broken_lantern_bedroom_is_a_first_class_movement_target():
    cfg = configure_from_place_path("places/driftmoor/broken_lantern/upstairs")
    destination = _infer_movement_destination(
        "enter bedroom 1",
        cfg.scene_geometry,
        (20.0, 27.5, "UPSTAIRS_HALL"),
        {"UPSTAIRS_HALL"},
    )
    assert destination is not None
    assert destination[0] < 13
    assert destination[1] > 10


def test_salt_and_iron_upper_floor_is_a_reciprocal_place():
    parent_path = "places/driftmoor/salt_and_iron"
    child_path = f"{parent_path}/upper_floor"
    parent = configure_from_place_path(parent_path)
    child = configure_from_place_path(child_path)

    assert child.scene_geometry.origin == Position(0, 0, 9)
    assert _infer_driftmoor_venue_transition(
        "I go upstairs", parent_path, "BACK_STORE"
    ) == "upper_floor"
    doorway = _driftmoor_enter_doorway(
        "I go upstairs", parent_path, "BACK_STORE", parent.scene_geometry
    )
    assert doorway == ("upper_floor", (29.0, 26.0, "BACK_STORE"))
    assert _infer_driftmoor_venue_transition(
        "I go downstairs", child_path, "STAIR_LANDING"
    ) == "salt_and_iron"


def test_dustcloaks_living_loft_is_an_enterable_second_story():
    parent_path = "places/driftmoor/dustcloaks_curios"
    child_path = f"{parent_path}/living_loft"
    parent = configure_from_place_path(parent_path)
    child = configure_from_place_path(child_path)

    assert child.scene_geometry.origin == Position(6.5, 13, 9)
    assert child.scene_geometry.z_level == pytest.approx(
        parent.scene_geometry.z_level + 9
    )
    assert _infer_driftmoor_venue_transition(
        "I go upstairs", parent_path, "BACKROOM"
    ) == "living_loft"
    assert _entry_point_from_target_geometry(
        child_path, parent_path, child.scene_geometry
    ) is not None

    # A direct "go upstairs" route from the public shop must pass through
    # the broad curtained arch instead of clipping the partition wall.
    allowed, log, _stop = _check_impassable(
        "visitor",
        (13.0, 6.5, "SHOPFRONT"),
        (22.5, 18.0, "BACKROOM"),
        parent.scene_geometry.impassable,
        parent.scene_geometry.zones,
    )
    assert allowed, log


def test_broken_lantern_items_live_in_their_physical_subplaces():
    base = "places/driftmoor/broken_lantern"
    main = configure_from_place_path(base)
    meeting = configure_from_place_path(f"{base}/meeting_room")
    storage = configure_from_place_path(f"{base}/storage_room")

    assert {"ledger_book", "sealed_letter"}.isdisjoint(main.items)
    assert set(meeting.items) == {"ledger_book", "round_table", "sealed_letter"}
    assert {
        "spare_blanket", "crate_saltfish", "candle_stub_bundle"
    }.isdisjoint(main.items)
    assert set(storage.items) == {
        "spare_blanket", "crate_saltfish", "candle_stub_bundle"
    }


def test_broken_lantern_knife_uses_a_weapon_profile_and_local_description():
    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    knife = cfg.items["kitchen_knife"]
    assert knife.pickable
    assert knife.weapon.id == knife.id
    assert knife.weapon.damage_dice == "1d4"
    assert "light" in knife.weapon.properties
    assert "chopped onions and carrots" in knife.description


@pytest.mark.parametrize(
    "start",
    [
        (24.5, 27.5, "STAIRWAY"),
        (30.0, 30.0, "STORAGE_ROOM"),
        (15.0, 10.0, "MAIN_ROOM"),
        (7.0, 17.0, "STAGE"),
    ],
)
def test_broken_lantern_meeting_room_has_a_clear_routed_approach(start):
    geometry = load_geometry(DRIFTMOOR / "broken_lantern" / "GEOMETRY.md")
    position = start

    for _ in range(5):
        if position[2] == "MEETING_ROOM":
            break
        next_zone = _next_zone_toward(
            geometry, position[2], "MEETING_ROOM"
        ) or "MEETING_ROOM"
        waypoint = _waypoint_for_zone(
            character_id="visitor",
            current_positions={"visitor": position},
            scene_geometry=geometry,
            target_zone=next_zone,
        )
        assert waypoint is not None
        # _waypoint_for_zone can return a closer, verified-reachable point
        # that's still in the actor's *current* zone (lining up a clean
        # crossing next turn) rather than one genuinely in next_zone that
        # would clip the wall its door sits in — same as the real engine
        # caller, trust the actual zone the point resolves to, not the
        # zone that was requested.
        real_zone = geometry.zone_at(Position(waypoint[0], waypoint[1])) or next_zone
        allowed, log, _stop = _check_impassable(
            "visitor",
            position,
            (waypoint[0], waypoint[1], real_zone),
            geometry.impassable,
            geometry.zones,
        )
        assert allowed, log
        position = (waypoint[0], waypoint[1], real_zone)

    assert position[2] == "MEETING_ROOM"


def test_weary_traveler_numbered_room_chooses_its_own_door_from_the_stairs():
    cfg = configure_from_place_path("places/driftmoor/weary_traveler/upstairs")
    for number in range(1, 7):
        door = cfg.scene_geometry.landmarks[f"guest_room_{number}_door"]
        assert _infer_movement_destination(
            f"I go to room {number}", cfg.scene_geometry,
            (27.5, 5, "STAIR_LANDING"),
        ) == (door.x, door.y, "")


def test_weary_traveler_guest_chests_are_containers_with_usable_lids():
    from engine.manipulation import place_on_surface, resolve_drop_surface
    from models.thing import CONTAINER, SUPPORTS_ITEMS, Thing

    cfg = configure_from_place_path("places/driftmoor/weary_traveler/upstairs")
    for room in range(1, 7):
        iid = f"guest_room_{room}_chest"
        assert iid not in cfg.scene_geometry.landmarks
        chest = cfg.items[iid]
        assert {CONTAINER, SUPPORTS_ITEMS} <= chest.affordances
        assert chest.zone == f"GUEST_ROOM_{room}"
        pack = Thing("backpack")
        surface, error = resolve_drop_surface(
            f"drop my backpack on Room {room} chest", cfg.items,
            (chest.position.x, chest.position.y),
        )
        assert (surface, error) == (chest, None)
        place_on_surface(pack, chest)
        assert pack.position.z == chest.position.z + 1.5
