"""Silk life cycle, including actual turn resolution and SQLite recovery."""
import asyncio
import json
from pathlib import Path

import pytest

from engine.md_loader import configure_from_md
from engine.player_router import PlayerLeft
from engine.scene_manager import RoleSet
from engine.session import run_session, _persist_world_state
from engine.webs import (spin_web, trample_webs, decay_webs, live_webs, contacts,
                         damage_web, DECAY_MINUTES)
from models.space_time import Position, Polygon, GameTime

SPIDER = "freight_spider"
RAT = "cave_rat_1"


@pytest.fixture
def scene():
    return configure_from_md(Path(__file__).resolve().parents[1] / "scenes/echoing_caverns_level2.md")


def spin(scene, origin=(90, 130), direction="east", **kwargs):
    actor = scene.characters[SPIDER]
    return spin_web(SPIDER, actor.character, origin, direction, scene.scene_geometry,
                    scene.items, actor.condition, **kwargs)


def test_connected_sheets_repair_and_decay(scene):
    actor = scene.characters[SPIDER]
    before = actor.condition.extensions.get("hunger", 0)
    sheet = spin(scene)
    assert json.loads(sheet.state["web_bounds"]) == [90, 127.5, 95, 132.5, -55, -53]
    assert actor.condition.extensions["hunger"] == pytest.approx(before + .01)
    with pytest.raises(ValueError, match="full strength"):
        spin(scene)
    assert actor.condition.extensions["hunger"] == pytest.approx(before + .01)
    second = spin(scene, (95, 130))
    positions = {SPIDER: (90, 130, ""), RAT: (99, 130, "")}

    def sense():
        return contacts(SPIDER, scene.scene_geometry, positions, set(positions),
                        scene.characters, scene.items)

    assert sense()
    damage_web(sheet, 5)
    assert not sense()
    assert spin(scene) is sheet
    assert sense()
    decay_webs(scene.items, DECAY_MINUTES - 1)
    assert sense()
    decay_webs(scene.items, 1)
    assert sheet.id not in live_webs(scene.items)
    assert float(second.state["web_hp"]) == 4
    assert float(scene.items["store_web_west"].state["web_hp"]) == 4


def test_invalid_placement(scene):
    actor = scene.characters[SPIDER]
    before = dict(actor.condition.extensions)
    with pytest.raises(ValueError):
        spin(scene, (103, 140))
    with pytest.raises(ValueError):
        spin(scene, (83, 130), "west")
    with pytest.raises(ValueError):
        spin(scene, height=5)
    scene.scene_geometry.impassable.append(Polygon([(91,129), (92,129), (92,130)]))
    with pytest.raises(ValueError):
        spin(scene)
    assert actor.condition.extensions == before
    actor.condition.extensions["hunger"] = 1
    with pytest.raises(ValueError, match="hungry"):
        spin(scene)


def test_trampling(scene):
    sheet = spin(scene)
    def cross(cid, height=0):
        return trample_webs(scene.characters[cid], (89,130), (96,130),
                            scene.scene_geometry, scene.items, height=height)
    assert not cross(SPIDER)
    assert not cross(RAT, 3)
    assert cross(RAT)[sheet.id] == pytest.approx(.5)
    assert cross("pen_lizard_1")[sheet.id] == pytest.approx(3)
    assert cross("pen_lizard_1")[sheet.id] == pytest.approx(1.5)
    assert not cross(RAT)


def turn(scene, actor, command, origin):
    async def respond(system, user):
        return f"**INTENT** — {command}\n**MOVEMENT** — none\n**TARGET** — none"
    result = asyncio.run(run_session(
        {actor: scene.characters[actor]}, {actor: RoleSet(player_left=PlayerLeft(call_llm=respond))},
        num_turns=1, scene_geometry=scene.scene_geometry, items=scene.items,
        game_time=GameTime(12, 0, 1, "summer", 10, 0),
        initial_positions={actor: (*origin, "FUNGAL STORES")},
    ))
    return result.turns[0].character_results[0].adjudication


def test_turn_and_resume(scene, tmp_path, monkeypatch):
    import engine.world_db as db
    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(tmp_path / "silk.sqlite3"))
    monkeypatch.setattr(db, "_active_database", None)
    assert not turn(scene, RAT, "Spin a web east.", (90, 130)).approved
    action = turn(scene, SPIDER, "I spin a web east.", (90, 130))
    assert action.approved and action.new_position is None
    sheet, = [v for k,v in scene.items.items() if k.startswith("silk_")]
    assert float(sheet.state["web_minutes"]) == 10
    turn(scene, RAT, "I move to [96,130].", (89,130))
    assert float(sheet.state["web_hp"]) == pytest.approx(4.5)
    place = scene.scene_geometry.place_path
    _persist_world_state(characters={}, current_positions={}, items=scene.items, scene_place_path=place)
    monkeypatch.setattr(db, "_active_database", None)
    restored = {}
    db.restore_place_state(place, items=restored)
    assert restored[sheet.id].state == sheet.state
    assert restored[sheet.id].position == sheet.position


def test_walk_stops_before_silk(scene):
    sheet = spin(scene)
    scene.scene_geometry.impassable.append(
        Polygon([(88, 126), (89, 126), (89, 133), (88, 133)])
    )
    result = turn(scene, RAT, "I move to [96,130].", (86,130))
    assert result.new_position[0] < 90
    assert float(sheet.state["web_hp"]) == 5


def test_waypoints_damage_only_crossed_silk(scene):
    sheet = spin(scene)
    turn(scene, RAT, "I move to [96,130], [96,125].", (89,130))
    assert float(sheet.state["web_hp"]) == pytest.approx(4.5)


@pytest.mark.parametrize("direction, center", [
    ("north", (100, 129.5)), ("south", (100, 124.5)),
    ("west", (97.5, 127)), ("east", (102.5, 127)),
])
def test_cardinal_placement(scene, direction, center):
    sheet = spin(scene, (100,127), direction)
    assert sheet.position == Position(*center)


def test_shadowbeast_crossing_alerts_spider_and_breaks_silk(scene):
    beast = "freight_shadowbeast"
    sheet = spin(scene)
    positions = {SPIDER: (90, 130, ""), beast: (93, 130, "")}

    def sensed():
        return {contact["track_id"] for contact in contacts(
            SPIDER, scene.scene_geometry, positions, set(positions),
            scene.characters, scene.items,
        )}

    assert beast in sensed()
    from models.body_geometry import body_from_identity
    body = body_from_identity(scene.characters[beast].identity, None)
    assert (body.width, body.depth, body.height) == (2, 5, 3)
    for remaining in (3, 1, 0):
        trample_webs(scene.characters[beast], (89, 130), (96, 130),
                     scene.scene_geometry, scene.items)
        assert float(sheet.state["web_hp"]) == remaining
    assert beast not in sensed()
