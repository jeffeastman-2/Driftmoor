"""Acceptance tests for mutable world state across place changes and restarts."""

from models.space_time import Position
from models.thing import Thing
from pathlib import Path
from types import SimpleNamespace as NS


ROOM_PLACE = "places/driftmoor/weary_traveler/upstairs"
TAVERN_PLACE = "places/driftmoor/weary_traveler"


def test_dropped_pack_survives_leaving_returning_and_database_reopen(
    tmp_path, monkeypatch,
):
    """A pack dropped in the upstairs room remains there after a tavern visit
    and after reopening the world's SQLite database.
    """
    import engine.world_db as world_db
    from engine.scene_manager import TurnResult
    from engine.session import _handle_item_transfer, _save_turn

    db_path = tmp_path / "world.sqlite3"
    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(db_path))
    monkeypatch.setattr(world_db, "_active_database", None)

    # Enter the rented room and drop the pack on the floor in guest room 1.
    character_id = "gilthaness"
    character_session = NS(
        character=NS(
            id=character_id,
            name="Gilthaness",
            inventory=["gilthaness_pack"],
            hands=2,
            current_hp=10,
            hp=10,
        ),
        scene_handle="Gilthaness",
        wielded=[],
        held_items=["gilthaness_pack"],
        episodic_memory=[],
    )
    characters = {character_id: character_session}
    pack = Thing(
        id="gilthaness_pack",
        label="Gilthaness's pack",
        pickable=True,
        holder=character_id,
        zone="GUEST_ROOM_1",
    )
    items = {pack.id: pack}
    _handle_item_transfer(
        transfer_verb="drop",
        item_obj=pack,
        label=pack.label,
        character_id=character_id,
        characters=characters,
        active_characters={character_id},
        current_positions={character_id: (5.0, 19.0, "GUEST_ROOM_1")},
        intent_text="drop my pack",
        actor_zone="GUEST_ROOM_1",
        turn_num=1,
        game_time=None,
        attack_log=[],
        recent_events=[],
        cs=character_session,
        authored_response=None,
    )
    assert pack.holder is None
    assert character_session.character.inventory == []

    _save_turn(
        tmp_path / "checkpoints",
        1,
        TurnResult(turn=1, initiative_order=[]),
        characters,
        active_characters=set(),
        current_positions={character_id: (5.0, 19.0, "GUEST_ROOM_1")},
        items=items,
        scene_place_path=ROOM_PLACE,
    )

    # Leave for the common room, then load it through the same place loader
    # used by scene transitions. The tavern has no copy of the dropped pack.
    from engine.md_loader import configure_from_place_path

    tavern = configure_from_place_path(TAVERN_PLACE)
    assert "gilthaness_pack" not in tavern.items

    # Simulate a process restart: discard the cached repository and reopen the
    # same on-disk world database before loading the upstairs place again.
    monkeypatch.setattr(world_db, "_active_database", None)
    room = configure_from_place_path(ROOM_PLACE)

    # Gilthaness is not a resident declared in this room's PLACE.md, but the
    # session carries him through place transitions. His saved world position
    # still needs to seed the destination geometry when the room is reloaded.
    assert character_id not in room.characters
    restored_position = room.scene_geometry.starting_positions[character_id]
    assert (restored_position.x, restored_position.y) == (5.0, 19.0)

    # Once the session adds its carried actor to the destination cast, the
    # same restore path hydrates the actor's character state as well.
    restored_actor = NS(
        character=NS(inventory=[], current_hp=1, hp=10),
        wielded=[],
        held_items=[],
    )
    world_db.restore_place_state(
        ROOM_PLACE,
        characters={character_id: restored_actor},
        starting_positions=room.scene_geometry.starting_positions,
        scene_geometry=room.scene_geometry,
    )
    assert restored_actor.character.inventory == []
    assert restored_actor.character.current_hp == 10

    assert "gilthaness_pack" in room.items
    restored_pack = room.items["gilthaness_pack"]
    assert restored_pack.holder is None
    assert restored_pack.zone == "GUEST_ROOM_1"
    assert (restored_pack.position.x, restored_pack.position.y) == (5.0, 19.0)


def test_fresh_world_reset_reimports_authored_documents_and_clears_state(
    tmp_path, monkeypatch,
):
    import engine.world_db as world_db

    db_path = tmp_path / "world.sqlite3"
    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(db_path))
    monkeypatch.setattr(world_db, "_active_database", None)

    db = world_db.ensure_world_database()
    authored_path = Path("scenes/driftmoor.md")
    authored_source = authored_path.read_text(encoding="utf-8")
    db.save_states([
        {
            "entity_type": "character", "entity_id": "gilthaness",
            "place_id": "places/driftmoor", "event_type": "character_state_changed",
            "state": {"x": 999.0, "y": 888.0, "zone": "TOWN_COMMON"},
        },
    ])
    with db.connect() as connection:
        connection.execute(
            "UPDATE authored_documents SET content = ? WHERE path = ?",
            ("stale database copy", "scenes/driftmoor.md"),
        )

    fresh = world_db.reset_world_database()

    assert fresh.path == db_path.resolve()
    assert fresh.read_document("scenes/driftmoor.md") == authored_source
    assert fresh.get_state("character", "gilthaness") is None


def test_dropped_kit_weapon_stays_dropped_after_database_reopen(
    tmp_path, monkeypatch,
):
    """A dropped weapon is not recreated from the authored identity on resume."""
    import engine.world_db as world_db
    from engine.manipulation import _drop_weapon_to_ground
    from engine.md_loader import configure_from_md
    from engine.session import _persist_world_state

    db_path = tmp_path / "world.sqlite3"
    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(db_path))
    monkeypatch.setattr(world_db, "_active_database", None)

    cfg = configure_from_md(Path("scenes/driftmoor.md"))
    character_id = "gilthaness"
    cs = cfg.characters[character_id]
    crossbow = next(w for w in cs.weapons if "crossbow" in w.name.lower())
    start = cfg.scene_geometry.starting_positions[character_id]
    zone = cfg.scene_geometry.zone_at(start) or "TOWN_COMMON"
    _drop_weapon_to_ground(
        cs, crossbow, cfg.items, (start.x, start.y, zone), zone, character_id,
    )
    _persist_world_state(
        characters=cfg.characters,
        current_positions={character_id: (start.x, start.y, zone)},
        items=cfg.items,
        scene_place_path=cfg.scene_geometry.place_path,
    )

    assert all(w.id != crossbow.id for w in cs.weapons)
    assert cfg.items[crossbow.id].holder is None

    # Reopen and rebuild from authored files plus the mutable world database.
    monkeypatch.setattr(world_db, "_active_database", None)
    resumed = configure_from_md(Path("scenes/driftmoor.md"))
    resumed_cs = resumed.characters[character_id]
    assert all(w.id != crossbow.id for w in resumed_cs.weapons)
    dropped = resumed.items[crossbow.id]
    assert dropped.holder is None
    assert dropped.weapon.id == crossbow.id


def test_dropped_character_pack_stays_out_of_loadout_after_database_reopen(
    tmp_path, monkeypatch,
):
    import engine.world_db as world_db
    from engine.manipulation import _drop_pack_thing_to_ground
    from engine.md_loader import configure_from_md
    from engine.session import _persist_world_state

    db_path = tmp_path / "world.sqlite3"
    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(db_path))
    monkeypatch.setattr(world_db, "_active_database", None)

    cfg = configure_from_md(Path("scenes/driftmoor.md"))
    character_id = "gilthaness"
    cs = cfg.characters[character_id]
    pack = next(thing for thing in cs.pack if thing.id == "gils_pack")
    start = cfg.scene_geometry.starting_positions[character_id]
    zone = cfg.scene_geometry.zone_at(start) or "TOWN_COMMON"
    _drop_pack_thing_to_ground(
        cs, pack, cfg.items, (start.x, start.y, zone), zone, character_id,
    )
    _persist_world_state(
        characters=cfg.characters,
        current_positions={character_id: (start.x, start.y, zone)},
        items=cfg.items,
        scene_place_path=cfg.scene_geometry.place_path,
    )

    monkeypatch.setattr(world_db, "_active_database", None)
    resumed = configure_from_md(Path("scenes/driftmoor.md"))
    resumed_cs = resumed.characters[character_id]
    assert all(thing.id != "gils_pack" for thing in resumed_cs.pack)
    assert resumed.items["gils_pack"].holder is None
    assert resumed_cs.armor is not None


def test_surface_questions_ground_items_brought_into_a_place(tmp_path, monkeypatch):
    from engine.manipulation import place_on_surface
    from engine.md_loader import configure_from_place_path
    from engine.session import _answer_perception_question, _persist_world_state
    from engine import world_db
    from models.thing import SUPPORTS_ITEMS

    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(tmp_path / "world.sqlite3"))
    monkeypatch.setattr(world_db, "_active_database", None)
    place = "places/driftmoor/broken_lantern"
    tavern = configure_from_place_path(place)
    table = tavern.items["table_4"]
    dagger = Thing("traveler_dagger", label="Traveler Dagger", pickable=True)
    stool = Thing("traveler_stool", label="Traveler Stool", position=table.position,
                  zone=table.zone, pickable=True, furniture_profile="stool",
                  surface_height_ft=2.5, affordances={SUPPORTS_ITEMS})
    for item in (dagger, stool):
        assert item.id not in tavern.items

    def save_and_ask(destination, surface, question):
        place_on_surface(dagger, surface)
        _persist_world_state(
            characters={}, current_positions={}, items={dagger.id: dagger, stool.id: stool},
            scene_place_path=destination,
        )
        monkeypatch.setattr(world_db, "_active_database", None)
        reloaded = configure_from_place_path(destination)
        assert reloaded.items[dagger.id].position == dagger.position
        assert reloaded.items[stool.id].pickable
        return _answer_perception_question(
            question, context=None, characters={}, actor_zone=surface.zone,
            scene_geometry=None, items=reloaded.items,
        )

    assert save_and_ask(place, table, "is there a traveler dagger on a table?") == (
        "Yes. The Traveler Dagger is on Table 4."
    )
    room = configure_from_place_path(ROOM_PLACE)
    assert all(item.furniture_profile != "stool" for item in room.items.values())
    stool.position = Position(3, 12, 4)
    stool.zone = "GUEST_ROOM_1"
    assert save_and_ask(ROOM_PLACE, stool, "is there a traveler dagger on the traveler stool?") == (
        "Yes. The Traveler Dagger is on Traveler Stool."
    )


def test_catalog_rows_and_moved_instances_resume_without_source_files(tmp_path, monkeypatch):
    from engine import world_db
    from engine.latn_integration import build_context
    from engine.latn_resolver import resolve_world_query
    from engine.manipulation import place_on_surface
    from engine.md_loader import configure_from_place_path
    from engine.session import _persist_world_state

    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(tmp_path / "world.sqlite3"))
    monkeypatch.setattr(world_db, "_active_database", None)
    tavern_place = "places/driftmoor/broken_lantern"
    origin = configure_from_place_path(tavern_place)
    stool = origin.items["bar_stool_2"]
    dagger = Thing("brought_dagger", label="Dagger", pickable=True)
    stool.zone = "GUEST_ROOM_1"
    stool.position = Position(3, 12, 4)
    place_on_surface(dagger, stool)
    _persist_world_state(
        characters={}, current_positions={}, items={thing.id: thing for thing in (stool, dagger)},
        scene_place_path=ROOM_PLACE,
    )

    def reject_source_read(*_args, **_kwargs):
        raise AssertionError("Resume attempted to read source Markdown")

    monkeypatch.setattr(Path, "read_text", reject_source_read)
    monkeypatch.setattr(world_db, "_active_database", None)
    db = world_db.open_resume_world_database()
    with db.connect() as connection:
        assert connection.execute(
            "SELECT name FROM item_catalog_entries WHERE catalog = 'weapons' AND type_id = 'dagger'"
        ).fetchone()["name"] == "Dagger"
        row = connection.execute(
            "SELECT place_id, zone, z FROM item_instances WHERE item_id = ?", (dagger.id,),
        ).fetchone()
        assert tuple(row) == (ROOM_PLACE, stool.zone, dagger.position.z)
    assert db.read_document("scenario/things/FURNITURE.md") is None
    assert db.read_document("scenario/things/WEAPONS.md") is None

    restored = configure_from_place_path(ROOM_PLACE)
    lexicon, adapter = build_context(restored.items, {}, stool.zone)
    query = resolve_world_query("is there a dagger on a stool?", lexicon=lexicon, adapter=adapter)
    assert query.focus_entity.entity_id == dagger.id
    assert query.surface_entity.entity_id == stool.id
    former_place = configure_from_place_path(tavern_place)
    assert {stool.id, dagger.id}.isdisjoint(former_place.items)


def test_resume_without_world_db_does_not_import(tmp_path, monkeypatch):
    import pytest
    from engine import world_db

    path = tmp_path / "missing.sqlite3"
    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(path))
    with pytest.raises(RuntimeError, match="requires an existing world database"):
        world_db.open_resume_world_database()
    assert not path.exists()


def test_runtime_loaders_use_imported_scene_and_map_records(tmp_path, monkeypatch):
    from engine import world_db
    from engine.map_renderer import load_map_geometry, render_turn_slider_html
    from models.shop_catalog import ShopCatalog
    from engine.md_loader import configure_from_md, configure_from_place_path

    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(tmp_path / "world.sqlite3"))
    monkeypatch.setattr(world_db, "_active_database", None)
    world_db.ensure_world_database()

    def reject_document_read(*_args, **_kwargs):
        raise AssertionError("Runtime tried to read an authored Markdown body")

    monkeypatch.setattr(world_db.WorldDatabase, "read_document", reject_document_read)
    monkeypatch.setattr(world_db, "_active_database", None)
    world_db.open_resume_world_database()
    town = configure_from_md(Path("scenes/driftmoor.md"))
    assert "gilthaness" in town.characters
    tavern = configure_from_place_path("places/driftmoor/broken_lantern")
    assert {"table_4", "bar_stool_2"} <= tavern.items.keys()
    assert load_map_geometry(Path(tavern.geometry_path))["items"]["table_4"][2] == "Table 4"
    shop = ShopCatalog.from_places_root(Path("scenario/places/driftmoor"))
    assert shop.entries_for("tess")
    output = tmp_path / "map.html"
    render_turn_slider_html(Path(tavern.geometry_path), output, snapshot_dir=tmp_path)
    assert output.is_file()
