from types import SimpleNamespace as NS

from engine.md_loader import configure_from_place_path
from engine.posture import (
    apply_posture,
    resolve_seating_target,
    resolve_posture,
    settle_posture,
)
from models.character import PlayerCharacter


def _cs():
    character = PlayerCharacter(
        id="gilthaness", name="Gilthaness", race="Elf",
        character_type="player", conditions=[],
    )
    return NS(character=character, posture="standing")


def test_latn_resolves_common_posture_phrasings():
    expected = {
        "I sit in the chair": "seated",
        "I take a seat": "seated",
        "I stand up": "standing",
        "I rise": "standing",
        "I kneel": "kneeling",
        "I crouch": "kneeling",
        "I lie down": "prone",
        "I go prone": "prone",
    }
    for phrase, posture in expected.items():
        assert resolve_posture(phrase) == posture, phrase


def test_definite_seat_requires_clarification_and_indefinite_seat_uses_nearest():
    cfg = configure_from_place_path("places/driftmoor/rusty_razor")
    assert "barber_chair_1" not in cfg.scene_geometry.landmarks
    position = (8.0, 6.5, "SHOP")

    def seat(text):
        return resolve_seating_target(text, cfg.items, cfg.scene_geometry, position)

    target, question = seat("I sit in the chair")
    assert target is None and question.startswith("Ambiguous: Please be more explicit")
    assert seat("I sit in a chair") == ((8.34, 5.574, "SHOP"), None)
    assert seat("I sit in the Barber Chair 1") == ((4.82, 5.588, "SHOP"), None)
    assert seat("I sit on the floor") == (None, None)
    assert seat("I sit on the potbelly stove")[1] is not None


def test_bar_stools_use_live_thing_position_and_cannot_be_sat_on_while_held():
    from models.space_time import Position

    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    stools = [cfg.items[iid] for iid in ("bar_stool_1", "bar_stool_2", "bar_stool_3")]
    assert all(stool.pickable and stool.weapon is not None for stool in stools)
    from engine.loadout import combat_armor_class

    cs = NS(character=NS(ac=12), weapons=[stools[0].weapon], wielded=[])
    assert combat_armor_class(cs) == 12
    cs.wielded.append(stools[0].id)
    assert combat_armor_class(cs) == 13

    stools[0].position = Position(8, 6)
    stools[1].holder = stools[2].holder = "someone"
    args = ("I sit on the bar stool", cfg.items, cfg.scene_geometry, (8, 6))
    assert resolve_seating_target(*args)[0][:2] == (8, 6)
    stools[0].holder = "someone"
    target, reason = resolve_seating_target(*args)
    assert target is None and "unavailable" in reason


def test_furniture_posture_waits_until_character_is_in_reach():
    cs = _cs()
    target = (30.0, 0.0, "SHOP")
    assert not settle_posture(cs, "seated", (0.0, 0.0, "SHOP"), target)
    assert cs.posture == "standing"
    assert settle_posture(cs, "seated", (27.0, 0.0, "SHOP"), target)
    assert cs.posture == "seated"


def test_only_prone_posture_sets_prone_condition():
    cs = _cs()
    apply_posture(cs, "prone")
    assert cs.posture == "prone" and cs.character.conditions == ["prone"]
    apply_posture(cs, "kneeling")
    assert cs.posture == "kneeling" and "prone" not in cs.character.conditions
