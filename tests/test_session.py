"""Tests for the session runner — direct Python game loop."""

import asyncio
import json
import random
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine.session import (
    CharacterSession,
    SessionResult,
    run_session,
    iter_session,
    _split_transport_utterance,
    _clean_spoken_output,
    _build_context,
    _save_turn,
    _checkpoint_filename,
    _resolve_attacks,
    _render_turn_result_packet,
    _render_transport_prompt,
    _render_puzzle_press_packet,
    _describe_press_sequence,
    load_resume_state,
    _has_vicious_mockery_disadvantage,
    _consume_vicious_mockery_disadvantage,
    _resolve_teleport_destination,
    _teleport_venue_arrival_fact,
    _resolve_debug_travel_place,
    _clamp_to_authored_home,
    COMBAT_EVENT,
    EXIT_EVENT,
    MELEE_DURATION,
)
from engine.scene_manager import TurnCycle, RoleSet, TurnResult, CharacterTurnResult
from engine.player_router import PlayerLeft, PlayerRight, RoleContext
from engine.dm_agent import DMLeft, DMRight, Adjudication, Narration
from engine.player_router import ActionIntent, CharacterOutput
from engine.initiative import roll_initiative
from engine.spell_resolver import ActiveSpellEffect, SpellResolver, SpellRuntimeState
from models.character import PlayerCharacter, Creature
from models.condition import (
    CharacterCondition,
    NeurochemicalState,
    DimensionProfile,
    render_condition,
)
from models.space_time import GameTime, Position
from models.spellcasting import Spell, SpellcastingProfile


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def test_authored_movement_radius_keeps_resident_near_start():
    character = SimpleNamespace(movement_radius=3.0)
    geometry = SimpleNamespace(
        starting_positions={"bramble": Position(10.0, 20.0)}
    )

    assert _clamp_to_authored_home(
        "bramble", (20.0, 20.0, "STABLES"), character, geometry
    ) == (13.0, 20.0, "STABLES")
    assert _clamp_to_authored_home(
        "bramble", (11.0, 21.0, "STABLES"), character, geometry
    ) == (11.0, 21.0, "STABLES")

@pytest.fixture
def aeliana_char():
    return PlayerCharacter(
        id="aeliana", name="Aeliana", race="Wood Elf",
        character_type="player", character_class="Ranger",
        dexterity=16, location="fey_glade",
        hp=12, current_hp=12,
    )


@pytest.fixture
def fennel_char():
    return PlayerCharacter(
        id="fennel", name="Fennel", race="Human",
        character_type="player", character_class="Gatherer",
        dexterity=12, location="fey_glade",
        hp=8, current_hp=8,
    )


@pytest.fixture
def aeliana_condition():
    return CharacterCondition(
        character_id="aeliana",
        character_name="Aeliana",
        state=NeurochemicalState(dopamine=0.85, cortisol=0.25),
    )


@pytest.fixture
def fennel_condition():
    return CharacterCondition(
        character_id="fennel",
        character_name="Fennel",
        state=NeurochemicalState(dopamine=0.50, cortisol=0.60),
    )


@pytest.fixture
def aeliana_session(aeliana_char, aeliana_condition):
    return CharacterSession(
        character=aeliana_char,
        condition=aeliana_condition,
        soul="Aeliana is a solitary wood elf ranger.",
        identity="Level 1 Ranger, HP 12, AC 14.",
        initial_scene="You are on the trail approaching the Fey Glade.",
    )


@pytest.fixture
def fennel_session(fennel_char, fennel_condition):
    return CharacterSession(
        character=fennel_char,
        condition=fennel_condition,
        soul="Fennel is a curious gatherer.",
        identity="Level 1 Gatherer, HP 8, AC 11.",
        initial_scene="You are in the glade near the pool.",
    )


# ---------------------------------------------------------------------------
# CharacterSession
# ---------------------------------------------------------------------------

class TestCharacterSession:
    def test_construction(self, aeliana_session):
        cs = aeliana_session
        assert cs.character.id == "aeliana"
        assert cs.condition.character_id == "aeliana"
        assert "solitary" in cs.soul
        assert "Ranger" in cs.identity
        assert "Fey Glade" in cs.initial_scene

    def test_condition_renders(self, aeliana_session):
        text = render_condition(aeliana_session.condition)
        assert "dopamine" in text
        assert "cortisol" in text


# ---------------------------------------------------------------------------
# _build_context helper
# ---------------------------------------------------------------------------

class TestBuildContext:
    def test_builds_role_context(self, aeliana_session):
        ctx = _build_context(aeliana_session, turn=1, scene_history="")
        assert isinstance(ctx, RoleContext)
        assert ctx.character_id == "aeliana"
        assert ctx.turn == 1
        assert "dopamine" in ctx.condition_text
        assert "Fey Glade" in ctx.scene_context
        assert ctx.soul == aeliana_session.soul
        assert ctx.identity == aeliana_session.identity

    def test_includes_scene_history(self, aeliana_session):
        ctx = _build_context(
            aeliana_session, turn=2,
            scene_history="Aeliana crept toward the treeline.",
        )
        assert "crept toward the treeline" in ctx.scene_context
        assert "Fey Glade" in ctx.scene_context  # initial scene still present

    def test_includes_python_owned_posture(self, aeliana_session):
        aeliana_session.posture = "kneeling"
        ctx = _build_context(aeliana_session, turn=2, scene_history="")
        assert "You are kneeling" in ctx.scene_context

    def test_overlapping_exterior_background_does_not_mark_shop_landmarks_as_exits(self):
        from engine.md_loader import configure_from_place_path

        cfg = configure_from_place_path("places/driftmoor/rusty_razor")
        ctx = _build_context(
            next(iter(cfg.characters.values()), aeliana_session),
            turn=1,
            scene_history="",
            scene_geometry=cfg.scene_geometry,
            current_positions={
                next(iter(cfg.characters), "aeliana"): (6.5, 6.5, "SHOP")
            },
            visited_zones={next(iter(cfg.characters), "aeliana"): {"SHOP"}},
        )
        poi = ctx.scene_context
        assert "barber_chair_1" in cfg.items
        for landmark in (
            "mirror",
            "tonic_shelf", "striped_pole",
        ):
            line = next(line for line in poi.splitlines() if landmark in line)
            assert "leads onward" not in line

    def test_town_building_doorways_remain_visible_from_town_common(self):
        from engine.md_loader import configure_from_place_path
        from engine.session import _build_points_of_interest

        geometry = configure_from_place_path("places/driftmoor").scene_geometry
        poi = _build_points_of_interest(
            geometry,
            my_pos=(406.0, 341.0, "TOWN_COMMON"),
            visited_zones={"TOWN_COMMON"},
        )
        assert "barber" in poi
        assert "rooming house" in poi
        assert "enter to go inside" in poi
        # The barber shop blocks the straight view north to the tailor from
        # this position; unseen buildings are not leaked into the POI list.
        blocked = _build_points_of_interest(
            geometry,
            my_pos=(414.0, 340.0, "TOWN_COMMON"),
            visited_zones={"TOWN_COMMON"},
        )
        assert "barber" in blocked
        assert "tailor" not in blocked

    def test_empty_history_no_extra_whitespace(self, aeliana_session):
        ctx = _build_context(aeliana_session, turn=1, scene_history="")
        # Should not have trailing newlines from empty history
        assert ctx.scene_context.strip() == ctx.scene_context or \
            not ctx.scene_context.endswith("\n\n")


# ---------------------------------------------------------------------------
# Transport utterance parsing
# ---------------------------------------------------------------------------

class TestTransportUtteranceSplit:
    def test_quoted_text_is_spoken_unquoted_is_action(self):
        text = (
            'I move to the table and look at the charts '
            '"Are these recent charts? When was this information recorded"'
        )
        spoken, action = _split_transport_utterance(text)

        assert spoken == "Are these recent charts? When was this information recorded"
        assert action == "I move to the table and look at the charts"

    def test_asterisk_action_is_optional(self):
        text = "*move to the table, scan the chart dates* Are these recent charts?"
        spoken, action = _split_transport_utterance(text)

        # Unquoted tail remains action by default.
        assert spoken == ""
        assert action == "move to the table, scan the chart dates Are these recent charts?"

    def test_quotes_and_asterisk_together(self):
        text = '"Are these recent charts?" *move to the table and look at the charts*'
        spoken, action = _split_transport_utterance(text)

        assert spoken == "Are these recent charts?"
        assert action == "move to the table and look at the charts"

    def test_unterminated_straight_quote_treats_remainder_as_speech(self):
        spoken, action = _split_transport_utterance(
            '"You are most insightful. I seek your knowledge'
        )

        assert spoken == "You are most insightful. I seek your knowledge"
        assert action == ""

    def test_unterminated_curly_quote_preserves_preceding_action(self):
        spoken, action = _split_transport_utterance(
            'I approach Elyssa. “My name is Gilthaness'
        )

        assert spoken == "My name is Gilthaness"
        assert action == "I approach Elyssa."

    def test_mixed_straight_and_curly_quote_pair_is_spoken(self):
        spoken, action = _split_transport_utterance(
            '"Can you help me?”'
        )

        assert spoken == "Can you help me?"
        assert action == ""

    def test_unquoted_text_defaults_to_action(self):
        text = "Are these recent charts? When was this information recorded?"
        spoken, action = _split_transport_utterance(text)

        assert spoken == ""
        assert action == "Are these recent charts? When was this information recorded?"

    def test_multiple_action_spoken_pairs_preserve_all_content(self):
        text = (
            'I look at her data. "I see the energy surges you describe." '
            'I point to the shard glowing slowly. "Are the fragments the ones here in your study?"'
        )
        spoken, action = _split_transport_utterance(text)

        assert spoken == (
            "I see the energy surges you describe. "
            "Are the fragments the ones here in your study?"
        )
        assert action == "I look at her data. I point to the shard glowing slowly."

    def test_no_dialogue_sentinel_is_suppressed(self):
        assert _clean_spoken_output(
            "(No spoken dialogue directed at anyone perceivable in this turn)"
        ) == ""


class TestTransportPromptAndPacketFormatting:
    def _make_transport_session(
        self, cid: str = "gilthaness", transport: str = "telegram",
    ) -> CharacterSession:
        pc = PlayerCharacter(
            id=cid,
            name="Gilthaness",
            race="Elf",
            character_type="player",
            character_class="Rogue",
            hp=12,
            current_hp=12,
            dexterity=16,
        )
        return CharacterSession(
            character=pc,
            condition=CharacterCondition(
                character_id=cid,
                character_name="Gilthaness",
                state=NeurochemicalState(),
            ),
            soul="",
            identity="",
            initial_scene="You stand in Elyssa's cottage.",
            scene_handle="Gil",
            player_transport=transport,
        )

    def test_turn_result_packet_omits_self_intent(self):
        cs = self._make_transport_session("gilthaness")
        cr = CharacterTurnResult(
            character_id="gilthaness",
            turn=1,
            intent=ActionIntent(character_id="gilthaness", turn=1, intent="Inspect the map table."),
            output=CharacterOutput(
                character_id="gilthaness",
                turn=1,
                spoken="Can you explain this marker?",
                action="Leans over the table and points to the shard.",
            ),
            adjudication=Adjudication(character_id="gilthaness", turn=1, approved=True),
            narration=Narration(character_id="gilthaness", turn=1, prose="Gilthaness studies the old charts."),
        )
        tr = TurnResult(turn=1, initiative_order=["gilthaness"], character_results=[cr])

        packet = _render_turn_result_packet(
            player_id="gilthaness",
            turn_result=tr,
            characters={"gilthaness": cs},
        )

        assert "[you]" in packet
        assert "Intent:" not in packet
        assert "Spoken: Can you explain this marker?" in packet
        assert "Action: Leans over the table and points to the shard." in packet
        assert "Outcome:" in packet

    def test_transport_prompt_uses_delta_since_last_turn_without_truncation(self):
        cs = self._make_transport_session("gilthaness")
        ctx = RoleContext(
            character_id="gilthaness",
            turn=2,
            condition_text="steady",
            scene_context="You stand in Elyssa's cottage.",
            soul="",
            identity="",
            perception="No other creatures are visible.",
        )

        lines = [f"line {i}" for i in range(1, 31)]
        raw_history = "\n".join(lines)
        cs.transport_history_cursor = 0

        packet = _render_transport_prompt(context=ctx, cs=cs, raw_history=raw_history)
        # No truncation: all 30 lines should be present in delta context.
        assert "line 1" in packet
        assert "line 30" in packet

        # Next turn with same history should have no redundant replay. With
        # nothing new, the RECENT CONTEXT section is omitted entirely.
        ctx.turn = 3
        packet2 = _render_transport_prompt(context=ctx, cs=cs, raw_history=raw_history)
        assert "RECENT CONTEXT" not in packet2

        # Add new activity and ensure only new lines appear.
        raw_history2 = raw_history + "\nline 31\nline 32"
        packet3 = _render_transport_prompt(context=ctx, cs=cs, raw_history=raw_history2)
        assert "line 31" in packet3 and "line 32" in packet3
        assert "line 1" not in packet3

    def test_transport_prompt_surfaces_mid_sequence_mechanism_feedback(self):
        cs = self._make_transport_session("gilthaness")
        scene_context = (
            "You stand in the Echo Chamber.\n\n"
            "## You are mid-sequence at a mechanism (act now)\n"
            "You just pressed Trigger glyph (top). A faint dry click sounds in the "
            "stone beneath your fingertip.\n\n"
            "A mechanism is clearly responding to your touch. What do you do next?"
        )
        ctx = RoleContext(
            character_id="gilthaness",
            turn=6,
            condition_text="steady",
            scene_context=scene_context,
            soul="",
            identity="",
            perception="No other creatures are visible.",
        )

        packet = _render_transport_prompt(context=ctx, cs=cs, raw_history="")
        assert "You just pressed Trigger glyph (top)" in packet
        assert "A faint dry click sounds" in packet
        assert "What do you do next?" in packet
        # Minimal/conversational mid-sequence: no packet header, no section
        # labels — just the DM's prompt.
        assert "MECHANISM (act now)" not in packet
        assert "PACKET: TURN PROMPT" not in packet
        assert "CHARACTER:" not in packet
        assert "SCENE" not in packet
        assert "CURRENT POSITION" not in packet
        assert "PERCEPTION" not in packet
        assert "RECENT CONTEXT" not in packet

    def test_transport_prompt_is_compact_during_one_to_one_dialogue(self):
        cs = self._make_transport_session("gilthaness")
        ctx = RoleContext(
            character_id="gilthaness",
            turn=9,
            condition_text="steady",
            scene_context="You stand in Elyssa's cottage.",
            soul="",
            identity="",
            perception="Elyssa is beside the map table.",
        )

        packet = _render_transport_prompt(
            context=ctx,
            cs=cs,
            raw_history='Elyssa: "The marks describe a conduit."',
            actor_pos=(12.0, 10.0, "STUDY"),
            dialogue_partner="Elyssa",
        )

        assert packet == (
            "Reply to Elyssa in quotes, or enter an unquoted action to leave "
            "the conversation.\n"
        )
        assert "PACKET: TURN PROMPT" not in packet
        assert "SCENE" not in packet
        assert "CURRENT POSITION" not in packet
        assert "CARRYING" not in packet
        assert "PERCEPTION" not in packet

    def test_web_transport_prompt_is_empty_past_turn_one(self):
        """The web client already shows position/perception/carrying live
        (map + sidebar) and every character's narration streams into the
        visible log as it happens, so the packet would be pure noise past
        the opening turn."""
        cs = self._make_transport_session("gilthaness", transport="web")
        ctx = RoleContext(
            character_id="gilthaness", turn=2, condition_text="steady",
            scene_context="You stand in the Study.", soul="",
            identity="", perception="Elyssa is beside the map table.",
        )
        packet = _render_transport_prompt(
            context=ctx, cs=cs, raw_history='Gilthaness: "Hello."',
            actor_pos=(8.0, 6.0, "STUDY"),
        )
        assert packet == ""

    def test_web_transport_prompt_keeps_scene_intro_on_turn_one(self):
        """Turn 1 is the one case nothing else has shown the scene's opening
        narration yet, so it still needs to appear somewhere."""
        cs = self._make_transport_session("gilthaness", transport="web")
        ctx = RoleContext(
            character_id="gilthaness", turn=1, condition_text="steady",
            scene_context="You arrive at the cottage, coat damp with mist.",
            soul="", identity="", perception="",
        )
        packet = _render_transport_prompt(
            context=ctx, cs=cs, raw_history="", actor_pos=(9.5, 0.0, "STUDY"),
        )
        assert "You arrive at the cottage, coat damp with mist." in packet
        assert "PACKET: TURN PROMPT" not in packet
        assert "CURRENT POSITION" not in packet
        assert "PERCEPTION" not in packet

    def test_transport_prompt_shows_current_hp_on_position_line(self):
        cs = self._make_transport_session("gilthaness")
        cs.character.current_hp = 7  # took 5 damage from 12 max
        ctx = RoleContext(
            character_id="gilthaness",
            turn=4,
            condition_text="steady",
            scene_context="You stand in the Secret Chamber.",
            soul="",
            identity="",
            perception="No other creatures are visible.",
        )
        packet = _render_transport_prompt(
            context=ctx, cs=cs, raw_history="",
            actor_pos=(64.0, 195.0, "SECRET CHAMBER"), actor_z=0.0,
        )
        assert (
            "You are at [64.0, 195.0, 0.0] in SECRET CHAMBER with 7/12 HP, AC 0"
            in packet
        ), packet

    def test_transport_prompt_lists_loadout(self):
        from types import SimpleNamespace as NS
        from models.weapon import Weapon
        cs = self._make_transport_session("gilthaness")
        cs.weapons = [
            Weapon(id="rapier", name="Rapier", damage_dice="1d8", damage_type="piercing"),
            Weapon(id="dagger", name="Dagger", damage_dice="1d4", damage_type="piercing"),
            Weapon(id="light_crossbow", name="Light Crossbow", damage_dice="1d8",
                   damage_type="piercing", range_normal=80),
        ]
        cs.armor = NS(name="Studded Leather")
        cs.wielded = ["rapier"]  # only the rapier is in hand
        ctx = RoleContext(
            character_id="gilthaness", turn=4, condition_text="steady",
            scene_context="You stand in the Secret Chamber.", soul="",
            identity="", perception="No other creatures are visible.",
        )
        packet = _render_transport_prompt(
            context=ctx, cs=cs, raw_history="",
            actor_pos=(64.0, 195.0, "SECRET CHAMBER"), actor_z=0.0,
        )
        # CARRYING = full kit; WIELDING = what's in hand now + free hands.
        assert "CARRYING" in packet
        assert "Rapier, Dagger, Light Crossbow (worn: Studded Leather)" in packet
        assert "WIELDING\nRapier (1 hand free)" in packet

    def test_transport_prompt_lists_picked_up_gear(self):
        """A picked-up non-weapon item (e.g. a torch) lands in the character's
        inventory; the prompt must surface it under CARRYING so the player can
        see they hold it. Regression: previously only weapons/armor showed."""
        from types import SimpleNamespace as NS
        cs = self._make_transport_session("gilthaness")
        cs.character.inventory = ["snapped_torch", "rapier_1"]
        items = {
            "snapped_torch": NS(label="Snapped torch", weapon=None),
            "rapier_1": NS(label="Rapier", weapon=object()),  # weapon: shown elsewhere
        }
        ctx = RoleContext(
            character_id="gilthaness", turn=4, condition_text="steady",
            scene_context="You stand in the Entry Chamber.", soul="",
            identity="", perception="No other creatures are visible.",
        )
        packet = _render_transport_prompt(
            context=ctx, cs=cs, raw_history="",
            actor_pos=(132.0, 268.0, "ENTRY CHAMBER"), actor_z=0.0,
            items=items,
        )
        assert "CARRYING" in packet
        assert "Snapped torch" in packet
        # The weapon item is not double-listed as gear (no separate label line).
        assert packet.count("Rapier") <= 1, packet

    def test_loadout_summary_empty_without_kit(self):
        from engine.session import _loadout_summary
        from types import SimpleNamespace as NS
        assert _loadout_summary(NS(weapons=[], armor=None)) == ""

    def test_carried_items_summary_excludes_weapons_and_prettifies(self):
        from engine.session import _carried_items_summary
        from types import SimpleNamespace as NS
        items = {
            "snapped_torch": NS(label="Snapped torch", weapon=None),
            "rapier_1": NS(label="Rapier", weapon=object()),
        }
        cs = NS(character=NS(inventory=["snapped_torch", "rapier_1"]))
        assert _carried_items_summary(cs, items) == "Snapped torch"
        # Unknown id (not in registry) falls back to a prettified id.
        cs2 = NS(character=NS(inventory=["mystery_relic"]))
        assert _carried_items_summary(cs2, items) == "mystery relic"
        # Empty inventory -> "".
        assert _carried_items_summary(NS(character=NS(inventory=[])), items) == ""

    def test_transport_prompt_shows_held_item_under_wielding(self):
        """A held non-weapon (torch) shares the WIELDING line and consumes a
        hand, so the player sees what's in their hands."""
        from types import SimpleNamespace as NS
        from models.weapon import Weapon
        cs = self._make_transport_session("gilthaness")
        cs.weapons = [Weapon(id="rapier", name="Rapier", damage_dice="1d8",
                             damage_type="piercing")]
        cs.wielded = ["rapier"]
        cs.held_items = ["snapped_torch"]
        items = {"snapped_torch": NS(label="Snapped torch", weapon=None)}
        ctx = RoleContext(
            character_id="gilthaness", turn=4, condition_text="steady",
            scene_context="Entry Chamber.", soul="", identity="",
            perception="No other creatures are visible.",
        )
        packet = _render_transport_prompt(
            context=ctx, cs=cs, raw_history="",
            actor_pos=(137.5, 292.5, "ENTRY CHAMBER"), actor_z=0.0, items=items,
        )
        # Rapier + torch both in hand; no hands free (2 used of 2).
        assert "WIELDING\nRapier, Snapped torch (0 hands free)" in packet

    def test_puzzle_press_packet_reports_each_press(self):
        packet = _render_puzzle_press_packet(
            character_id="gilthaness",
            turn_num=6,
            label="Trigger glyph (top)",
            response="A faint dry click sounds in the stone beneath your fingertip.",
            solved=False,
        )
        assert "You pressed Trigger glyph (top)." in packet
        assert "A faint dry click sounds" in packet
        assert "The sequence is complete." not in packet
        # Minimal/conversational: no packet header.
        assert "PACKET: MECHANISM RESULT" not in packet
        assert "TURN:" not in packet
        assert "FOR:" not in packet

    def test_puzzle_press_packet_marks_solve(self):
        packet = _render_puzzle_press_packet(
            character_id="gilthaness",
            turn_num=6,
            label="Trigger glyph (middle)",
            response="Stone grinds against stone as the hairline crack widens into a passable opening.",
            solved=True,
        )
        assert "You pressed Trigger glyph (middle)." in packet
        assert "the hairline crack widens" in packet
        assert "The sequence is complete." in packet

    def test_describe_press_sequence_single(self):
        action = _describe_press_sequence(["Trigger glyph (top)"], solved=False)
        assert action == "Presses Trigger glyph (top)."

    def test_describe_press_sequence_multi_solved(self):
        action = _describe_press_sequence(
            ["Trigger glyph (top)", "Trigger glyph (bottom)", "Trigger glyph (middle)"],
            solved=True,
        )
        assert action == (
            "Presses Trigger glyph (top), Trigger glyph (bottom), then "
            "Trigger glyph (middle), in sequence, completing the sequence."
        )

    def test_describe_press_sequence_multi_unsolved(self):
        action = _describe_press_sequence(
            ["Trigger glyph (top)", "Trigger glyph (bottom)"],
            solved=False,
        )
        assert action == (
            "Presses Trigger glyph (top), then Trigger glyph (bottom), in sequence."
        )

    def test_looks_like_question_detects_wh_and_qmark(self):
        from engine.session import _looks_like_question
        assert _looks_like_question("What is behind the door?")
        assert _looks_like_question("where do the passages lead")  # wh, no '?'
        assert _looks_like_question("Is it safe?")                  # '?', no wh
        assert _looks_like_question('"What are you selling?"')
        assert _looks_like_question('"Blorple snazzit?"')
        assert not _looks_like_question("attack the giant spider")
        assert not _looks_like_question("move to the rocky passage")
        assert not _looks_like_question("")

    def test_quoted_question_is_character_speech_not_dm_helper_input(self):
        from engine.session import _is_explicit_spoken_utterance
        assert _is_explicit_spoken_utterance(
            '"Hello, my name is Gilthaness. May I come in?"'
        )
        assert not _is_explicit_spoken_utterance("What does the map show?")

    def test_dm_answer_uses_character_llm_bounded_to_perception(self):
        import asyncio
        from types import SimpleNamespace as NS
        from engine.session import _dm_answer
        seen = {}

        async def fake_llm(system, user):
            seen["system"], seen["user"] = system, user
            return "  You see only shadows.  "

        tc = NS(_roles_for=lambda cid: NS(player_left=NS(_call_llm=fake_llm)))
        ctx = RoleContext(
            character_id="gilthaness", turn=1, condition_text="steady",
            scene_context="A dim cave.", soul="", identity="",
            perception="Nothing else is visible.")
        out = asyncio.run(_dm_answer(tc, ctx, "What do I see?"))
        assert out == "You see only shadows."           # trimmed
        assert "perceive" in seen["system"].lower()      # bounded prompt
        assert "What do I see?" in seen["user"]

    def test_dm_answer_falls_back_without_llm(self):
        import asyncio
        from types import SimpleNamespace as NS
        from engine.session import _dm_answer
        tc = NS(_roles_for=lambda cid: NS(player_left=NS(_call_llm=None)))
        ctx = RoleContext(
            character_id="gilthaness", turn=1, condition_text="",
            scene_context="", soul="", identity="", perception="")
        out = asyncio.run(_dm_answer(tc, ctx, "What now?"))
        assert out.startswith("(") and "DM" in out


class TestInferCharacterDestination:
    """'move toward <party member>' grounds to that character's position."""

    def _chars(self):
        from types import SimpleNamespace as NS
        return {
            "gilthaness": NS(character=NS(name="Gilthaness"), scene_handle=""),
            "amara": NS(character=NS(name="Sister Amara Solbright"),
                        scene_handle="the cleric"),
            "thorgrim": NS(character=NS(name="Thorgrim Stoneheart"),
                           scene_handle=""),
        }

    def _positions(self):
        return {
            "gilthaness": (64.0, 195.0, "SECRET CHAMBER"),
            "amara": (137.0, 227.0, "FIRST PASSAGE"),
            "thorgrim": (137.0, 215.0, "ECHO CHAMBER"),
        }

    def test_move_toward_named_character(self):
        from engine.session import _infer_character_destination
        dest = _infer_character_destination(
            "Move towards Amara", "gilthaness",
            self._chars(), self._positions(),
            {"gilthaness", "amara", "thorgrim"},
        )
        assert dest == (137.0, 227.0, "FIRST PASSAGE")

    def test_matches_on_id_first_name(self):
        from engine.session import _infer_character_destination
        # "Gilthaness" by id, even though it's the proper name.
        dest = _infer_character_destination(
            "move to Gilthaness", "amara",
            self._chars(), self._positions(),
            {"gilthaness", "amara", "thorgrim"},
        )
        assert dest == (64.0, 195.0, "SECRET CHAMBER")

    def test_self_excluded(self):
        from engine.session import _infer_character_destination
        dest = _infer_character_destination(
            "move to Gilthaness", "gilthaness",
            self._chars(), self._positions(),
            {"gilthaness", "amara"},
        )
        assert dest is None

    def test_requires_movement_cue(self):
        from engine.session import _infer_character_destination
        # No cue word -> not a movement intent.
        dest = _infer_character_destination(
            "talk to Amara", "gilthaness",
            self._chars(), self._positions(),
            {"gilthaness", "amara"},
        )
        assert dest is None

    def test_inactive_character_not_a_target(self):
        from engine.session import _infer_character_destination
        # Amara named but not in the active set -> no destination.
        dest = _infer_character_destination(
            "move toward Amara", "gilthaness",
            self._chars(), self._positions(),
            {"gilthaness"},
        )
        assert dest is None

    def test_move_closer_uses_sole_other_character(self):
        from engine.session import _infer_character_destination
        dest = _infer_character_destination(
            'I move closer "I understand your research"', "gilthaness",
            self._chars(), self._positions(),
            {"gilthaness", "amara"},
        )
        assert dest == (137.0, 227.0, "FIRST PASSAGE")

    def test_move_closer_stays_ambiguous_with_multiple_others(self):
        from engine.session import _infer_character_destination
        assert _infer_character_destination(
            "I move closer", "gilthaness",
            self._chars(), self._positions(),
            {"gilthaness", "amara", "thorgrim"},
        ) is None


class TestInferCardinalDestination:
    """'move south/north/east/west' projects a pure directional heading.
    Map orientation: +y is north, +x is east (map_renderer flips screen y)."""

    def _geom(self):
        from types import SimpleNamespace as NS
        # Zones around an actor at (0, 50): one to each compass point.
        return NS(zones={
            "North Room": NS(vertices=[(-10, 90), (10, 90), (10, 110), (-10, 110)]),
            "South Room": NS(vertices=[(-10, -10), (10, -10), (10, 10), (-10, 10)]),
            "East Room": NS(vertices=[(90, 40), (110, 40), (110, 60), (90, 60)]),
        })

    def test_projects_axis_true_steps(self):
        from engine.session import _infer_cardinal_destination
        pos = (0.0, 50.0, "")
        sg = self._geom()
        north = _infer_cardinal_destination("move north", pos, sg)
        south = _infer_cardinal_destination("I move south", pos, sg)
        east = _infer_cardinal_destination("go east", pos, sg)
        west = _infer_cardinal_destination("head west", pos, sg)
        assert north[0] == 0.0 and north[1] > 50.0 and north[2] == ""
        assert south[0] == 0.0 and south[1] < 50.0 and south[2] == ""
        assert east[1] == 50.0 and east[0] > 0.0 and east[2] == ""
        assert west[1] == 50.0 and west[0] < 0.0 and west[2] == ""

    def test_heading_always_projects_a_step(self):
        # A compass heading always projects a destination in that direction
        # (clamped + wall-checked downstream), independent of nearby centroids.
        from engine.session import _infer_cardinal_destination
        dest = _infer_cardinal_destination("head west", (0.0, 50.0, ""), self._geom())
        assert dest is not None
        assert dest[1] == 50.0 and dest[0] < 0.0 and dest[2] == ""

    def test_all_eight_headings_travel(self):
        # Every compass point (incl. diagonals) yields a destination — a zone in
        # that direction if one exists, else a projected step.
        from engine.session import _infer_cardinal_destination
        for d in ("north", "northeast", "east", "southeast",
                  "south", "southwest", "west", "northwest"):
            assert _infer_cardinal_destination(
                f"move {d}", (0.0, 50.0, ""), self._geom()) is not None, d

    def test_requires_movement_cue(self):
        from engine.session import _infer_cardinal_destination
        assert _infer_cardinal_destination(
            "south", (0.0, 50.0, ""), self._geom()) is None

    def test_named_place_without_compass_is_none(self):
        # "move to the first passage" names a place but no compass word -> None,
        # so resolving cardinal FIRST never hijacks a normal place/item move.
        from engine.session import _infer_cardinal_destination
        for txt in ("move to the first passage", "move to the torch",
                    "go to the well"):
            assert _infer_cardinal_destination(
                txt, (0.0, 50.0, ""), self._geom()) is None, txt

    def test_conflicting_headings_returns_none(self):
        from engine.session import _infer_cardinal_destination
        assert _infer_cardinal_destination(
            "move north and south", (0.0, 50.0, ""), self._geom()) is None

    def test_current_zone_does_not_bias_heading(self):
        from engine.session import _infer_cardinal_destination
        dest = _infer_cardinal_destination("move north", (0.0, 50.0, "HERE"), self._geom())
        assert dest[0] == 0.0 and dest[1] > 50.0 and dest[2] == ""


class TestInferCoordinateDestination:
    """Explicit [x,y] / (x,y) movement destinations should resolve directly."""

    def _geom(self):
        from types import SimpleNamespace as NS
        from models.space_time import Polygon
        return NS(
            zones={
                "FORGE": Polygon(vertices=[(1205, 244), (1329, 244), (1329, 340), (1205, 340)]),
            },
            zone_at=lambda p: "FORGE" if (1205 <= p.x <= 1329 and 244 <= p.y <= 340) else "",
        )

    def test_move_to_bracket_coords(self):
        from engine.session import _infer_coordinate_destination
        dest = _infer_coordinate_destination("I move to [1267, 292]", self._geom())
        assert dest == (1267.0, 292.0, "FORGE")

    def test_human_transport_coordinate_is_authoritative_over_model_target(self):
        from engine.session import _intent_from_transport_text
        intent = _intent_from_transport_text(
            character_id="gilthaness", turn=1, text="I move to [555,340]",
        )
        assert intent.movement_target == (555.0, 340.0, 0.0)

    def test_coordinate_in_nonmovement_transport_text_is_not_a_move(self):
        from engine.session import _intent_from_transport_text
        intent = _intent_from_transport_text(
            character_id="gilthaness", turn=1, text="I inspect the map at [555,340]",
        )
        assert intent.movement_target is None

    def test_requires_movement_cue(self):
        from engine.session import _infer_coordinate_destination
        assert _infer_coordinate_destination("[1267,292]", self._geom()) is None

    def test_none_when_no_coord_literal(self):
        from engine.session import _infer_coordinate_destination
        assert _infer_coordinate_destination("move to the forge", self._geom()) is None

    def test_explicit_decimal_coordinate_overrides_wrong_structured_target(self):
        from engine.session import _coordinate_authoritative_target

        target = _coordinate_authoritative_target(
            "I move to [1272.7,1008.1]",
            (900.0, 1008.1, 0.0),
            self._geom(),
        )
        assert target is not None
        assert target[:2] == (1272.7, 1008.1)

    def test_explicit_coordinate_disables_semantic_waypoint_routing(self):
        from engine.session import _should_apply_cross_zone_routing
        assert not _should_apply_cross_zone_routing(
            (635.0, 614.0, "NORTH_BANK")
        )
        assert _should_apply_cross_zone_routing(None)

    def test_infer_coordinate_waypoints_single_point(self):
        from engine.session import _infer_coordinate_waypoints
        assert _infer_coordinate_waypoints(
            "I move to [1267, 292]", self._geom()
        ) == [(1267.0, 292.0, "FORGE")]

    def test_infer_coordinate_waypoints_multi_point_route(self):
        """The map's shift-double-click macro writes a comma-joined run of
        bracket literals ("I move to [x1,y1], [x2,y2], [x3,y3]") — a route,
        not a single destination."""
        from engine.session import _infer_coordinate_waypoints
        waypoints = _infer_coordinate_waypoints(
            "I move to [1210,250], [1267, 292], [1300,300]", self._geom()
        )
        assert waypoints == [
            (1210.0, 250.0, "FORGE"),
            (1267.0, 292.0, "FORGE"),
            (1300.0, 300.0, "FORGE"),
        ]

    def test_infer_coordinate_waypoints_none_without_movement_verb(self):
        from engine.session import _infer_coordinate_waypoints
        assert _infer_coordinate_waypoints(
            "[1267,292], [1300,300]", self._geom()
        ) is None


class TestMovementBudgetPerTurn:
    """Speed is per melee round; exploration turns span multiple rounds."""

    def test_exploration_turn_uses_ten_round_budget(self):
        from engine.session import _movement_budget_feet
        assert _movement_budget_feet("30 ft", in_combat=False) == 300.0

    def test_combat_turn_uses_single_round_budget(self):
        from engine.session import _movement_budget_feet
        assert _movement_budget_feet("30 ft", in_combat=True) == 30.0

    def test_requested_distance_word_number_is_honored(self):
        from engine.session import _movement_cap_for_intent
        cap = _movement_cap_for_intent(
            "30 ft", "I move north ten feet", in_combat=False
        )
        assert cap == 10.0

    def test_requested_distance_numeric_is_honored(self):
        from engine.session import _movement_cap_for_intent
        cap = _movement_cap_for_intent(
            "30 ft", "I move east 15 ft", in_combat=False
        )
        assert cap == 15.0

    def test_requested_distance_cannot_exceed_turn_budget(self):
        from engine.session import _movement_cap_for_intent
        cap = _movement_cap_for_intent(
            "30 ft", "I move east 500 feet", in_combat=False
        )
        assert cap == 300.0


class TestMultiWaypointRouteExecution:
    """End-to-end: a shift-double-click route ("[x1,y1], [x2,y2], [x3,y3]")
    walks every leg in one turn, spends the turn's speed budget across all
    of them combined, and stops at the first leg that's blocked rather than
    skipping ahead to a later waypoint."""

    @pytest.fixture
    def _route_char(self):
        return PlayerCharacter(
            id="scout", name="Scout", race="Human",
            character_type="player", character_class="Fighter",
            hp=10, current_hp=10, speed="30 ft",
        )

    @pytest.fixture
    def _route_session(self, _route_char):
        return CharacterSession(
            character=_route_char,
            condition=CharacterCondition(
                character_id="scout", character_name="Scout",
                state=NeurochemicalState(),
            ),
            soul="", identity="",
            initial_scene="You stand in an open field.",
        )

    @staticmethod
    def _field_geometry(impassable=None):
        from models.space_time import Polygon, SceneGeometry
        return SceneGeometry(
            name="Field Test", place_path="places/test/field",
            z_level=0.0, width=100.0, height=100.0, origin=Position(0, 0),
            zones={"FIELD": Polygon([(0, 0), (100, 0), (100, 100), (0, 100)])},
            impassable=impassable or [],
        )

    @staticmethod
    def _route_llm(route_text: str):
        async def _llm(_sys: str, _usr: str) -> str:
            return (
                f"**INTENT** — I move to {route_text}.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — none"
            )
        return _llm

    def test_full_route_completes_every_leg_within_speed_budget(
        self, _route_session,
    ):
        # Three legs, 10 ft each (30 ft total) — well inside the ~300 ft
        # exploration-turn budget a 30 ft speed grants outside combat.
        roles = {"scout": RoleSet(player_left=PlayerLeft(
            call_llm=self._route_llm("[10,0], [10,10], [20,10]")
        ))}
        result = asyncio.run(run_session(
            {"scout": _route_session}, roles, num_turns=1,
            scene_geometry=self._field_geometry(),
            initial_positions={"scout": (0.0, 0.0, "FIELD")},
        ))
        final_pos = result.turns[0].character_results[0].adjudication.new_position
        assert final_pos is not None
        assert final_pos[:2] == (20.0, 10.0)

    def test_literal_coordinate_overrides_wrong_model_movement_target(
        self, _route_session,
    ):
        async def _llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — I move to [25,18].\n"
                "**MOVEMENT** — [90,90]\n"
                "**TARGET** — none"
            )

        roles = {"scout": RoleSet(player_left=PlayerLeft(call_llm=_llm))}
        result = asyncio.run(run_session(
            {"scout": _route_session}, roles, num_turns=1,
            scene_geometry=self._field_geometry(),
            initial_positions={"scout": (0.0, 0.0, "FIELD")},
        ))
        cr = result.turns[0].character_results[0]

        assert cr.intent.movement_target == (25.0, 18.0, "FIELD")
        assert cr.adjudication.new_position == (25.0, 18.0, "FIELD")

    def test_route_stops_at_first_blocked_leg_not_a_later_waypoint(
        self, _route_session,
    ):
        from models.space_time import Polygon
        # A wall sitting squarely on the straight line from (10,0) to
        # (10,10) — the second leg. The first leg (to (10,0)) must still
        # fully complete; the third leg's waypoint ((50,50)) must never be
        # reached, proving the route stops rather than skipping ahead.
        wall = Polygon([(9, 4), (11, 4), (11, 6), (9, 6)])
        roles = {"scout": RoleSet(player_left=PlayerLeft(
            call_llm=self._route_llm("[10,0], [10,10], [50,50]")
        ))}
        result = asyncio.run(run_session(
            {"scout": _route_session}, roles, num_turns=1,
            scene_geometry=self._field_geometry(impassable=[wall]),
            initial_positions={"scout": (0.0, 0.0, "FIELD")},
        ))
        final_pos = result.turns[0].character_results[0].adjudication.new_position
        assert final_pos is not None
        fx, fy = final_pos[0], final_pos[1]
        # Made progress toward the second waypoint but didn't reach it, and
        # never got anywhere near the third.
        assert 0.0 < fy < 10.0
        assert (fx, fy) != (50.0, 50.0)
        assert fx < 40.0


class TestInferDriftmoorVenueTransition:
    """Driftmoor town <-> venue transition trigger detection."""

    def test_enter_broken_lantern_from_driftmoor(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "I enter the Broken Lantern",
            "places/driftmoor",
            "TOWN_COMMON",
        )
        assert out == "broken_lantern"

    def test_enter_weary_traveler_by_name(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "go inside the Weary Traveler",
            "places/driftmoor",
            "TOWN_COMMON",
        )
        assert out == "weary_traveler"

    def test_enter_weary_traveler_by_rooming_house_alias(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "I enter the rooming house",
            "places/driftmoor",
            "ROOMING_HOUSE",
        )
        assert out == "weary_traveler"

    def test_enter_phrase_handles_missing_space_typo(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "I enterthe bitter remedy",
            "places/driftmoor",
            "TOWN_COMMON",
        )
        assert out == "bitter_remedy"

    def test_enter_church_by_general_name(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "I enter the church",
            "places/driftmoor",
            "TOWN_COMMON",
        )
        assert out == "beacon_church"

    def test_bare_cottage_uses_the_doorway_zone_to_break_the_tie(self):
        from engine.session import _infer_driftmoor_venue_transition
        assert _infer_driftmoor_venue_transition(
            "I enter the cottage", "places/driftmoor", "ELYSSA_COTTAGE"
        ) == "elyssa_cottage"

    def test_bare_cottage_uses_clear_distance_advantage(self):
        from engine.session import _infer_driftmoor_venue_transition
        assert _infer_driftmoor_venue_transition(
            "I enter the cottage", "places/driftmoor", "TOWN_COMMON",
            (680.0, 268.0, "TOWN_COMMON"),
        ) == "elyssa_cottage"
        assert _infer_driftmoor_venue_transition(
            "I enter the cottage", "places/driftmoor", "TOWN_COMMON",
            (480.0, 430.0, "TOWN_COMMON"),
        ) == "weavers_cottage"

    def test_bare_cottage_away_from_a_door_remains_ambiguous(self):
        from engine.session import _infer_driftmoor_venue_transition
        assert _infer_driftmoor_venue_transition(
            "I enter the cottage", "places/driftmoor", "TOWN_COMMON"
        ) is None

    def test_named_venue_approach_uses_authored_door(self):
        from engine.session import _driftmoor_approach_doorway
        assert _driftmoor_approach_doorway(
            "I move towards Elyssa's cottage", "places/driftmoor"
        ) == ("elyssa_cottage", (723.0, 268.0, ""))

    def test_go_to_venue_enters_on_doorway_arrival(self):
        # Natural destination travel has the same eventual threshold semantics
        # as "enter": movement is still speed-clamped to the authored door, and
        # the scene transition fires only once that door is reached.
        from engine.session import _infer_driftmoor_venue_transition
        expected = {
            "I go to the apothecary": "bitter_remedy",
            "head to the church": "beacon_church",
            "walk to the bakery": "bakery",
            "I go to the stable": "stables",
        }
        for phrase, scene in expected.items():
            assert _infer_driftmoor_venue_transition(
                phrase, "places/driftmoor", "TOWN_COMMON") == scene

    def test_go_to_nonvenue_remains_ordinary_movement(self):
        from engine.session import _infer_driftmoor_venue_transition
        assert _infer_driftmoor_venue_transition(
            "I go to the well", "places/driftmoor", "TOWN_COMMON") is None

    def test_multiword_enter_verb_crosses_in(self):
        # "go inside" is a compound threshold-crossing verb, distinct from "go".
        from engine.session import _infer_driftmoor_venue_transition
        assert _infer_driftmoor_venue_transition(
            "I go inside the rooming house", "places/driftmoor",
            "TOWN_COMMON") == "weary_traveler"

    def test_enter_pawn_shop_never_grounds_to_cobbler(self):
        # LATN grounds the whole "pawn shop" NP as a unit and takes the unique
        # winner, so a generic sub-token ("shop", shared by the cobbler) can no
        # longer hijack the match — the classic regex-alias failure.
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "I enter the pawn shop", "places/driftmoor", "TOWN_COMMON")
        assert out != "cobblers_shop"

    def test_leave_interior_returns_to_driftmoor(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "I leave the rooming house",
            "places/driftmoor/weary_traveler",
            "COMMON_ROOM",
        )
        assert out == "driftmoor"

    def test_leave_other_venue_returns_to_driftmoor(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "go outside",
            "places/driftmoor/broken_lantern",
            "COMMON_ROOM",
        )
        assert out == "driftmoor"

    def test_leave_driftmoor_returns_to_regional_scene(self):
        from engine.session import (
            _driftmoor_place_registry,
            _infer_driftmoor_venue_transition,
            _transition_target_place_path,
        )

        region = next(
            node for node in _driftmoor_place_registry()
            if node.place_path == "places"
        )
        assert region.parent_place_path == ""
        assert _infer_driftmoor_venue_transition(
            "I leave Driftmoor", "places/driftmoor", "TOWN_COMMON"
        ) == "places"
        assert _transition_target_place_path(
            "places", "places/driftmoor"
        ) == "places"

    def test_regional_scene_reenters_driftmoor_with_reciprocal_arrivals(self):
        from engine.md_loader import configure_from_place_path
        from engine.session import (
            _driftmoor_enter_doorway,
            _entry_point_from_target_geometry,
            _infer_driftmoor_venue_transition,
        )

        region = configure_from_place_path("places")
        assert _infer_driftmoor_venue_transition(
            "I enter the town", "places", "DRIFTMOOR_TOWN"
        ) == "driftmoor"
        # A regional destination is not treated as a town-scale doorway.
        assert _driftmoor_enter_doorway(
            "I enter the town", "places", "DRIFTMOOR_TOWN",
            region.scene_geometry,
        ) is None
        assert _entry_point_from_target_geometry(
            "places", "places/driftmoor", region.scene_geometry
        ) == (30631.0, 28518.0, "DRIFTMOOR_TOWN")

        town = configure_from_place_path("places/driftmoor")
        arrival = _entry_point_from_target_geometry(
            "places/driftmoor", "places", town.scene_geometry
        )
        assert arrival is not None
        assert town.scene_geometry.zone_at(
            Position(arrival[0], arrival[1])
        ) is not None

    @pytest.mark.parametrize(
        "child,stuck_position",
        [
            ("bitter_remedy", (520.0, 390.0, "APOTHECARY")),
            ("salt_and_iron", (520.0, 284.0, "MERCANTILE")),
            ("elyssa_cottage", (723.0, 268.0, "ELYSSA_COTTAGE")),
        ],
    )
    def test_building_exit_anchor_is_on_open_town_ground(
        self, child, stuck_position
    ):
        from engine.md_loader import configure_from_place_path
        from engine.session import (
            _entry_point_from_target_geometry,
            _safe_child_return_anchor,
        )

        town_path = "places/driftmoor"
        geometry = configure_from_place_path(town_path).scene_geometry

        # Fallback arrivals (used after sibling transitions) must not use the
        # old building-center connection marker.
        fallback = _entry_point_from_target_geometry(
            town_path, f"{town_path}/{child}", geometry
        )
        assert fallback is not None
        assert fallback[2] == "TOWN_COMMON"

        # A saved threshold that resolves to the footprint is normalized too.
        saved = _safe_child_return_anchor(
            geometry, town_path, child, stuck_position
        )
        assert saved[2] == "TOWN_COMMON"
        assert geometry.zone_at(Position(saved[0], saved[1])) == "TOWN_COMMON"

    def test_no_transition_for_non_enter_phrase(self):
        from engine.session import _infer_driftmoor_venue_transition
        out = _infer_driftmoor_venue_transition(
            "I look around the rooming house",
            "places/driftmoor",
            "ROOMING_HOUSE",
        )
        assert out is None

    def test_source_doorways_maps_children_to_connection_points(self):
        from engine.session import _driftmoor_source_doorways
        doors = dict(
            (child, (x, y)) for child, _conn, x, y in
            _driftmoor_source_doorways("places/driftmoor")
        )
        # authored `to_apothecary | 520 | 390 | .../bitter_remedy`
        assert doors.get("bitter_remedy") == (520.0, 390.0)
        # region/exit connections (to_region, to_harbor_water, …) are not venues
        assert "" not in doors
        assert "azure_sea" not in doors

    def test_enter_doorway_resolves_venue_and_door(self):
        from engine.session import _driftmoor_enter_doorway
        out = _driftmoor_enter_doorway(
            "I enter the apothecary", "places/driftmoor", "TOWN_COMMON", None)
        assert out is not None
        scene, (x, y, _zone) = out
        assert scene == "bitter_remedy"
        assert (x, y) == (520.0, 390.0)

    def test_first_class_forge_stables_and_corral_have_distinct_doorways(self):
        from engine.session import (
            _driftmoor_enter_doorway,
            _infer_driftmoor_venue_transition,
        )

        expected = {
            "I enter the forge": ("forge", (633.5, 146.0)),
            "I enter the stable": ("stables", (633.5, 97.5)),
            "I enter the corral": ("corral", (723.0, 54.0)),
        }
        for phrase, (scene_name, point) in expected.items():
            assert _infer_driftmoor_venue_transition(
                phrase, "places/driftmoor", "TOWN_COMMON"
            ) == scene_name
            doorway = _driftmoor_enter_doorway(
                phrase, "places/driftmoor", "TOWN_COMMON", None
            )
            assert doorway is not None
            assert doorway[0] == scene_name
            assert doorway[1][:2] == point

    def test_go_to_stables_through_forge_connection_enters_sibling(self):
        from engine.session import (
            _driftmoor_enter_doorway,
            _infer_driftmoor_venue_transition,
        )

        phrase = "I go to the stable"
        assert _infer_driftmoor_venue_transition(
            phrase, "places/driftmoor/forge", "FORGE"
        ) == "stables"
        doorway = _driftmoor_enter_doorway(
            phrase, "places/driftmoor/forge", "FORGE", None
        )
        assert doorway == ("stables", (22.0, 0.0, ""))

    def test_explicit_place_identity_supplies_type_and_aliases(self):
        from engine.session import (
            _driftmoor_place_registry,
            _infer_driftmoor_venue_transition,
        )

        forge = next(
            node for node in _driftmoor_place_registry()
            if node.place_path == "places/driftmoor/forge"
        )
        assert forge.place_type == "forge"
        assert "smithy" in forge.aliases
        assert _infer_driftmoor_venue_transition(
            "I enter the smithy", "places/driftmoor", "TOWN_COMMON"
        ) == "forge"

    def test_ironhoof_forge_proper_name_resolves_to_forge_place(self):
        from engine.session import _infer_driftmoor_venue_transition

        assert _infer_driftmoor_venue_transition(
            "I enter Ironhoof Forge", "places/driftmoor", "TOWN_COMMON"
        ) == "forge"

    def test_exit_forge_and_enter_stables_resolves_sibling_transition(self):
        from engine.session import _infer_driftmoor_venue_transition

        assert _infer_driftmoor_venue_transition(
            "I exit the forge and enter the stables",
            "places/driftmoor/forge",
            "FORGE",
        ) == "stables"

    def test_exit_rooming_house_and_enter_tavern_resolves_second_clause(self):
        from engine.session import _infer_driftmoor_venue_transition

        assert _infer_driftmoor_venue_transition(
            "exit and enter tavern",
            "places/driftmoor/weary_traveler",
            "COMMON_ROOM",
        ) == "broken_lantern"

    def test_exit_and_enter_venue_with_and_in_name(self):
        from engine.session import _infer_driftmoor_venue_transition

        assert _infer_driftmoor_venue_transition(
            "I exit the forge and enter Salt and Iron",
            "places/driftmoor/forge",
            "FORGE",
        ) == "salt_and_iron"

    def test_enter_doorway_none_for_exit(self):
        from engine.session import _driftmoor_enter_doorway
        # leaving a child back to the parent is not doorway-gated
        assert _driftmoor_enter_doorway(
            "I leave the rooming house",
            "places/driftmoor/weary_traveler", "COMMON_ROOM", None) is None

    def test_enter_doorway_none_for_non_enter(self):
        from engine.session import _driftmoor_enter_doorway
        assert _driftmoor_enter_doorway(
            "I look around the square", "places/driftmoor", "TOWN_COMMON", None) is None

    def test_weary_traveler_upstairs_is_a_reciprocal_child_place(self):
        from engine.md_loader import configure_from_place_path
        from engine.session import (
            _driftmoor_enter_doorway,
            _entry_point_from_target_geometry,
            _infer_driftmoor_venue_transition,
        )

        parent_path = "places/driftmoor/weary_traveler"
        upstairs_path = f"{parent_path}/upstairs"
        parent = configure_from_place_path(parent_path)
        upstairs = configure_from_place_path(upstairs_path)

        for phrase in (
            "I enter the upstairs",
            "I enter the guest rooms",
            "I go upstairs",
            "I climb the stairs",
        ):
            assert _infer_driftmoor_venue_transition(
                phrase, parent_path, "COMMON_ROOM"
            ) == "upstairs"
        assert _driftmoor_enter_doorway(
            "I enter the upstairs", parent_path, "COMMON_ROOM",
            parent.scene_geometry,
        ) == ("upstairs", (27.5, 18.0, "STAIRWAY"))
        assert _entry_point_from_target_geometry(
            upstairs_path, parent_path, upstairs.scene_geometry
        ) == (27.5, 5.0, "STAIR_LANDING")
        for phrase in ("I exit", "I go downstairs", "I descend the stairs"):
            assert _infer_driftmoor_venue_transition(
                phrase, upstairs_path, "UPSTAIRS_HALL"
            ) == "weary_traveler"

    def test_upstairs_arrival_seeds_player_marker_for_fog_of_war(self):
        from engine.md_loader import configure_from_place_path
        from engine.session import _seed_transition_actor_start

        cfg = configure_from_place_path(
            "places/driftmoor/weary_traveler/upstairs"
        )
        assert "gilthaness" not in cfg.scene_geometry.starting_positions
        _seed_transition_actor_start(
            cfg.scene_geometry,
            "gilthaness",
            {"gilthaness": (27.5, 5.0, "STAIR_LANDING")},
        )
        marker = cfg.scene_geometry.starting_positions["gilthaness"]
        assert (marker.x, marker.y) == (27.5, 5.0)

    def test_go_into_is_an_enterable_venue_phrase(self):
        from engine.session import _infer_driftmoor_venue_transition

        assert _infer_driftmoor_venue_transition(
            "I go into the meeting room",
            "places/driftmoor/broken_lantern",
            "MAIN_ROOM",
        ) == "meeting_room"

    def test_duplicate_upstairs_basename_resolves_within_source_hierarchy(self):
        from engine.session import _transition_target_place_path

        assert _transition_target_place_path(
            "upstairs", "places/driftmoor/weary_traveler"
        ) == "places/driftmoor/weary_traveler/upstairs"
        assert _transition_target_place_path(
            "upstairs", "places/driftmoor/broken_lantern"
        ) == "places/driftmoor/broken_lantern/upstairs"
        assert _transition_target_place_path(
            "weary_traveler", "places/driftmoor/weary_traveler/upstairs"
        ) == "places/driftmoor/weary_traveler"


class TestMovementInferenceWithoutZoneCenterHints:
    """Movement/POI behavior should rely on authored landmarks and zone names."""

    def _weary_geom(self):
        from types import SimpleNamespace as NS
        from models.space_time import Polygon, Position

        zones = {
            "GUEST_ROOMS": Polygon(vertices=[(0, 26), (65, 26), (65, 52), (0, 52)]),
            "COMMON_ROOM": Polygon(vertices=[(0, 0), (65, 0), (65, 26), (0, 26)]),
            "STORAGE_SHED": Polygon(vertices=[(65, 0), (84, 0), (84, 26), (65, 26)]),
            "EXTERIOR": Polygon(vertices=[(-9, -9), (94, -9), (94, 61), (-9, 61)]),
        }
        return NS(
            zones=zones,
            landmarks={
                "front_door": Position(32, 0),
                "hearth": Position(9, 13),
                "staircase": Position(55, 19),
                "guest_room_1": Position(13, 39),
                "guest_room_2": Position(32, 45),
                "guest_room_3": Position(52, 39),
            },
        )

    def test_points_of_interest_omit_generated_zone_centers(self):
        from engine.session import _build_points_of_interest

        out = _build_points_of_interest(
            self._weary_geom(),
            my_pos=(32.0, 13.0, "COMMON_ROOM"),
            visited_zones={"COMMON_ROOM"},
        )
        assert "zone center" not in out.lower(), out
        assert "staircase" in out, out

    def test_move_to_guest_room_targets_guest_zone_anchor(self):
        from engine.session import _infer_movement_destination

        dest = _infer_movement_destination(
            "I move to the guest room",
            self._weary_geom(),
            my_pos=(32.0, 13.0, "COMMON_ROOM"),
            visited_zones={"COMMON_ROOM"},
        )
        assert dest is not None
        x, y, zone = dest
        # First leg of cross-zone travel prefers a connector waypoint.
        assert (x, y) == (55, 19)
        assert zone == "COMMON_ROOM"

    def test_move_to_guest_room_advances_past_staircase_when_already_near(self):
        from engine.session import _infer_movement_destination

        dest = _infer_movement_destination(
            "I move to the guest room",
            self._weary_geom(),
            my_pos=(55.0, 19.0, "COMMON_ROOM"),
            visited_zones={"COMMON_ROOM"},
        )
        assert dest is not None
        x, y, zone = dest
        # After reaching the connector, next leg targets an authored anchor
        # in the destination zone.
        assert (x, y) == (52, 39)
        assert zone == "GUEST_ROOMS"


class TestHistoryEntryFormatting:
    def test_history_entry_inserts_blank_line_prefix_and_lines(self):
        from engine.session import _history_entry
        out = _history_entry("Gil", "Hello there", "waves", "The innkeeper watches him.")
        assert out.startswith("\n\nGil says: \"Hello there\"")
        assert "\nGil acts: waves\n" in out
        assert out.endswith("The innkeeper watches him.")

    def test_embedded_spoken_line_is_not_added_twice(self):
        from engine.session import _history_entry
        spoken = "Look here. The energy is pooling densely."
        prose = (
            'Elyssa taps the map. "Look here. The energy is pooling densely."'
        )
        out = _history_entry("Elyssa", spoken, "points to the map", prose)
        assert "Elyssa says:" not in out
        assert out.count(spoken) == 1


class TestHumanizeRecentContext:
    """The human RECENT CONTEXT collapses each says/acts/prose beat to one
    readable line (prose preferred), dropping redundant intent + movement noise."""

    def test_collapses_says_acts_prose_triple_to_prose(self):
        from engine.session import _humanize_recent_context
        raw = (
            'Gil says: "I\'ve seen shadowy creatures."\n'
            'Gil acts: I warn the room about the forest.\n'
            'Gil warns the room, his voice low. "I\'ve seen shadowy creatures."\n'
            'Maribel says: "Lord preserve us."\n'
            'Maribel acts: I move to the shelves.\n'
            'Maribel walks to the display shelves. "Lord preserve us."\n'
            '[MOVEMENT] maribel: (19,9) -> (9,9)'
        )
        assert _humanize_recent_context(raw).splitlines() == [
            'Gil warns the room, his voice low. "I\'ve seen shadowy creatures."',
            'Maribel walks to the display shelves. "Lord preserve us."',
        ]

    def test_keeps_quote_when_no_prose(self):
        from engine.session import _humanize_recent_context
        raw = 'Gil says: "Hello."\nGil acts: I wave.'
        assert _humanize_recent_context(raw) == 'Gil says: "Hello."'

    def test_keeps_action_when_only_acts(self):
        from engine.session import _humanize_recent_context
        raw = 'Gil acts: I search the shelf.'
        assert _humanize_recent_context(raw) == 'Gil acts: I search the shelf.'

    def test_preserves_plain_history_lines(self):
        from engine.session import _humanize_recent_context
        raw = "line 1\nline 2\nline 3"
        assert _humanize_recent_context(raw) == "line 1\nline 2\nline 3"

    def test_tidies_bare_player_utterance_to_name_colon_quote(self):
        from engine.session import _humanize_recent_context
        raw = 'gilthaness "do you have any crossbow bolts?".'
        assert _humanize_recent_context(raw) == 'Gilthaness: "do you have any crossbow bolts?"'

    def test_bare_utterance_titlecases_underscored_id(self):
        from engine.session import _humanize_recent_context
        raw = 'giant_spider "hiss".'
        assert _humanize_recent_context(raw) == 'Giant Spider: "hiss"'

    def test_bare_utterance_tidy_leaves_full_prose_untouched(self):
        from engine.session import _humanize_recent_context
        raw = 'Jorgen reaches beneath the counter. "A box of twenty for two copper," he says.'
        assert _humanize_recent_context(raw) == raw

    def test_empty_input_yields_empty(self):
        from engine.session import _humanize_recent_context
        assert _humanize_recent_context("") == ""


# Dropping/drawing a KIT weapon out of combat is now the unified
# affordance-gated dispatch — see tests/test_manipulation.py.


class TestDrawKitWeapon:
    """Drawing a KIT weapon into hand must work outside combat too — 'unsheathe
    my dagger' / 'get my dagger' should wield it, not just narrate that it did."""

    def _cs(self):
        from types import SimpleNamespace as NS
        from models.weapon import Weapon
        rapier = Weapon(id="rapier", name="Rapier", damage_dice="1d8",
                        damage_type="piercing")
        dagger = Weapon(id="dagger", name="Dagger", damage_dice="1d4",
                        damage_type="piercing")
        return NS(character=NS(name="Gil", hands=2), weapons=[rapier, dagger],
                  wielded=[], held_items=[])

    def test_draw_verbs_ground_via_latn(self):
        # The loadout draw-verb detection is LATN-grounded (draw/hold dims), not
        # a regex; the vocabulary lives in the lexicon.
        from engine.latn_resolver import intent_action_dims
        for phrase in ("get my dagger", "unsheathe the dagger", "hold my dagger",
                       "draw my rapier", "pull out my dagger"):
            assert intent_action_dims(phrase, ("draw", "hold")), phrase
        assert not intent_action_dims("I walk south", ("draw", "hold"))

    def test_unsheathe_named_weapon_wields_it(self):
        from engine.session import _apply_loadout_intent
        cs = self._cs()
        _apply_loadout_intent("I unsheathe my dagger", cs, [])
        assert "dagger" in cs.wielded

    def test_get_named_weapon_wields_it(self):
        from engine.session import _apply_loadout_intent
        cs = self._cs()
        _apply_loadout_intent("get my dagger", cs, [])
        assert "dagger" in cs.wielded

    def test_no_named_weapon_leaves_hands_unchanged(self):
        from engine.session import _apply_loadout_intent
        cs = self._cs()
        cs.wielded = ["rapier"]
        _apply_loadout_intent("hold still", cs, [])   # 'hold' but no weapon named
        assert cs.wielded == ["rapier"]

    def test_compound_sheathe_generic_sword_then_draw_dagger(self):
        from engine.session import _apply_loadout_intent
        from types import SimpleNamespace as NS
        from models.weapon import Weapon

        longsword = Weapon(
            id="longsword",
            name="Longsword",
            damage_dice="1d8",
            damage_type="slashing",
            tags=["martial", "melee", "sword"],
        )
        dagger = Weapon(
            id="dagger",
            name="Dagger",
            damage_dice="1d4",
            damage_type="piercing",
            tags=["simple", "melee", "dagger"],
        )
        cs = NS(
            character=NS(name="Gil", hands=2),
            weapons=[longsword, dagger],
            wielded=["longsword"],
            held_items=[],
        )

        _apply_loadout_intent("I sheathe my sword and draw my dagger", cs, [])

        assert "longsword" not in cs.wielded
        assert "dagger" in cs.wielded


class TestItemTransferHandModel:
    """take a non-weapon -> into a hand; stow -> pack (frees hand, keeps item);
    drop -> on the ground (removed from inventory)."""

    def _setup(self):
        from types import SimpleNamespace as NS
        cs = NS(character=NS(id="gil", name="Gil", inventory=[], hands=2,
                             current_hp=10, hp=10),
                scene_handle="Gil", weapons=[], wielded=[], held_items=[],
                episodic_memory=[])
        item = NS(id="torch", label="Torch", weapon=None, holder=None,
                  description="A pitch-soaked torch.", discovered_by=set(),
                  position=None, zone="ROOM")
        return cs, item

    def _transfer(self, verb, cs, item, text):
        from engine.session import _handle_item_transfer
        _handle_item_transfer(
            transfer_verb=verb, item_obj=item, label="Torch",
            character_id="gil", characters={"gil": cs}, active_characters={"gil"},
            current_positions={"gil": (1.0, 2.0, "ROOM")}, intent_text=text,
            actor_zone="ROOM", turn_num=1, game_time=None, attack_log=[],
            recent_events=[], cs=cs, authored_response=None,
        )

    def test_take_puts_non_weapon_in_hand(self):
        from engine import loadout
        cs, item = self._setup()
        self._transfer("take", cs, item, "pick up the torch")
        assert item.holder == "gil"
        assert "torch" in cs.character.inventory
        assert loadout.held_items(cs) == ["torch"]

    def test_take_narrates_item_description(self):
        cs, item = self._setup()
        log: list[str] = []
        from engine.session import _handle_item_transfer
        _handle_item_transfer(
            transfer_verb="take", item_obj=item, label="Torch",
            character_id="gil", characters={"gil": cs}, active_characters={"gil"},
            current_positions={"gil": (1.0, 2.0, "ROOM")},
            intent_text="pick up the torch", actor_zone="ROOM", turn_num=1,
            game_time=None, attack_log=log, recent_events=[], cs=cs,
            authored_response=None,
        )
        # The narrator log carries the authored description for a detailed look.
        assert any("pitch-soaked torch" in line for line in log)

    @pytest.mark.parametrize("command, worn", [
        ("I pick up the backpack and wear it", True),
        ("I pick up the backpack and I wear it.", True),
        ("I pick up the backpack, then put it on", True),
        ("I pick up the backpack then don it", True),
        ("I pick up the backpack and do not wear it", False),
        ("I pick up the backpack and wear the cloak", False),
        ("I pick up the backpack and you wear it", False),
    ])
    def test_take_and_wear_it_uses_the_thing_just_picked_up(self, command, worn):
        from models.thing import Thing, WEARABLE, WORN

        cs, _ = self._setup()
        cs.pack = []
        cs.things = []
        pack = Thing(id="backpack", label="Backpack", pickable=True,
                     affordances={WEARABLE}, zone="ROOM")
        self._transfer("take", cs, pack, command)
        assert pack.holder == "gil"
        assert (pack.carry.location == WORN) is worn
        assert pack.id in cs.character.inventory
        assert cs.held_items == ([] if worn else [pack.id])

    def test_stow_moves_to_pack_keeping_item(self):
        from engine import loadout
        cs, item = self._setup()
        self._transfer("take", cs, item, "pick up the torch")
        self._transfer("stow", cs, item, "save the torch")
        assert item.holder == "gil"                 # still carried
        assert "torch" in cs.character.inventory     # still in the pack
        assert loadout.held_items(cs) == []          # but no longer in hand

    def test_drop_returns_it_to_the_ground(self):
        from engine import loadout
        cs, item = self._setup()
        self._transfer("take", cs, item, "pick up the torch")
        self._transfer("drop", cs, item, "drop the torch")
        assert item.holder is None                   # on the ground
        assert "torch" not in cs.character.inventory
        assert loadout.held_items(cs) == []          # hand freed

    def test_drop_backpack_stays_item_transfer_not_movement(self):
        from engine.session import _handle_item_transfer
        from engine import loadout
        from types import SimpleNamespace as NS

        cs = NS(character=NS(id="gil", name="Gil", inventory=[], hands=2,
                             current_hp=10, hp=10),
                scene_handle="Gil", weapons=[], wielded=[], held_items=["gils_pack"],
                episodic_memory=[])
        item = NS(id="gils_pack", label="Gil's Pack", weapon=None, holder="gil",
                  description="A sturdy backpack.", discovered_by=set(),
                  position=None, zone="ROOM")
        _handle_item_transfer(
            transfer_verb="drop", item_obj=item, label="Gil's Pack",
            character_id="gil", characters={"gil": cs}, active_characters={"gil"},
            current_positions={"gil": (1.0, 2.0, "ROOM")}, intent_text="drop the backpack",
            actor_zone="ROOM", turn_num=1, game_time=None, attack_log=[],
            recent_events=[], cs=cs, authored_response=None,
        )
        assert item.holder is None
        assert loadout.held_items(cs) == []


class TestSyncCarriedItemPositions:
    """Carried items follow their holder so possession verbs resolve in the
    holder's current zone after they move."""

    def test_held_item_follows_holder(self):
        from engine.session import _sync_carried_item_positions
        from types import SimpleNamespace as NS
        from models.space_time import Position
        item = NS(holder="gil", position=Position(1.0, 1.0), zone="ENTRY CHAMBER")
        loose = NS(holder=None, position=Position(5.0, 5.0), zone="ENTRY CHAMBER")
        items = {"torch": item, "rock": loose}
        _sync_carried_item_positions(
            {"gil": NS()}, {"gil": (50.0, 60.0, "FIRST PASSAGE")}, items)
        assert item.zone == "FIRST PASSAGE"
        assert (item.position.x, item.position.y) == (50.0, 60.0)
        # Loose item (no holder) is untouched.
        assert loose.zone == "ENTRY CHAMBER"
        assert (loose.position.x, loose.position.y) == (5.0, 5.0)

    def test_noop_without_items(self):
        from engine.session import _sync_carried_item_positions
        _sync_carried_item_positions({}, {}, None)  # no error, no-op

    def test_unknown_holder_skipped(self):
        from engine.session import _sync_carried_item_positions
        from types import SimpleNamespace as NS
        from models.space_time import Position
        item = NS(holder="ghost", position=Position(1.0, 1.0), zone="ENTRY CHAMBER")
        _sync_carried_item_positions({}, {"ghost": (9.0, 9.0, "X")}, {"t": item})
        assert item.zone == "ENTRY CHAMBER"  # holder not among characters


class TestFindTakeableWeaponItem:
    """"pick up the mace and attack" must ground the mace item in reach."""

    def _items(self):
        from types import SimpleNamespace as NS
        from models.weapon import Weapon
        mace_w = Weapon(id="mace_plus_one", name="Mace +1", damage_dice="1d6+1",
                        damage_type="bludgeoning", attack_bonus=1, reach=5)
        return {
            "mace_plus_one": NS(id="mace_plus_one", weapon=mace_w,
                                label="Banded Mace", holder=None,
                                zone="SECRET CHAMBER"),
            "bones": NS(id="bones", weapon=None, label="Remains",
                        holder=None, zone="SECRET CHAMBER"),
        }

    def test_finds_named_weapon_in_zone(self):
        from engine.session import _find_takeable_weapon_item
        it = _find_takeable_weapon_item(
            "I pick up the mace and attack the spider",
            self._items(), "SECRET CHAMBER")
        assert it is not None and it.id == "mace_plus_one"

    def test_skips_when_in_other_zone(self):
        from engine.session import _find_takeable_weapon_item
        assert _find_takeable_weapon_item(
            "pick up the mace", self._items(), "ENTRY CHAMBER") is None

    def test_skips_when_already_held(self):
        from engine.session import _find_takeable_weapon_item
        items = self._items()
        items["mace_plus_one"].holder = "gilthaness"
        assert _find_takeable_weapon_item(
            "pick up the mace", items, "SECRET CHAMBER") is None

    def test_non_weapon_item_not_returned(self):
        from engine.session import _find_takeable_weapon_item
        assert _find_takeable_weapon_item(
            "pick up the remains", self._items(), "SECRET CHAMBER") is None


class TestNextZoneToward:
    """Zone-graph routing: one hop at a time toward a cross-zone destination."""

    @pytest.fixture(scope="class")
    def geo(self):
        from pathlib import Path
        from models.geometry_loader import load_geometry
        return load_geometry(Path(
            "scenario/places/obelisk_reach/echoing_caverns/GEOMETRY.md"))

    def test_routes_first_hop_through_passage(self, geo):
        from engine.session import _next_zone_toward
        # Secret Chamber -> Rocky Passage -> Echo Chamber -> First Passage:
        # the first step toward First Passage is the Rocky Passage.
        assert _next_zone_toward(geo, "SECRET CHAMBER", "FIRST PASSAGE") == "Rocky Passage"
        assert _next_zone_toward(geo, "SECRET CHAMBER", "ENTRY CHAMBER") == "Rocky Passage"

    def test_routes_back_the_other_way(self, geo):
        from engine.session import _next_zone_toward
        assert _next_zone_toward(geo, "ENTRY CHAMBER", "SECRET CHAMBER") == "First Passage"

    def test_adjacent_zone_is_its_own_first_hop(self, geo):
        from engine.session import _next_zone_toward
        assert _next_zone_toward(geo, "FIRST PASSAGE", "ECHO CHAMBER") == "Echo Chamber"

    def test_same_zone_returns_none(self, geo):
        from engine.session import _next_zone_toward
        assert _next_zone_toward(geo, "ECHO CHAMBER", "ECHO CHAMBER") is None

    def test_unknown_zone_returns_none(self, geo):
        from engine.session import _next_zone_toward
        assert _next_zone_toward(geo, "SECRET CHAMBER", "NOWHERE") is None


class TestDirectPathClear:
    """Regression: cross-zone routing must not discard an already-good target.

    A target landmark already resolved through a doorway (e.g. "move to the
    lab_door", which _infer_movement_destination backfills to the landmark's
    own position) must survive the cross-zone routing check, not get
    replaced by _waypoint_for_zone's generic "nearest boundary point toward
    the centroid" guess — which only knows the destination zone's polygon,
    not where its actual door sits, and can land inside a wall the real door
    doesn't share, leaving the mover stuck against it turn after turn.
    """

    @pytest.fixture(scope="class")
    def geo(self):
        from pathlib import Path
        from models.geometry_loader import load_geometry
        return load_geometry(Path(
            "scenario/places/driftmoor/elyssa_cottage/GEOMETRY.md"))

    def test_the_actual_door_is_clear(self, geo):
        from engine.session import _direct_path_clear
        lab_door = geo.landmarks["lab_door"]
        assert _direct_path_clear(
            "elyssa", (8.0, 6.0, "STUDY"), (lab_door.x, lab_door.y), geo,
        ) is True

    @pytest.fixture
    def door_offset_from_wall_geo(self):
        """A minimal synthetic scene shaped like the original bug report:
        a doorway well off-center in the shared wall, so the naive "nearest
        boundary point toward the centroid" guess a real door position
        wouldn't make lands inside the wall segment instead of the gap.

        Deliberately not the live elyssa_cottage GEOMETRY.md — that file is
        actively hand-edited (doors get dragged around in the map editor),
        so pinning this regression to it would make the test's pass/fail
        depend on unrelated content edits.
        """
        from models.space_time import Polygon, Position, SceneGeometry
        return SceneGeometry(
            name="Door Offset Test", place_path="places/test/door_offset",
            z_level=0.0, width=29.0, height=16.0, origin=Position(0, 0),
            zones={
                "STUDY": Polygon([(0, 0), (16, 0), (16, 14.5), (0, 14.5)]),
                "LABORATORY": Polygon([(16, 4.5), (29, 4.5), (29, 16), (16, 16)]),
            },
            impassable=[
                Polygon([(16, 4.5), (17, 4.5), (17, 8.5), (16, 8.5)]),
                Polygon([(16, 10.5), (17, 10.5), (17, 16), (16, 16)]),
            ],
            landmarks={"lab_door": Position(16, 9.5)},
        )

    def test_naive_entry_point_alone_would_be_blocked(
        self, door_offset_from_wall_geo,
    ):
        """The bug in one line: _entry_point_inside_zone's generic "nearest
        boundary point toward the centroid" guess, on its own, lands inside
        a wall for this geometry — which is exactly why _waypoint_for_zone
        must not use it when an authored door already tells us where the
        real gap is (see the next test)."""
        from engine.geometry import _entry_point_inside_zone
        from engine.session import _direct_path_clear
        geo = door_offset_from_wall_geo
        origin = (8.0, 6.0, "STUDY")
        naive = _entry_point_inside_zone(
            actor_x=origin[0], actor_y=origin[1],
            target_poly=geo.zones["LABORATORY"], inset=3.0,
        )
        assert _direct_path_clear("elyssa", origin, naive, geo) is False
        # The real door, meanwhile, is reachable in a straight line — that's
        # the target the router must not discard in favor of the guess above.
        lab_door = geo.landmarks["lab_door"]
        assert _direct_path_clear(
            "elyssa", origin, (lab_door.x, lab_door.y), geo,
        ) is True

    def test_waypoint_for_zone_finds_the_real_door_instead(
        self, door_offset_from_wall_geo,
    ):
        """_waypoint_for_zone itself must be door-aware: given the same
        geometry as above, it should route through the authored lab_door
        landmark rather than reproducing the naive guess's wall-clipping
        mistake."""
        from engine.session import _direct_path_clear, _waypoint_for_zone
        geo = door_offset_from_wall_geo
        origin = (8.0, 6.0, "STUDY")
        waypoint = _waypoint_for_zone(
            character_id="elyssa",
            current_positions={"elyssa": origin},
            scene_geometry=geo,
            target_zone="LABORATORY",
        )
        assert waypoint is not None
        assert _direct_path_clear("elyssa", origin, waypoint, geo) is True


# ---------------------------------------------------------------------------
# run_session — stub mode (no LLMs)
# ---------------------------------------------------------------------------

class TestRunSessionStub:
    """run_session with default stub roles — no LLM calls."""

    def test_single_turn_single_character(self, aeliana_session):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}  # all stubs
        result = asyncio.run(run_session(characters, roles, num_turns=1))

        assert isinstance(result, SessionResult)
        assert len(result.turns) == 1
        assert result.turns[0].turn == 1
        assert len(result.turns[0].character_results) == 1
        assert result.turns[0].character_results[0].character_id == "aeliana"

    def test_multi_turn(self, aeliana_session):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        result = asyncio.run(run_session(characters, roles, num_turns=3))

        assert len(result.turns) == 3
        for i, tr in enumerate(result.turns):
            assert tr.turn == i + 1

    def test_two_characters(self, aeliana_session, fennel_session):
        characters = {
            "aeliana": aeliana_session,
            "fennel": fennel_session,
        }
        roles = {
            "aeliana": RoleSet(),
            "fennel": RoleSet(),
        }
        result = asyncio.run(run_session(characters, roles, num_turns=1))

        assert len(result.turns[0].character_results) == 2
        ids = {r.character_id for r in result.turns[0].character_results}
        assert ids == {"aeliana", "fennel"}

    def test_on_character_acted_fires_per_initiative(self, aeliana_session,
                                                      fennel_session):
        """The per-initiative hook fires once per acting character per turn, with
        that character's id and a positions snapshot — so live views (the web
        map) can refresh after each move, not just at end of turn."""
        characters = {"aeliana": aeliana_session, "fennel": fennel_session}
        roles = {"aeliana": RoleSet(), "fennel": RoleSet()}
        calls: list[tuple] = []
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            on_character_acted=lambda cid, turn, pos, cr: calls.append((cid, turn, pos, cr)),
        ))
        assert {c[0] for c in calls} == {"aeliana", "fennel"}  # both fired
        assert all(c[1] == 1 for c in calls)                   # turn 1
        assert all(isinstance(c[2], dict) for c in calls)      # positions snapshot
        # cr carries this character's result (id matches) for live narration.
        assert all(c[3].character_id == c[0] for c in calls)

    def test_scene_transition_stops_remaining_source_initiative(self):
        """Once an actor crosses a connection, old-scene NPC slots are skipped."""
        import inspect
        from engine.session import iter_session

        source = inspect.getsource(iter_session)
        transition_break = source.index(
            "if pending_scene_transition is not None:\n                break"
        )
        transition_apply = source.index(
            "if pending_scene_transition is not None:", transition_break + 1
        )
        assert transition_break < transition_apply
        assert (
            "pending_scene_transition is None\n"
            "                    and not in_combat and _social_target"
        ) in source

    def test_initiative_determines_order(self, aeliana_session, fennel_session):
        """Characters should act in initiative order (varies by roll)."""
        characters = {
            "aeliana": aeliana_session,
            "fennel": fennel_session,
        }
        roles = {
            "aeliana": RoleSet(),
            "fennel": RoleSet(),
        }
        # Run with a fixed seed to get deterministic initiative
        result = asyncio.run(run_session(
            characters, roles, num_turns=1, rng=random.Random(42),
        ))
        order = result.turns[0].initiative_order
        assert len(order) == 2
        assert set(order) == {"aeliana", "fennel"}

    def test_returns_final_conditions(self, aeliana_session):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        result = asyncio.run(run_session(characters, roles, num_turns=1))

        assert "aeliana" in result.final_conditions
        assert isinstance(result.final_conditions["aeliana"], CharacterCondition)


# ---------------------------------------------------------------------------
# Condition delta application
# ---------------------------------------------------------------------------

class TestConditionDeltas:
    def test_deltas_applied_after_turn(self, aeliana_session):
        """DMLeft condition_deltas should update the character's condition."""
        original_dopamine = aeliana_session.condition.state.dopamine

        # Mock DMLeft that returns specific deltas
        async def dm_left_llm(sys, usr):
            return (
                "**APPROVED** — Yes\n"
                "**MODIFIED ACTION** — none\n"
                "**NEW POSITION** — none\n"
                "**CONDITION** — dopamine +0.1, cortisol -0.05\n"
                "**EVENTS** — none\n"
                "**NOTES** — test"
            )

        characters = {"aeliana": aeliana_session}
        roles = {
            "aeliana": RoleSet(dm_left=DMLeft(call_llm=dm_left_llm)),
        }
        result = asyncio.run(run_session(characters, roles, num_turns=1))

        # Condition should have been updated
        new_dopamine = aeliana_session.condition.state.dopamine
        assert new_dopamine > original_dopamine

    def test_deltas_accumulate_across_turns(self, aeliana_session):
        """Deltas from multiple turns should stack."""
        original_cortisol = aeliana_session.condition.state.cortisol

        async def dm_left_llm(sys, usr):
            return (
                "**APPROVED** — Yes\n"
                "**MODIFIED ACTION** — none\n"
                "**NEW POSITION** — none\n"
                "**CONDITION** — cortisol +0.1\n"
                "**EVENTS** — none\n"
                "**NOTES** — stress"
            )

        characters = {"aeliana": aeliana_session}
        roles = {
            "aeliana": RoleSet(dm_left=DMLeft(call_llm=dm_left_llm)),
        }
        result = asyncio.run(run_session(characters, roles, num_turns=3))

        # Cortisol should have increased by ~0.3 (3 turns × 0.1)
        new_cortisol = aeliana_session.condition.state.cortisol
        assert new_cortisol > original_cortisol + 0.2


# ---------------------------------------------------------------------------
# Scene history accumulation
# ---------------------------------------------------------------------------

class TestSceneHistory:
    def test_narration_accumulates(self, aeliana_session, fennel_session):
        """Each character's narration should be visible to later characters."""
        call_count = 0
        captured_contexts = {}

        async def tracking_player_left(sys, usr):
            nonlocal call_count
            call_count += 1
            # Just capture what scene context each call gets
            captured_contexts[call_count] = usr
            return "**INTENT** — " + f"action_{call_count}" + "\n**MOVEMENT** — none\n**TARGET** — none"

        characters = {
            "aeliana": aeliana_session,
            "fennel": fennel_session,
        }
        roles = {
            "aeliana": RoleSet(
                player_left=PlayerLeft(call_llm=tracking_player_left),
            ),
            "fennel": RoleSet(
                player_left=PlayerLeft(call_llm=tracking_player_left),
            ),
        }
        # Use deterministic initiative
        result = asyncio.run(run_session(
            characters, roles, num_turns=1, rng=random.Random(99),
        ))
        # At minimum, both characters should have been called
        assert call_count >= 2


# ---------------------------------------------------------------------------
# Checkpoint persistence
# ---------------------------------------------------------------------------

class TestCheckpointing:
    def _make_resume_spellcaster(self) -> CharacterSession:
        caster = PlayerCharacter(
            id="tobin",
            name="Tobin",
            race="Halfling",
            character_type="player",
            character_class="Cleric",
            level=3,
            hp=24,
            current_hp=24,
            dexterity=10,
        )
        caster.spellcasting = SpellcastingProfile(
            ability="WIS",
            save_dc=13,
            attack_bonus=5,
            cantrips=[Spell(name="Guidance", level=0)],
            prepared=[Spell(name="Healing Word", level=1), Spell(name="Bless", level=1)],
            known=[],
            spell_slots_max={1: 4},
            spell_slots_used={1: 0},
        )
        return CharacterSession(
            character=caster,
            condition=CharacterCondition(
                character_id="tobin",
                character_name="Tobin",
                state=NeurochemicalState(),
            ),
            soul="",
            identity="",
            initial_scene="At the chapel.",
        )

    def _make_resume_spell_ally(self) -> CharacterSession:
        ally = PlayerCharacter(
            id="brenna",
            name="Brenna",
            race="Human",
            character_type="player",
            character_class="Fighter",
            level=3,
            hp=28,
            current_hp=28,
            dexterity=8,
        )
        return CharacterSession(
            character=ally,
            condition=CharacterCondition(
                character_id="brenna",
                character_name="Brenna",
                state=NeurochemicalState(),
            ),
            soul="",
            identity="",
            initial_scene="At the chapel.",
        )

    def test_saves_turn_json(self, aeliana_session, tmp_path):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        result = asyncio.run(run_session(
            characters, roles, num_turns=2,
            checkpoint_dir=tmp_path,
        ))

        # Should have saved 2 turn files
        files = sorted(tmp_path.glob("turn_*.json"))
        assert len(files) == 2
        assert files[0].name == "turn_0001.json"
        assert files[1].name == "turn_0002.json"

    def test_checkpoint_contains_results(self, aeliana_session, tmp_path):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            checkpoint_dir=tmp_path,
        ))

        data = json.loads((tmp_path / "turn_0001.json").read_text())
        assert data["turn"] == 1
        assert "character_results" in data
        assert len(data["character_results"]) == 1
        assert data["character_results"][0]["character_id"] == "aeliana"

    def test_checkpoint_contains_conditions(self, aeliana_session, tmp_path):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            checkpoint_dir=tmp_path,
        ))

        data = json.loads((tmp_path / "turn_0001.json").read_text())
        assert "conditions" in data
        assert "aeliana" in data["conditions"]
        assert "dopamine" in data["conditions"]["aeliana"]

    def test_checkpoint_contains_hp(self, aeliana_session, tmp_path):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            checkpoint_dir=tmp_path,
        ))

        data = json.loads((tmp_path / "turn_0001.json").read_text())
        assert "hp" in data
        assert "aeliana" in data["hp"]
        assert "current" in data["hp"]["aeliana"]
        assert "max" in data["hp"]["aeliana"]

    def test_no_checkpoint_when_dir_is_none(self, aeliana_session, tmp_path):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        result = asyncio.run(run_session(
            characters, roles, num_turns=1,
            checkpoint_dir=None,
        ))
        # Should succeed without saving anything
        assert len(result.turns) == 1

    def test_game_time_checkpoint_naming(self, aeliana_session, tmp_path):
        """With game_time, checkpoints use day/time naming."""
        gt = GameTime(hour=14, minute=30, day=1, season="spring",
                      turn_duration=10, absolute_turn=0)
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=2,
            checkpoint_dir=tmp_path, game_time=gt,
        ))
        files = sorted(tmp_path.glob("day*.json"))
        assert len(files) == 2
        assert files[0].name == "day1_14h30m.json"
        assert files[1].name == "day1_14h40m.json"

    def test_game_time_melee_naming(self, aeliana_session, tmp_path):
        """Melee turns use 1-minute intervals."""
        gt = GameTime(hour=14, minute=30, day=1, season="spring",
                      turn_duration=1, absolute_turn=0)
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=3,
            checkpoint_dir=tmp_path, game_time=gt,
        ))
        files = sorted(tmp_path.glob("day*.json"))
        assert len(files) == 3
        assert files[0].name == "day1_14h30m.json"
        assert files[1].name == "day1_14h31m.json"
        assert files[2].name == "day1_14h32m.json"

    def test_game_time_in_checkpoint_data(self, aeliana_session, tmp_path):
        """Checkpoint JSON should contain game_time metadata."""
        gt = GameTime(hour=14, minute=30, day=1, season="spring",
                      turn_duration=10, absolute_turn=0)
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            checkpoint_dir=tmp_path, game_time=gt,
        ))
        data = json.loads((tmp_path / "day1_14h30m.json").read_text())
        assert data["game_time"]["hour"] == 14
        assert data["game_time"]["minute"] == 30
        assert data["game_time"]["day"] == 1
        assert data["game_time"]["period"] == "afternoon"

    def test_no_game_time_uses_turn_naming(self, aeliana_session, tmp_path):
        """Without game_time, falls back to turn_NNNN naming."""
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            checkpoint_dir=tmp_path,
        ))
        files = sorted(tmp_path.glob("turn_*.json"))
        assert len(files) == 1
        assert files[0].name == "turn_0001.json"

    def test_checkpoint_contains_positions(self, aeliana_session, tmp_path):
        """Checkpoint should save current_positions so resume restores them."""
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            checkpoint_dir=tmp_path,
        ))
        data = json.loads((tmp_path / "turn_0001.json").read_text())
        assert "current_positions" in data

    def test_load_resume_restores_positions(self, aeliana_session, tmp_path):
        """load_resume_state should return positions from the last checkpoint."""
        # Manually write a checkpoint with known positions
        checkpoint_data = {
            "turn": 3,
            "in_combat": False,
            "active_characters": ["aeliana"],
            "game_time": None,
            "initiative_order": ["aeliana"],
            "character_results": [],
            "conditions": {},
            "hp": {"aeliana": {"current": 10, "max": 12}},
            "current_positions": {
                "aeliana": {"x": 202.2, "y": 125.1, "zone": "FOREST"},
            },
        }
        (tmp_path / "turn_0003.json").write_text(json.dumps(checkpoint_data))

        characters = {"aeliana": aeliana_session}
        last_turn, _, _, _, positions, _, _ = load_resume_state(tmp_path, characters)

        assert last_turn == 3
        assert "aeliana" in positions
        assert positions["aeliana"] == (202.2, 125.1, "FOREST")

    def test_load_resume_restores_posture_and_prone_condition(
        self, aeliana_session, tmp_path
    ):
        checkpoint_data = {
            "turn": 3,
            "active_characters": ["aeliana"],
            "character_results": [],
            "conditions": {},
            "hp": {"aeliana": {"current": 10, "max": 12}},
            "current_positions": {},
            "postures": {"aeliana": "prone"},
        }
        (tmp_path / "turn_0003.json").write_text(json.dumps(checkpoint_data))
        load_resume_state(tmp_path, {"aeliana": aeliana_session})
        assert aeliana_session.posture == "prone"
        assert "prone" in aeliana_session.character.conditions

    def test_resume_positions_override_game_state_summary(self, aeliana_session, tmp_path):
        """iter_session with initial_positions should start from checkpoint positions."""
        # Write checkpoint with Aeliana at a known non-starting position
        checkpoint_data = {
            "turn": 2,
            "in_combat": False,
            "active_characters": ["aeliana"],
            "game_time": None,
            "initiative_order": ["aeliana"],
            "character_results": [],
            "conditions": {},
            "hp": {"aeliana": {"current": 12, "max": 12}},
            "current_positions": {
                "aeliana": {"x": 202.2, "y": 125.1, "zone": "FOREST"},
            },
        }
        (tmp_path / "turn_0002.json").write_text(json.dumps(checkpoint_data))

        # game_state_summary has the OLD starting position
        game_state_summary = (
            "| character | x | y | zone |\n"
            "|-----------|-----|-----|------|\n"
            "| aeliana | 256.75 | 81.25 | TRAIL |\n\n"
            "Test scene."
        )
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        _, _, _, _, positions, _, _ = load_resume_state(tmp_path, characters)

        # Confirm iter_session uses checkpoint positions, not game_state_summary positions
        captured: list = []

        async def _run():
            async for tr in iter_session(
                characters, roles, num_turns=1,
                game_state_summary=game_state_summary,
                start_turn=3,
                initial_positions=positions,
            ):
                captured.append(tr)

        asyncio.run(_run())
        assert captured  # ran at least one turn — positions were accepted

    def test_resume_keeps_spell_duration_progress(self, tmp_path):
        tobin = self._make_resume_spellcaster()
        brenna = self._make_resume_spell_ally()
        characters = {"tobin": tobin, "brenna": brenna}

        async def cast_guidance_llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — Cast Guidance on Tobin.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — tobin"
            )

        roles = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=cast_guidance_llm)),
            "brenna": RoleSet(),
        }

        asyncio.run(run_session(characters, roles, num_turns=1, checkpoint_dir=tmp_path, rng=random.Random(31)))

        first_cp = json.loads((tmp_path / "turn_0001.json").read_text())
        assert first_cp["spell_runtime"]["active_effects"][0]["spell_name"] == "Guidance"
        assert first_cp["spell_runtime"]["active_effects"][0]["remaining_rounds"] == 9

        (
            last_turn,
            _,
            history,
            active_chars,
            positions,
            party_examination_state,
            spell_runtime,
        ) = load_resume_state(tmp_path, characters)

        async def no_spell_llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — Observe the room.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — none"
            )

        roles2 = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=no_spell_llm)),
            "brenna": RoleSet(),
        }

        asyncio.run(
            run_session(
                characters,
                roles2,
                num_turns=1,
                checkpoint_dir=tmp_path,
                rng=random.Random(32),
                start_turn=last_turn + 1,
                initial_history=history,
                initial_active_characters=active_chars,
                initial_positions=positions,
                initial_party_examination_state=party_examination_state,
                initial_spell_runtime=spell_runtime,
            )
        )

        second_cp = json.loads((tmp_path / "turn_0002.json").read_text())
        assert second_cp["spell_runtime"]["active_effects"][0]["spell_name"] == "Guidance"
        assert second_cp["spell_runtime"]["active_effects"][0]["remaining_rounds"] == 8

    def test_resume_replaces_prior_concentration_effect(self, tmp_path):
        tobin = self._make_resume_spellcaster()
        brenna = self._make_resume_spell_ally()
        characters = {"tobin": tobin, "brenna": brenna}

        async def cast_guidance_llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — Cast Guidance on Tobin.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — tobin"
            )

        roles = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=cast_guidance_llm)),
            "brenna": RoleSet(),
        }

        asyncio.run(run_session(characters, roles, num_turns=1, checkpoint_dir=tmp_path, rng=random.Random(41)))

        (
            last_turn,
            _,
            history,
            active_chars,
            positions,
            party_examination_state,
            spell_runtime,
        ) = load_resume_state(tmp_path, characters)

        async def cast_bless_llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — Cast Bless on Brenna.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — brenna"
            )

        roles2 = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=cast_bless_llm)),
            "brenna": RoleSet(),
        }

        resumed = asyncio.run(
            run_session(
                characters,
                roles2,
                num_turns=1,
                checkpoint_dir=tmp_path,
                rng=random.Random(42),
                start_turn=last_turn + 1,
                initial_history=history,
                initial_active_characters=active_chars,
                initial_positions=positions,
                initial_party_examination_state=party_examination_state,
                initial_spell_runtime=spell_runtime,
            )
        )

        tobin_cr = next(cr for cr in resumed.turns[0].character_results if cr.character_id == "tobin")
        assert tobin_cr.adjudication.approved
        assert "ended effect" in tobin_cr.adjudication.notes.lower()
        assert "guidance" in tobin_cr.adjudication.notes.lower()

    def test_save_turn_serializes_spell_runtime(self, aeliana_session, tmp_path):
        characters = {"aeliana": aeliana_session}
        runtime = SpellRuntimeState(
            active_effects=[
                ActiveSpellEffect(
                    spell_name="Guidance",
                    caster_id="aeliana",
                    target_ids=["aeliana"],
                    remaining_rounds=9,
                    concentration=True,
                )
            ]
        )
        runtime.concentration_by_caster["aeliana"] = runtime.active_effects[0]

        turn_result = TurnResult(turn=1, initiative_order=["aeliana"], character_results=[])
        _save_turn(tmp_path, 1, turn_result, characters, spell_runtime=runtime)

        data = json.loads((tmp_path / "turn_0001.json").read_text())
        assert "spell_runtime" in data
        assert data["spell_runtime"]["active_effects"][0]["spell_name"] == "Guidance"
        assert data["spell_runtime"]["concentration_by_caster"]["aeliana"] == "Guidance"

    def test_load_resume_restores_spell_runtime(self, aeliana_session, tmp_path):
        checkpoint_data = {
            "turn": 3,
            "in_combat": False,
            "active_characters": ["aeliana"],
            "game_time": None,
            "initiative_order": ["aeliana"],
            "character_results": [],
            "conditions": {},
            "hp": {"aeliana": {"current": 10, "max": 12}},
            "current_positions": {
                "aeliana": {"x": 202.2, "y": 125.1, "zone": "FOREST"},
            },
            "spell_runtime": {
                "active_effects": [
                    {
                        "spell_name": "Bless",
                        "caster_id": "aeliana",
                        "target_ids": ["aeliana"],
                        "remaining_rounds": 6,
                        "concentration": True,
                    }
                ],
                "concentration_by_caster": {"aeliana": "Bless"},
            },
        }
        (tmp_path / "turn_0003.json").write_text(json.dumps(checkpoint_data))

        characters = {"aeliana": aeliana_session}
        _, _, _, _, _, _, runtime = load_resume_state(tmp_path, characters)

        assert len(runtime.active_effects) == 1
        assert runtime.active_effects[0].spell_name == "Bless"
        assert runtime.concentration_by_caster["aeliana"].spell_name == "Bless"


class TestCheckpointFilename:
    def test_without_game_time(self):
        assert _checkpoint_filename(1) == "turn_0001.json"
        assert _checkpoint_filename(42) == "turn_0042.json"

    def test_with_game_time(self):
        gt = GameTime(hour=14, minute=30, day=1, season="spring",
                      turn_duration=10, absolute_turn=0)
        assert _checkpoint_filename(1, gt) == "day1_14h30m.json"

    def test_midnight_wrap(self):
        gt = GameTime(hour=0, minute=5, day=2, season="winter",
                      turn_duration=10, absolute_turn=0)
        assert _checkpoint_filename(1, gt) == "day2_00h05m.json"


# ---------------------------------------------------------------------------
# SessionResult
# ---------------------------------------------------------------------------

class TestSessionResult:
    def test_has_all_turns(self, aeliana_session):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        result = asyncio.run(run_session(characters, roles, num_turns=2))

        assert len(result.turns) == 2
        assert result.turns[0].turn == 1
        assert result.turns[1].turn == 2

    def test_scene_history_returned(self, aeliana_session):
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        result = asyncio.run(run_session(characters, roles, num_turns=1))

        # scene_history should be a string (may be empty for stubs)
        assert isinstance(result.scene_history, str)


# ---------------------------------------------------------------------------
# DMLeft receives game_state and geometry context
# ---------------------------------------------------------------------------

class TestDMLeftContext:
    def test_geometry_passed_to_dmleft(self, aeliana_session):
        """DMLeft should receive the geometry_summary in its prompt."""
        captured_prompts = []

        async def capturing_dm_llm(sys, usr):
            captured_prompts.append(usr)
            return (
                "**APPROVED** — Yes\n"
                "**MODIFIED ACTION** — none\n"
                "**NEW POSITION** — none\n"
                "**CONDITION** — none\n"
                "**EVENTS** — none\n"
                "**NOTES** — test"
            )

        characters = {"aeliana": aeliana_session}
        roles = {
            "aeliana": RoleSet(dm_left=DMLeft(call_llm=capturing_dm_llm)),
        }
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            geometry_summary="## Boundaries\nRepulsion boundary blocks shadowbeast",
        ))

        assert len(captured_prompts) >= 1
        assert "Repulsion boundary blocks shadowbeast" in captured_prompts[0]

    def test_game_state_passed_to_dmleft(self, aeliana_session):
        """DMLeft should receive creature stats in its prompt."""
        captured_prompts = []

        async def capturing_dm_llm(sys, usr):
            captured_prompts.append(usr)
            return (
                "**APPROVED** — Yes\n"
                "**MODIFIED ACTION** — none\n"
                "**NEW POSITION** — none\n"
                "**CONDITION** — none\n"
                "**EVENTS** — none\n"
                "**NOTES** — test"
            )

        characters = {"aeliana": aeliana_session}
        roles = {
            "aeliana": RoleSet(dm_left=DMLeft(call_llm=capturing_dm_llm)),
        }
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            game_state_summary="Shadowbeast: resistant to nonmagical B/P/S",
        ))

        assert len(captured_prompts) >= 1
        assert "resistant to nonmagical B/P/S" in captured_prompts[0]

    def test_both_contexts_empty_by_default(self, aeliana_session):
        """Without context, DMLeft still works (stub mode)."""
        characters = {"aeliana": aeliana_session}
        roles = {"aeliana": RoleSet()}
        result = asyncio.run(run_session(characters, roles, num_turns=1))
        assert len(result.turns) == 1


# ---------------------------------------------------------------------------
# Combat time-switching
# ---------------------------------------------------------------------------

def _make_creature_session(char_id="shadowbeast_1", faction="hostile"):
    """Build a minimal hostile creature session for testing."""
    creature = Creature(
        id=char_id, name="Shadowbeast", race="Monstrosity",
        character_type="creature", dexterity=14,
        faction=faction,
    )
    condition = CharacterCondition(
        character_id=char_id,
        character_name="Shadowbeast",
        state=NeurochemicalState(dopamine=0.80, cortisol=0.10),
    )
    return CharacterSession(
        character=creature,
        condition=condition,
        soul="You are a predator of shadow.",
        identity="Shadowbeast. CR ½.",
        initial_scene="You lurk in the darkness.",
    )


def _combat_dm_llm(event=COMBAT_EVENT):
    """Return a DMLeft LLM stub that emits the given event.

    For combat_initiated, also declare an attack so Python's event-ownership
    layer (which ignores LLM-emitted combat_initiated) actually fires the
    event off a real declared attack.
    """
    async def _llm(sys, usr):
        attacks_section = ""
        if event == COMBAT_EVENT:
            attacks_section = (
                "**ATTACKS** — target=aeliana, bonus=+4, damage=1d6\n"
            )
        return (
            "**APPROVED** — Yes\n"
            "**MODIFIED ACTION** — none\n"
            "**NEW POSITION** — none\n"
            "**CONDITION** — none\n"
            f"**EVENTS** — {event}\n"
            f"{attacks_section}"
            "**NOTES** — combat test"
        )
    return _llm


def _no_event_dm_llm():
    """Return a DMLeft LLM stub that emits no events."""
    async def _llm(sys, usr):
        return (
            "**APPROVED** — Yes\n"
            "**MODIFIED ACTION** — none\n"
            "**NEW POSITION** — none\n"
            "**CONDITION** — none\n"
            "**EVENTS** — none\n"
            "**NOTES** — peaceful"
        )
    return _llm


class TestCombatTimeSwitching:
    """Tests for automatic exploration→melee→exploration time switching."""

    def test_combat_initiated_switches_to_melee(self, aeliana_session):
        """combat_initiated event should switch turn_duration to 1."""
        beast = _make_creature_session()
        gt = GameTime(hour=15, minute=0, day=1, season="spring",
                      turn_duration=10, absolute_turn=0)

        characters = {
            "aeliana": aeliana_session,
            "shadowbeast_1": beast,
        }
        # Creature's DMLeft emits combat_initiated
        roles = {
            "aeliana": RoleSet(),
            "shadowbeast_1": RoleSet(
                dm_left=DMLeft(call_llm=_combat_dm_llm()),
            ),
        }
        asyncio.run(run_session(
            characters, roles, num_turns=1,
            game_time=gt, rng=random.Random(42),
        ))
        # After combat_initiated, turn_duration should be melee (1)
        assert gt.turn_duration == MELEE_DURATION

    def test_combat_end_restores_exploration(self, aeliana_session):
        """When hostile exits scene, combat ends and duration reverts."""
        beast = _make_creature_session()
        gt = GameTime(hour=15, minute=0, day=1, season="spring",
                      turn_duration=10, absolute_turn=0)

        characters = {
            "aeliana": aeliana_session,
            "shadowbeast_1": beast,
        }

        call_count = {"n": 0}

        async def turn1_combat_turn2_exit(sys, usr):
            call_count["n"] += 1
            if call_count["n"] <= 2:
                # Turn 1: both characters, beast attacks
                if "shadowbeast" in usr.lower() or "Shadowbeast" in usr:
                    return (
                        "**APPROVED** — Yes\n"
                        "**MODIFIED ACTION** — none\n"
                        "**NEW POSITION** — none\n"
                        "**CONDITION** — none\n"
                        f"**EVENTS** — {COMBAT_EVENT}\n"
                        "**NOTES** — beast attacks"
                    )
            if call_count["n"] <= 4:
                # Turn 2: beast exits
                if "shadowbeast" in usr.lower() or "Shadowbeast" in usr:
                    return (
                        "**APPROVED** — Yes\n"
                        "**MODIFIED ACTION** — none\n"
                        "**NEW POSITION** — none\n"
                        "**CONDITION** — none\n"
                        f"**EVENTS** — {EXIT_EVENT}\n"
                        "**NOTES** — beast flees"
                    )
            return (
                "**APPROVED** — Yes\n"
                "**MODIFIED ACTION** — none\n"
                "**NEW POSITION** — none\n"
                "**CONDITION** — none\n"
                "**EVENTS** — none\n"
                "**NOTES** — peaceful"
            )

        roles = {
            "aeliana": RoleSet(
                dm_left=DMLeft(call_llm=turn1_combat_turn2_exit),
            ),
            "shadowbeast_1": RoleSet(
                dm_left=DMLeft(call_llm=turn1_combat_turn2_exit),
            ),
        }
        result = asyncio.run(run_session(
            characters, roles, num_turns=3,
            game_time=gt, rng=random.Random(42),
        ))
        # After beast exits, combat should end and duration should revert
        assert gt.turn_duration == 10

    def test_exits_scene_removes_from_initiative(self, aeliana_session):
        """A character that exits_scene should not act in later turns."""
        beast = _make_creature_session()
        gt = GameTime(hour=15, minute=0, day=1, season="spring",
                      turn_duration=1, absolute_turn=0)

        characters = {
            "aeliana": aeliana_session,
            "shadowbeast_1": beast,
        }
        # Beast exits on turn 1
        roles = {
            "aeliana": RoleSet(),
            "shadowbeast_1": RoleSet(
                dm_left=DMLeft(call_llm=_combat_dm_llm(EXIT_EVENT)),
            ),
        }
        result = asyncio.run(run_session(
            characters, roles, num_turns=2,
            game_time=gt, rng=random.Random(42),
        ))
        # Turn 2 should only have aeliana
        turn2_ids = [cr.character_id for cr in result.turns[1].character_results]
        assert "aeliana" in turn2_ids
        assert "shadowbeast_1" not in turn2_ids

    def test_no_combat_without_game_time(self, aeliana_session):
        """Without game_time, combat_initiated event is ignored for timing."""
        beast = _make_creature_session()

        characters = {
            "aeliana": aeliana_session,
            "shadowbeast_1": beast,
        }
        roles = {
            "aeliana": RoleSet(),
            "shadowbeast_1": RoleSet(
                dm_left=DMLeft(call_llm=_combat_dm_llm()),
            ),
        }
        # Should not crash — combat events without game_time are no-ops
        result = asyncio.run(run_session(
            characters, roles, num_turns=1,
            rng=random.Random(42),
        ))
        assert len(result.turns) == 1

    def test_combat_checkpoints_use_melee_intervals(self, aeliana_session, tmp_path):
        """After combat starts, checkpoints should be 1 minute apart."""
        beast = _make_creature_session()
        gt = GameTime(hour=15, minute=0, day=1, season="spring",
                      turn_duration=10, absolute_turn=0)

        characters = {
            "aeliana": aeliana_session,
            "shadowbeast_1": beast,
        }
        # Beast attacks turn 1, combat continues
        roles = {
            "aeliana": RoleSet(),
            "shadowbeast_1": RoleSet(
                dm_left=DMLeft(call_llm=_combat_dm_llm()),
            ),
        }
        asyncio.run(run_session(
            characters, roles, num_turns=3,
            game_time=gt, checkpoint_dir=tmp_path,
            rng=random.Random(42),
        ))
        files = sorted(tmp_path.glob("day*.json"))
        names = [f.name for f in files]
        # The turn during which combat begins still ticks at exploration
        # cadence; the swap to melee is deferred until after that turn's
        # advance. So:
        #   turn1 snapshot at 15:00 (pre-advance)
        #   turn1 advance uses 10 min → 15:10
        #   turn2 snapshot at 15:10 (combat ongoing → next advance uses 1 min)
        #   turn2 advance uses 1 min → 15:11
        #   turn3 snapshot at 15:11
        assert names[0] == "day1_15h00m.json"
        assert names[1] == "day1_15h10m.json"
        assert names[2] == "day1_15h11m.json"

    def test_faction_defaults(self):
        """Characters default to appropriate factions."""
        pc = PlayerCharacter(
            id="test", name="Test", race="Human",
            character_type="player",
        )
        assert pc.faction == "neutral"  # base default

        creature = Creature(
            id="beast", name="Beast", race="Monster",
            character_type="creature", faction="hostile",
        )
        assert creature.faction == "hostile"

    def test_empty_scene_breaks_early(self):
        """If all characters exit, session ends early."""
        beast = _make_creature_session()
        pc = PlayerCharacter(
            id="test_pc", name="Test", race="Human",
            character_type="player", dexterity=12, faction="party",
        )
        pc_session = CharacterSession(
            character=pc,
            condition=CharacterCondition(
                character_id="test_pc", character_name="Test",
                state=NeurochemicalState(),
            ),
            soul="", identity="", initial_scene="A field.",
        )
        gt = GameTime(hour=12, minute=0, day=1, season="spring",
                      turn_duration=10, absolute_turn=0)

        characters = {"test_pc": pc_session, "shadowbeast_1": beast}
        # Both exit on turn 1
        roles = {
            "test_pc": RoleSet(
                dm_left=DMLeft(call_llm=_combat_dm_llm(EXIT_EVENT)),
            ),
            "shadowbeast_1": RoleSet(
                dm_left=DMLeft(call_llm=_combat_dm_llm(EXIT_EVENT)),
            ),
        }
        result = asyncio.run(run_session(
            characters, roles, num_turns=5,
            game_time=gt, rng=random.Random(42),
        ))
        # Should stop after turn 1 since no characters remain
        assert len(result.turns) == 1


class TestDMLeftCombatPrompt:
    """Verify DMLeft system prompt includes combat event guidance."""

    def test_prompt_mentions_combat_initiated(self):
        dm = DMLeft()
        prompt = dm.build_system_prompt()
        assert "combat_initiated" in prompt

    def test_prompt_mentions_exits_scene(self):
        dm = DMLeft()
        prompt = dm.build_system_prompt()
        assert "exits_scene" in prompt


class TestSpellSessionIntegration:
    def _make_spellcaster(self) -> CharacterSession:
        caster = PlayerCharacter(
            id="tobin",
            name="Tobin",
            race="Half-Elf",
            character_type="player",
            character_class="Cleric (Life Domain)",
            level=3,
            wisdom=16,
            hp=24,
            current_hp=24,
            dexterity=10,
        )
        caster.spellcasting = SpellcastingProfile(
            ability="WIS",
            save_dc=13,
            attack_bonus=5,
            cantrips=[Spell(name="Guidance", level=0)],
            prepared=[Spell(name="Healing Word", level=1)],
            known=[],
            spell_slots_max={1: 4},
            spell_slots_used={1: 0},
        )
        return CharacterSession(
            character=caster,
            condition=CharacterCondition(
                character_id="tobin",
                character_name="Tobin",
                state=NeurochemicalState(),
            ),
            soul="",
            identity="",
            initial_scene="At the chapel.",
        )

    def _make_ally(self) -> CharacterSession:
        ally = PlayerCharacter(
            id="brenna",
            name="Brenna",
            race="Human",
            character_type="player",
            character_class="Fighter",
            level=3,
            hp=28,
            current_hp=8,
            dexterity=8,
        )
        return CharacterSession(
            character=ally,
            condition=CharacterCondition(
                character_id="brenna",
                character_name="Brenna",
                state=NeurochemicalState(),
            ),
            soul="",
            identity="",
            initial_scene="At the chapel.",
        )

    def test_run_session_healing_word_uses_slot_and_heals_target(self):
        tobin = self._make_spellcaster()
        brenna = self._make_ally()

        async def cast_heal_llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — Cast Healing Word on Brenna.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — brenna"
            )

        roles = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=cast_heal_llm)),
            "brenna": RoleSet(),
        }
        characters = {"tobin": tobin, "brenna": brenna}

        result = asyncio.run(run_session(characters, roles, num_turns=1, rng=random.Random(42)))

        assert len(result.turns) == 1
        assert brenna.character.current_hp > 8
        assert tobin.character.spellcasting.spell_slots_used[1] == 1
        tobin_cr = next(cr for cr in result.turns[0].character_results if cr.character_id == "tobin")
        assert tobin_cr.adjudication.approved
        assert "Spell resolved in Python" in tobin_cr.adjudication.notes

    def test_run_session_rejects_unknown_spell(self):
        tobin = self._make_spellcaster()
        brenna = self._make_ally()

        async def cast_unknown_llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — Cast Wish on Brenna.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — brenna"
            )

        roles = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=cast_unknown_llm)),
            "brenna": RoleSet(),
        }
        characters = {"tobin": tobin, "brenna": brenna}

        result = asyncio.run(run_session(characters, roles, num_turns=1, rng=random.Random(7)))

        tobin_cr = next(cr for cr in result.turns[0].character_results if cr.character_id == "tobin")
        assert not tobin_cr.adjudication.approved
        assert "spell" in tobin_cr.adjudication.notes.lower() or "unsupported" in tobin_cr.adjudication.notes.lower()
        assert tobin.character.spellcasting.spell_slots_used[1] == 0

    def test_run_session_ticks_spell_effects_each_turn(self, monkeypatch):
        tobin = self._make_spellcaster()
        brenna = self._make_ally()

        async def cast_heal_llm(_sys: str, _usr: str) -> str:
            return (
                "**INTENT** — Cast Healing Word on Brenna.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — brenna"
            )

        calls: list[int] = []

        original_tick = SpellResolver.tick_effects

        def _spy_tick(self, runtime, *, rounds=1):
            calls.append(rounds)
            return original_tick(self, runtime, rounds=rounds)

        monkeypatch.setattr(SpellResolver, "tick_effects", _spy_tick)

        roles = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=cast_heal_llm)),
            "brenna": RoleSet(),
        }
        characters = {"tobin": tobin, "brenna": brenna}

        asyncio.run(run_session(characters, roles, num_turns=2, rng=random.Random(11)))

        assert calls == [1, 1]

    def test_run_session_reports_concentration_replacement(self):
        tobin = self._make_spellcaster()
        brenna = self._make_ally()
        tobin.character.spellcasting.prepared = [
            Spell(name="Healing Word", level=1),
            Spell(name="Bless", level=1),
        ]

        turn_counter = {"n": 0}

        async def cast_concentration_chain_llm(_sys: str, _usr: str) -> str:
            turn_counter["n"] += 1
            if turn_counter["n"] == 1:
                return (
                    "**INTENT** — Cast Guidance on Tobin.\n"
                    "**MOVEMENT** — none\n"
                    "**TARGET** — tobin"
                )
            return (
                "**INTENT** — Cast Bless on Brenna.\n"
                "**MOVEMENT** — none\n"
                "**TARGET** — brenna"
            )

        roles = {
            "tobin": RoleSet(player_left=PlayerLeft(call_llm=cast_concentration_chain_llm)),
            "brenna": RoleSet(),
        }
        characters = {"tobin": tobin, "brenna": brenna}

        result = asyncio.run(run_session(characters, roles, num_turns=2, rng=random.Random(13)))

        tobin_turns = [
            cr
            for tr in result.turns
            for cr in tr.character_results
            if cr.character_id == "tobin"
        ]
        assert len(tobin_turns) == 2
        assert "ended effect" in tobin_turns[1].adjudication.notes.lower()
        assert "guidance" in tobin_turns[1].adjudication.notes.lower()

    def test_vicious_mockery_disadvantage_helper_consumes_once(self):
        runtime = SpellRuntimeState(
            active_effects=[
                ActiveSpellEffect(
                    spell_name="Vicious Mockery Disadvantage",
                    caster_id="tobin",
                    target_ids=["shadowbeast_1"],
                    remaining_rounds=10,
                    concentration=False,
                )
            ]
        )

        assert _has_vicious_mockery_disadvantage(runtime, "shadowbeast_1")
        assert _consume_vicious_mockery_disadvantage(runtime, "shadowbeast_1")
        assert not _has_vicious_mockery_disadvantage(runtime, "shadowbeast_1")


class TestForestLOSEnforcement:
    """Verify that FOREST→FOREST visibility (30 ft) blocks attacks beyond that range."""

    FEY_GLADE_GEO = Path(__file__).parent.parent / "scenario/places/mistwood_hills/fey_glade/GEOMETRY.md"

    @pytest.fixture
    def geo(self):
        from models.geometry_loader import load_geometry
        return load_geometry(self.FEY_GLADE_GEO)

    @pytest.fixture
    def attacker(self, aeliana_char, aeliana_condition):
        return CharacterSession(
            character=aeliana_char,
            condition=aeliana_condition,
            soul="",
            identity="Longbow +5 to hit, 1d8 damage.",
            initial_scene="",
        )

    @pytest.fixture
    def target(self):
        beast = Creature(
            id="shadowbeast_1", name="Shadowbeast", race="Monstrosity",
            character_type="creature", dexterity=14, faction="hostile",
        )
        beast.current_hp = 8
        cond = CharacterCondition(
            character_id="shadowbeast_1", character_name="Shadowbeast",
            state=NeurochemicalState(),
        )
        return CharacterSession(
            character=beast, condition=cond,
            soul="", identity="", initial_scene="",
        )

    def test_forest_attack_blocked_beyond_30ft(self, geo, attacker, target):
        """Attack from FOREST at 134 ft to another FOREST position must be blocked."""
        # Aeliana's actual position from the run that fired through LOS
        attacker_pos = (229.0, 98.3, "FOREST")
        # Beast's position that same turn (outside boundary, in FOREST)
        target_pos = (110.0, 160.8, "FOREST")

        characters = {"aeliana": attacker, "shadowbeast_1": target}
        current_positions = {"aeliana": attacker_pos, "shadowbeast_1": target_pos}

        attacks = [{"target": "shadowbeast_1", "hit_bonus": 5, "damage_expr": "1d8"}]
        hp_damage, log = _resolve_attacks(
            attacks,
            character_id="aeliana",
            attacker_pos=attacker_pos,
            current_positions=current_positions,
            characters=characters,
            max_range=150.0,  # longbow range — should NOT be the limiting factor
            scene_geometry=geo,
        )

        assert hp_damage == {}, f"Attack should be blocked by LOS, got: {log}"
        assert any("no line of sight" in line for line in log), f"Expected LOS block in log: {log}"

    def test_forest_attack_allowed_within_30ft(self, geo, attacker, target):
        """Attack from FOREST within 30 ft to another FOREST position is allowed."""
        # Place both in deep FOREST, 20 ft apart
        attacker_pos = (50.0, 100.0, "FOREST")
        target_pos = (65.0, 110.0, "FOREST")  # ~18 ft

        characters = {"aeliana": attacker, "shadowbeast_1": target}
        current_positions = {"aeliana": attacker_pos, "shadowbeast_1": target_pos}

        attacks = [{"target": "shadowbeast_1", "hit_bonus": 99, "damage_expr": "1d8"}]
        hp_damage, log = _resolve_attacks(
            attacks,
            character_id="aeliana",
            attacker_pos=attacker_pos,
            current_positions=current_positions,
            characters=characters,
            max_range=150.0,
            scene_geometry=geo,
        )

        # With +99 to hit it always hits — damage should be applied
        assert "shadowbeast_1" in hp_damage, f"Attack within 30ft should land: {log}"


class TestResolveTeleportDestination:
    """Teleport can reach any named zone/landmark in the scene and lands inside it."""

    ECHO_GEO = Path(__file__).parent.parent / "scenario/places/obelisk_reach/echoing_caverns/GEOMETRY.md"

    @pytest.fixture
    def geo(self):
        from models.geometry_loader import load_geometry
        return load_geometry(self.ECHO_GEO)

    def test_named_zone_resolves_to_point_inside_that_zone(self, geo):
        from models.space_time import Position

        dest = _resolve_teleport_destination("I cast Teleport to the echo chamber", geo)
        assert dest is not None
        x, y, label = dest
        assert label == "ECHO CHAMBER"
        assert geo.zone_at(Position(x, y)) == "Echo Chamber"

    def test_distinct_zone_name_resolves_independently(self, geo):
        from models.space_time import Position

        dest = _resolve_teleport_destination("Teleport to the secret chamber", geo)
        assert dest is not None
        x, y, label = dest
        assert label == "SECRET CHAMBER"
        assert geo.zone_at(Position(x, y)) == "Secret Chamber"

    def test_vague_intent_returns_none(self, geo):
        assert _resolve_teleport_destination("Teleport somewhere vague", geo) is None

    def test_no_geometry_returns_none(self):
        assert _resolve_teleport_destination("Teleport to the echo chamber", None) is None

    def test_exact_coordinate_destination(self, geo):
        from models.space_time import Position

        dest = _resolve_teleport_destination(
            "I cast Teleport to [190, 162]", geo
        )
        assert dest is not None
        x, y, label = dest
        assert (x, y) == (190.0, 162.0)
        assert label == (geo.zone_at(Position(x, y)) or "").upper()

    def test_named_item_feature_resolves_to_its_position(self, geo):
        from models.contents_loader import load_zone_contents_with_geometry
        from models.space_time import Position

        base = Path(__file__).parent.parent / "scenario/places/obelisk_reach/echoing_caverns"
        items = load_zone_contents_with_geometry(
            base / "zones", base / "GEOMETRY.md", scene_geometry=geo
        )
        dest = _resolve_teleport_destination(
            "I cast a Teleport spell to move to the trigger glyphs", geo, items
        )
        assert dest is not None
        x, y, label = dest
        assert label == "ECHO CHAMBER"
        assert geo.zone_at(Position(x, y)) == "Echo Chamber"

    def test_named_driftmoor_venue_resolves_to_authored_door(self):
        from models.geometry_loader import load_geometry
        town = load_geometry(
            Path(__file__).parent.parent
            / "scenario/places/driftmoor/GEOMETRY.md"
        )
        for spelling in ("Dustcloak's Curios", "Duskcloak's Curios"):
            assert _resolve_teleport_destination(
                f"I cast Teleport spell to {spelling}", town
            ) == (251.5, 641.5, "DUSTCLOAKS_CURIOS")

    def test_named_venue_arrival_fact_forbids_interior_narration(self):
        from models.geometry_loader import load_geometry
        town = load_geometry(
            Path(__file__).parent.parent
            / "scenario/places/driftmoor/GEOMETRY.md"
        )
        fact = _teleport_venue_arrival_fact(
            "gilthaness", "I teleport to Duskcloak's curios", town
        )
        assert fact is not None
        assert "materialized outside dustcloaks curios" in fact.lower()
        assert "exterior doorway" in fact.lower()
        assert "did not enter" in fact.lower()


class TestDebugTravel:
    def test_explicit_goto_resolves_authored_places_and_subplaces(self):
        assert _resolve_debug_travel_place("/goto graveyard") == (
            "places/driftmoor/graveyard"
        )
        assert _resolve_debug_travel_place("/goto cemetary") == (
            "places/driftmoor/graveyard"
        )
        assert _resolve_debug_travel_place("/goto tower") == (
            "places/driftmoor/watchtower"
        )
        assert _resolve_debug_travel_place("/goto duskcloaks") == (
            "places/driftmoor/dustcloaks_curios"
        )
        assert _resolve_debug_travel_place("/goto living loft") == (
            "places/driftmoor/dustcloaks_curios/living_loft"
        )
        assert _resolve_debug_travel_place("/goto storage room") == (
            "places/driftmoor/broken_lantern/storage_room"
        )

    def test_goto_is_explicit_and_fails_closed(self):
        assert _resolve_debug_travel_place("go to graveyard") == ""
        assert _resolve_debug_travel_place("/goto nowhere authored") == ""
        # Several buildings have an upstairs; debug travel must not guess.
        assert _resolve_debug_travel_place("/goto upstairs") == ""




class TestWhereQuestion:
    """LATN answers "where is <venue>?" from geometry, no DM/LLM."""

    def test_compass_label_conventions(self):
        # +y is north, +x is east (map orientation).
        from engine.session import _compass_label
        assert _compass_label(0, 1) == "north"
        assert _compass_label(1, 0) == "east"
        assert _compass_label(0, -1) == "south"
        assert _compass_label(-1, 0) == "west"
        assert _compass_label(1, 1) == "northeast"
        assert _compass_label(-1, -1) == "southwest"

    def test_town_perception_uses_current_los_not_only_visited_zones(self):
        from engine.session import _visible_query_points
        from models.geometry_loader import load_geometry

        town = load_geometry(
            Path(__file__).parent.parent
            / "scenario/places/driftmoor/GEOMETRY.md"
        )
        records = _visible_query_points(
            town,
            (430.5, 674.0),
            "GRAVEYARD",
            {"GRAVEYARD"},
        )
        visible_keys = {key for keys, _label, _distance in records for key in keys}
        assert "venue:dustcloaks_curios" in visible_keys

    def test_where_is_venue_reports_bearing_and_distance(self):
        from engine.session import (
            _answer_where_question, _driftmoor_child_venues,
        )
        from engine.md_loader import configure_from_md
        cfg = configure_from_md(Path("scenes/driftmoor.md"))
        sg = cfg.scene_geometry
        venues = _driftmoor_child_venues(getattr(sg, "place_path", "") or "")
        ans = _answer_where_question(
            "where is the tavern", characters=cfg.characters, actor_zone="",
            scene_geometry=sg, venues=venues, player_xy=(450.0, 200.0))
        assert ans is not None
        assert "Broken Lantern" in ans and "ft away" in ans
        # north of the player (tavern door y=284 > player y=200).
        assert "north" in ans

    def test_where_question_declines_non_where(self):
        from engine.session import (
            _answer_where_question, _driftmoor_child_venues,
        )
        from engine.md_loader import configure_from_md
        cfg = configure_from_md(Path("scenes/driftmoor.md"))
        sg = cfg.scene_geometry
        venues = _driftmoor_child_venues(getattr(sg, "place_path", "") or "")
        # A command, not a where-question -> None (routes to the action path).
        assert _answer_where_question(
            "enter the tavern", characters=cfg.characters, actor_zone="",
            scene_geometry=sg, venues=venues, player_xy=(900.0, 400.0)) is None

    def test_where_is_landmark_reports_bearing_and_distance(self):
        from engine.session import _answer_where_question, _driftmoor_child_venues
        from engine.md_loader import configure_from_md
        cfg = configure_from_md(Path("scenes/driftmoor.md"))
        sg = cfg.scene_geometry
        ans = _answer_where_question(
            "where is a well?", characters=cfg.characters, actor_zone="TOWN_COMMON",
            scene_geometry=sg,
            venues=_driftmoor_child_venues(sg.place_path),
            player_xy=(406.0, 341.0),
        )
        assert ans is not None and "Well" in ans and "ft away" in ans

    def test_is_there_venue_in_town_uses_authored_places(self):
        from engine.session import (
            _answer_venue_existence_question, _driftmoor_child_venues,
        )
        from engine.md_loader import configure_from_md
        cfg = configure_from_md(Path("scenes/driftmoor.md"))
        sg = cfg.scene_geometry
        ans = _answer_venue_existence_question(
            "Is there a bakery in town?", characters=cfg.characters,
            actor_zone="TOWN_COMMON", scene_geometry=sg,
            venues=_driftmoor_child_venues(sg.place_path),
        )
        assert ans == "Yes. There is a Bakery in town."


class TestSelfQuestion:
    """LATN answers first-person questions about the speaker, no DM/LLM."""

    def _player(self):
        from engine.md_loader import configure_from_md
        cfg = configure_from_md(Path("scenes/driftmoor.md"))
        pid = next(c for c, cs in cfg.characters.items()
                   if getattr(getattr(cs, "character", None), "character_type", "") == "player")
        return cfg, cfg.characters[pid]

    def test_basic_identity_location_and_time_questions(self):
        from engine.session import _answer_basic_state_question
        from models.space_time import GameTime
        cfg, cs = self._player()
        common = dict(
            cs=cs, actor_zone="TOWN_COMMON",
            scene_geometry=cfg.scene_geometry,
            game_time=GameTime(19, 20, 1, "spring", 10, 2),
            characters=cfg.characters,
        )
        identity = _answer_basic_state_question("who am I?", **common)
        assert identity is not None and cs.character.name in identity
        assert "Town Common" in _answer_basic_state_question("where am I?", **common)
        clock = _answer_basic_state_question("what time is it?", **common)
        assert clock == "It is 19:20 on day 1 (dusk, spring)."

    def test_time_question_without_clock_is_still_engine_owned(self):
        from engine.session import _answer_basic_state_question
        cfg, cs = self._player()
        ans = _answer_basic_state_question(
            "what is the time?", cs=cs, actor_zone="TOWN_COMMON",
            scene_geometry=cfg.scene_geometry, game_time=None,
            characters=cfg.characters,
        )
        assert ans == "The game clock is not configured for this scene."

    def test_unknown_person_question_is_engine_owned(self):
        from engine.session import _answer_basic_state_question
        cfg, cs = self._player()
        ans = _answer_basic_state_question(
            "who is Elyssa?", cs=cs, actor_zone="TOWN_COMMON",
            scene_geometry=cfg.scene_geometry, game_time=cfg.game_time,
            characters=cfg.characters,
        )
        assert ans == "Your character does not yet know who Elyssa is."

    def test_social_queries_answer_without_consuming_an_action_turn(self):
        from types import SimpleNamespace as NS
        from engine.session import _answer_basic_state_question
        from models.character import PlayerCharacter

        cfg, cs = self._player()
        arlan_char = PlayerCharacter(
            id="arlan", name="Arlan Quickstep", race="Human",
            character_type="npc", character_class="Commoner")
        arlan_char.role = "barber"
        arlan = NS(character=arlan_char, scene_handle="Arlan")
        chars = {cs.character.id: cs, "arlan": arlan}
        common = dict(
            cs=cs, actor_zone="SHOP", scene_geometry=None,
            game_time=cfg.game_time, characters=chars,
            character_id=cs.character.id,
            current_positions={
                cs.character.id: (0.0, 0.0, "SHOP"),
                "arlan": (3.0, 4.0, "SHOP"),
            },
            active_characters={cs.character.id, "arlan"},
        )
        assert _answer_basic_state_question("who is here?", **common) == (
            "You can see:\n- Arlan (~0 ft away)")
        assert _answer_basic_state_question("who can I see?", **common) == (
            "You can see:\n- Arlan (~0 ft away)")
        assert _answer_basic_state_question("is Arlan a barber?", **common) == (
            "Yes. Arlan Quickstep is a barber.")
        assert _answer_basic_state_question("what is Arlan?", **common) == (
            "Arlan Quickstep is a barber.")
        assert _answer_basic_state_question("do I know Arlan?", **common) == (
            "Yes. Your character knows Arlan Quickstep.")
        assert cs.known_people == {"arlan": "Arlan Quickstep"}
        assert _answer_basic_state_question("who do I know?", **common) == (
            "Your character knows:\n- Arlan Quickstep")

        # Acquaintances remain known after their scene is unloaded.
        outside = dict(common, characters={cs.character.id: cs},
                       current_positions={cs.character.id: (0.0, 0.0, "STREET")},
                       active_characters={cs.character.id})
        assert _answer_basic_state_question("who do I know?", **outside) == (
            "Your character knows:\n- Arlan Quickstep")
        assert _answer_basic_state_question("do I know Arlan?", **outside) == (
            "Yes. Your character knows Arlan Quickstep.")

    def test_catalog_grounded_get_question_is_not_inventory(self):
        from engine.session import _answer_self_question
        from engine.latn_integration import resolve_query
        from models.thing import Thing
        from models.shop_catalog import ShopCatalog

        cfg, cs = self._player()
        entries = ShopCatalog([
            Thing(id="shave", name="Shave", price="2 sp", vendor_id="arlan"),
        ]).entries_for("arlan")
        inventory = _answer_self_question(
            "can I get a shave?", cs=cs, characters=cfg.characters,
            actor_zone="SHOP", scene_geometry=cfg.scene_geometry,
            items=cfg.items, catalog=entries,
        )
        assert inventory is None
        assert resolve_query(
            "can I get a shave?", cfg.items, cfg.characters, "SHOP",
            entries, cfg.scene_geometry,
        ) == "Yes — Shave is for sale at 2 sp."

    def test_what_is_named_place_reads_authoritative_place_record(self):
        from engine.session import _answer_place_definition_question
        cfg, _ = self._player()
        ans = _answer_place_definition_question(
            "what is the salt and iron?", characters=cfg.characters,
            actor_zone="TOWN_COMMON", scene_geometry=cfg.scene_geometry,
            player_xy=(406.0, 341.0), visited_zones={"TOWN_COMMON"})
        assert ans is not None
        assert "Salt & Iron Mercantile is a mercantile" in ans
        assert "timber reinforced with iron bands" in ans

    def test_generic_place_definition_grounds_only_visible_venues(self):
        from engine.session import _answer_place_definition_question
        cfg, _ = self._player()
        ans = _answer_place_definition_question(
            "what is the cottage?", characters=cfg.characters,
            actor_zone="TOWN_COMMON", scene_geometry=cfg.scene_geometry,
            player_xy=(406.0, 341.0), visited_zones={"TOWN_COMMON"},
        )
        assert ans is not None
        assert ans.startswith("Elyssa Moonglow's Cottage is a cottage.")
        assert "Weaver" not in ans

    def test_wealth_question_reports_purse(self):
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        ans = _answer_self_question(
            "how much gold do I have", cs=cs, characters=cfg.characters,
            actor_zone="", scene_geometry=cfg.scene_geometry, items=cfg.items)
        assert ans is not None and "purse" in ans.lower()
        # gilthaness carries 5000 gp (500000 cp).
        assert "5000 gp" in ans

    def test_possessions_question_lists_carry(self):
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        ans = _answer_self_question(
            "what am I carrying", cs=cs, characters=cfg.characters,
            actor_zone="", scene_geometry=cfg.scene_geometry, items=cfg.items)
        assert ans is not None and ans.startswith("You are carrying:")

    def test_seeing_question_is_not_misclassified_as_inventory(self):
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        ans = _answer_self_question(
            "what do I see?", cs=cs, characters=cfg.characters,
            actor_zone="", scene_geometry=cfg.scene_geometry, items=cfg.items)
        assert ans is None

    def test_seeing_question_is_answered_from_external_perception(self):
        from engine.session import _answer_perception_question
        cfg, cs = self._player()
        context = _build_context(
            cs, turn=1, scene_history="", scene_geometry=cfg.scene_geometry,
            current_positions={cs.character.id: (406.0, 341.0, "TOWN_COMMON")},
            active_characters={cs.character.id}, characters=cfg.characters,
            visited_zones={cs.character.id: {"TOWN_COMMON"}}, items=cfg.items,
        )
        ans = _answer_perception_question(
            "what do I see?", context=context, characters=cfg.characters,
            actor_zone="TOWN_COMMON", scene_geometry=cfg.scene_geometry,
            items=cfg.items, player_xy=(406.0, 341.0),
            visited_zones={"TOWN_COMMON"},
        )
        assert ans is not None
        assert "nearby places and landmarks" in ans
        assert "purse" not in ans.lower()

    def test_modal_seeing_question_is_answered_from_external_perception(self):
        from engine.session import _answer_basic_state_question, _answer_perception_question
        cfg, cs = self._player()
        position = (406.0, 341.0, "TOWN_COMMON")
        assert _answer_basic_state_question(
            "what can I see?", cs=cs, actor_zone="TOWN_COMMON",
            scene_geometry=cfg.scene_geometry, game_time=cfg.game_time,
            characters=cfg.characters, character_id=cs.character.id,
            current_positions={cs.character.id: position},
            active_characters={cs.character.id},
        ) is None
        context = _build_context(
            cs, turn=1, scene_history="", scene_geometry=cfg.scene_geometry,
            current_positions={cs.character.id: position},
            active_characters={cs.character.id}, characters=cfg.characters,
            visited_zones={cs.character.id: {"TOWN_COMMON"}}, items=cfg.items,
        )
        ans = _answer_perception_question(
            "what can I see?", context=context, characters=cfg.characters,
            actor_zone="TOWN_COMMON", scene_geometry=cfg.scene_geometry,
            items=cfg.items, player_xy=position[:2],
            visited_zones={"TOWN_COMMON"},
        )
        assert ans is not None
        assert "nearby places and landmarks" in ans
        assert "is a person" not in ans.lower()

    def test_can_i_see_named_place_answers_from_visible_pois(self):
        from engine.session import _answer_perception_question
        cfg, cs = self._player()
        context = RoleContext(
            character_id=cs.character.id, turn=1, condition_text="",
            scene_context=(
                "## Where you are and where you can go\n"
                "- arlan_barber: x=450, y=341 (~44 ft away)\n"
                "- town_well: x=410, y=340 (~4 ft away)\n"
            ),
            soul="", identity="", perception="",
        )
        ans = _answer_perception_question(
            "can I see a barber shop?", context=context,
            characters=cfg.characters, actor_zone="TOWN_COMMON",
            scene_geometry=cfg.scene_geometry, items=cfg.items,
            player_xy=(406.0, 341.0), visited_zones={"TOWN_COMMON"},
        )
        assert ans is not None and ans.startswith("Yes. You can see Barber (")

    def test_is_there_named_landmark_nearby_uses_visible_pois(self):
        from engine.session import _answer_perception_question
        cfg, cs = self._player()
        context = RoleContext(
            character_id=cs.character.id, turn=1, condition_text="",
            scene_context=(
                "## Where you are and where you can go\n"
                "- town_well: x=410, y=340 (~4 ft away)\n"
            ),
            soul="", identity="", perception="",
        )
        ans = _answer_perception_question(
            "Is there a well nearby?", context=context,
            characters=cfg.characters, actor_zone="TOWN_COMMON",
            scene_geometry=cfg.scene_geometry, items=cfg.items,
            player_xy=(406.0, 341.0), visited_zones={"TOWN_COMMON"},
        )
        assert ans == "Yes. You can see Well (~85 ft away)."

    def test_have_and_own_questions_still_list_possessions(self):
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        for question in ("what do I have?", "what do I own?"):
            ans = _answer_self_question(
                question, cs=cs, characters=cfg.characters,
                actor_zone="", scene_geometry=cfg.scene_geometry, items=cfg.items)
            assert ans is not None and ans.startswith("You are carrying:")

    def test_sell_question_is_about_own_goods(self):
        # "what can I sell" is about the speaker's inventory, not the shop.
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        ans = _answer_self_question(
            "what can I sell", cs=cs, characters=cfg.characters,
            actor_zone="", scene_geometry=cfg.scene_geometry, items=cfg.items)
        assert ans is not None and ans.startswith("You are carrying:")

    def test_merchant_sell_me_question_defers_to_catalog(self):
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        assert _answer_self_question(
            "what can you sell me", cs=cs, characters=cfg.characters,
            actor_zone="", scene_geometry=cfg.scene_geometry,
            items=cfg.items) is None

    def test_purchase_question_defers_to_catalog(self):
        # "what can I buy" is about the shop -> self-answer declines (None).
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        assert _answer_self_question(
            "what can I buy", cs=cs, characters=cfg.characters,
            actor_zone="", scene_geometry=cfg.scene_geometry, items=cfg.items) is None

    def test_third_person_question_is_not_self(self):
        from engine.session import _answer_self_question
        cfg, cs = self._player()
        assert _answer_self_question(
            "what do you have for sale", cs=cs, characters=cfg.characters,
            actor_zone="", scene_geometry=cfg.scene_geometry, items=cfg.items) is None


class TestIntentDetectorsUseLATN:
    """The attack/spell/search intent gates ground via LATN, not regex."""

    def test_intent_is_attack(self):
        from engine.session import _intent_is_attack
        assert _intent_is_attack("attack the goblin")
        assert _intent_is_attack("loose an arrow at the wolf")  # regex missed
        assert not _intent_is_attack("I walk north")

    def test_intent_is_spell(self):
        from engine.session import _intent_is_spell
        assert _intent_is_spell("cast fireball")
        assert _intent_is_spell("channel divine energy")        # regex missed
        assert not _intent_is_spell("I move to the door")

    def test_generic_spell_command_lists_supported_spells(self):
        from engine.session import _spell_help
        from types import SimpleNamespace
        caster = SimpleNamespace(character=SimpleNamespace(spellcasting=SpellcastingProfile(
            ability="WIS",
            prepared=[Spell(name="Healing Word", level=1)],
            spell_slots_max={1: 4},
            spell_slots_used={1: 1},
        )))
        answer = _spell_help("spell", caster)
        assert "Engine-supported spells" in answer
        assert "Healing Word" in answer
        assert "level 1:" in answer

    def test_is_search_like_intent(self):
        from engine.session import _is_search_like_intent
        assert _is_search_like_intent("search the room")
        assert _is_search_like_intent("look around")
        assert not _is_search_like_intent("attack the beast")


def test_ambiguous_seat_publishes_the_engine_question(aeliana_session):
    from engine.md_loader import configure_from_place_path

    cfg = configure_from_place_path("places/driftmoor/rusty_razor")
    cfg.scene_geometry.place_path = ""

    async def sit(_system, _user):
        return "**INTENT** — I sit in the chair.\n**MOVEMENT** — none\n**TARGET** — chair"

    async def silent_narrator(_system, _user):
        return ""

    acted = []
    asyncio.run(run_session(
        {"aeliana": aeliana_session},
        {"aeliana": RoleSet(
            player_left=PlayerLeft(call_llm=sit),
            dm_right=DMRight(call_llm=silent_narrator),
        )},
        num_turns=1,
        scene_geometry=cfg.scene_geometry,
        items=cfg.items,
        initial_positions={"aeliana": (8.0, 6.5, "SHOP")},
        on_character_acted=lambda *_args: acted.append(_args),
    ))
    assert len(acted) == 1
    _, _, positions, result = acted[0]
    assert result.narration.prose == (
        "Ambiguous: Please be more explicit (Barber Chair 1, Barber Chair 2)"
    )
    assert positions["aeliana"] == (8.0, 6.5, "SHOP")
    assert aeliana_session.posture == "standing"


@pytest.mark.parametrize("distance, target_ac, expected", [
    (12, 1, "hits"),
    (12, 99, "misses"),
    (61, 1, "out of throwing range"),
])
def test_throwing_held_stool_at_named_character(
    aeliana_session, fennel_session, distance, target_ac, expected,
):
    from engine.loadout import draw, register_held_weapon
    from engine.md_loader import configure_from_place_path

    stool = configure_from_place_path("places/driftmoor/broken_lantern").items["bar_stool_2"]
    stool.holder = "aeliana"
    aeliana_session.character.inventory.append(stool.id)
    aeliana_session.character.hands = 2
    assert draw(aeliana_session, register_held_weapon(aeliana_session, stool))
    fennel_session.character.name = "Bran"
    fennel_session.character.ac = target_ac
    initial_hp = fennel_session.character.current_hp

    async def throw(_system, _user):
        return "**INTENT** — I throw the bar stool at Bran.\n**MOVEMENT** — none\n**TARGET** — Marda"

    acted = {}

    def capture(cid, _turn, positions, result):
        acted[cid] = (positions.copy(), result)

    asyncio.run(run_session(
        {"aeliana": aeliana_session, "fennel": fennel_session},
        {"aeliana": RoleSet(player_left=PlayerLeft(call_llm=throw)),
         "fennel": RoleSet()},
        num_turns=1, items={stool.id: stool},
        initial_positions={"aeliana": (0.0, 0.0, "ROOM"), "fennel": (distance, 0.0, "ROOM")},
        on_character_acted=capture, rng=random.Random(42),
    ))
    positions, result = acted["aeliana"]
    assert positions["aeliana"] == (0.0, 0.0, "ROOM")
    assert expected in result.narration.prose
    if distance <= 60:
        assert "at Bran" in result.narration.prose
        assert stool.holder is None
        assert stool.position == Position(distance, 0)
        assert stool.id not in aeliana_session.wielded
        assert stool.id not in aeliana_session.character.inventory
        assert (fennel_session.character.current_hp < initial_hp) == (expected == "hits")
    else:
        assert stool.holder == "aeliana"
        assert stool.id in aeliana_session.wielded
        assert fennel_session.character.current_hp == initial_hp


@pytest.mark.parametrize("owner_id", ["aeliana", "fennel"])
def test_only_scene_owner_can_transition_through_meeting_room_gateway(
    aeliana_session, fennel_session, tmp_path, monkeypatch, owner_id,
):
    from engine.md_loader import configure_from_place_path

    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(tmp_path / "world.sqlite3"))
    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    characters = {"aeliana": aeliana_session, "fennel": fennel_session}
    transitions = []
    result = asyncio.run(run_session(
        characters, {"aeliana": RoleSet(), "fennel": RoleSet()},
        num_turns=1, scene_geometry=cfg.scene_geometry, items=cfg.items,
        initial_positions={
            "aeliana": (32.087, 10.724, "MAIN_ROOM"),
            "fennel": (8.0, 26.0, "MEETING_ROOM"),
        },
        scene_owner_id=owner_id,
        character_pronouns={"fennel": "she/her"},
        on_scene_transition=lambda *args: transitions.append(args),
    ))
    if owner_id == "fennel":
        assert len(transitions) == 1
        assert transitions[0][1].scene_geometry.place_path.endswith("/meeting_room")
        assert transitions[0][1].character_pronouns["fennel"] == "she/her"
    else:
        assert transitions == []
        assert set(characters) == {"aeliana", "fennel"}
        assert {cr.character_id for cr in result.turns[0].character_results} == set(characters)


def test_polite_ale_request_reaches_web_shop_confirmation(aeliana_session, monkeypatch):
    from engine import web_transport
    from engine.md_loader import configure_from_place_path

    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    cfg.scene_geometry.place_path = ""
    aeliana_session.player_transport = "web"
    aeliana_session.character.purse_cp = 100
    messages = []
    inputs = iter(("May I have some ale?", "yes"))

    async def send(message):
        messages.append(message)
        assert aeliana_session.character.purse_cp == 100

    async def receive():
        return next(inputs)

    monkeypatch.setattr(web_transport, "for_character", lambda _id: SimpleNamespace(
        send=send, receive=receive,
    ))
    asyncio.run(run_session(
        {"aeliana": aeliana_session, "tess": cfg.characters["tess"]},
        {"aeliana": RoleSet(), "tess": RoleSet()},
        num_turns=1, scene_geometry=cfg.scene_geometry, items=cfg.items,
        initial_positions={"aeliana": (32, 10, "MAIN_ROOM"), "tess": (38, 10, "BAR")},
    ))

    assert len(messages) == 1
    assert "4 cp for the Driftmoor Ale" in messages[0]
    assert aeliana_session.character.purse_cp == 96
    assert any(item.name == "Driftmoor Ale" for item in aeliana_session.pack)


def test_needs_damage_and_fractional_progress_survive_resume(
    aeliana_session, tmp_path, monkeypatch,
):
    from engine.world_db import restore_place_state
    from engine.md_loader import configure_from_place_path

    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(tmp_path / "world.sqlite3"))
    place = "places/driftmoor/broken_lantern"
    cfg = configure_from_place_path(place)
    characters = {"aeliana": aeliana_session}
    roles = {"aeliana": RoleSet()}
    position = {"aeliana": (32, 10, "MAIN_ROOM")}
    aeliana_session.condition.extensions["thirst"] = 1.0
    aeliana_session.character.current_hp = 1
    clock = GameTime(15, 0, 1, "spring", 30, 0)

    def play(turn):
        return asyncio.run(run_session(
            characters, roles, num_turns=1, scene_geometry=cfg.scene_geometry,
            game_time=clock, initial_positions=position,
            checkpoint_dir=tmp_path / "checkpoints", start_turn=turn,
        ))

    play(1)
    assert aeliana_session.character.current_hp == 1
    assert aeliana_session.condition.need_damage_minutes["thirst"] == 30
    aeliana_session.condition.extensions.clear()
    aeliana_session.condition.need_damage_minutes.clear()
    restore_place_state(place, characters=characters)
    assert aeliana_session.condition.extensions["thirst"] == 1
    assert aeliana_session.condition.need_damage_minutes["thirst"] == 30
    aeliana_session.condition.need_damage_minutes.clear()
    load_resume_state(tmp_path / "checkpoints", characters)
    assert aeliana_session.condition.need_damage_minutes["thirst"] == 30

    play(2)
    assert aeliana_session.character.current_hp == 0
    assert not play(3).turns


def test_transport_recovers_unpunctuated_id_like_order():
    from engine.session import _intent_from_transport_text
    from engine.latn_integration import resolve_commerce
    from models.shop_catalog import CatalogEntry

    intent = _intent_from_transport_text(
        character_id="gilthaness", turn=1, text="id like some lamb stew",
    )
    stew = CatalogEntry("stew", "Lamb Stew with bread", 20, 20, "mundane", 0, "martha")
    assert resolve_commerce(intent.intent, {}, {}, "", [stew]) == ("buy", stew)


@pytest.mark.parametrize("target, origin, placed", [
    ("the table", (12.46, 8.66, "MAIN_ROOM"), False),
    ("the table", (12.446, 6.455, "MAIN_ROOM"), True),
    ("Table 1", (12.446, 6.455, "MAIN_ROOM"), True),
])
@pytest.mark.parametrize("in_kit", [True, False])
def test_drop_backpack_resolves_table_before_releasing_it(aeliana_session, target, origin, placed, in_kit):
    from engine.md_loader import configure_from_place_path
    from models.thing import HOLDABLE, Thing

    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    cfg.scene_geometry.place_path = ""
    backpack = Thing(id="backpack", label="Backpack", holder="aeliana",
                     pickable=True, affordances={HOLDABLE}, zone="MAIN_ROOM")
    if in_kit:
        aeliana_session.pack = [backpack]
    else:
        cfg.items[backpack.id] = backpack
    aeliana_session.character.inventory = [backpack.id]
    table = cfg.items["table_1"].position

    async def drop(_system, _user):
        return f"**INTENT** — I drop my backpack on {target}.\n**MOVEMENT** — none\n**TARGET** — Table 1"

    result = asyncio.run(run_session(
        {"aeliana": aeliana_session},
        {"aeliana": RoleSet(player_left=PlayerLeft(call_llm=drop))},
        num_turns=1, scene_geometry=cfg.scene_geometry, items=cfg.items,
        initial_positions={"aeliana": origin},
    ))
    turn = result.turns[0].character_results[0]
    if placed:
        assert turn.adjudication.approved
        assert cfg.items[backpack.id] is backpack
        assert backpack.holder is None
        assert backpack.position == Position(table.x, table.y, table.z + 2.5)
        assert backpack.id not in aeliana_session.character.inventory
    else:
        assert not turn.adjudication.approved
        assert turn.narration.prose == (
            "Ambiguous: Please be more explicit (Table 1, Table 3)"
        )
        assert backpack.holder == "aeliana"
        assert (backpack in aeliana_session.pack) == in_kit
        assert backpack.id in aeliana_session.character.inventory


@pytest.mark.parametrize("target", ["table 2", "the table"])
def test_move_then_drop_checks_table_reach_at_arrival(aeliana_session, target):
    from engine.md_loader import configure_from_place_path
    from models.thing import HOLDABLE, Thing

    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    cfg.scene_geometry.place_path = ""
    pack = Thing("backpack", label="Backpack", holder="aeliana", affordances={HOLDABLE})
    aeliana_session.pack = [pack]

    async def move_and_drop(_system, _user):
        return (
            f"**INTENT** — I move to [20,5] and drop my backpack on {target}.\n"
            "**MOVEMENT** — none\n**TARGET** — backpack"
        )

    result = asyncio.run(run_session(
        {"aeliana": aeliana_session},
        {"aeliana": RoleSet(player_left=PlayerLeft(call_llm=move_and_drop))},
        num_turns=1, scene_geometry=cfg.scene_geometry, items=cfg.items,
        initial_positions={"aeliana": (19, 10, "MAIN_ROOM")},
    ))
    turn = result.turns[0].character_results[0]
    assert turn.adjudication.new_position[:2] == (20, 5)
    table = cfg.items["table_2"].position
    assert pack.position == Position(table.x, table.y, table.z + 2.5)
    assert pack.holder is None


def test_ambiguous_table_drop_allows_same_turn_reply(aeliana_session, monkeypatch):
    from engine import web_transport
    from engine.md_loader import configure_from_place_path
    from models.thing import HOLDABLE, Thing

    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    cfg.scene_geometry.place_path = ""
    aeliana_session.player_transport = "web"
    pack = Thing("backpack", label="Backpack", holder="aeliana", affordances={HOLDABLE})
    aeliana_session.pack = [pack]
    messages = []
    inputs = iter(("I drop my backpack on the table", "Table 1"))

    async def send(message):
        messages.append(message)
        assert pack.holder == "aeliana"

    async def receive():
        return next(inputs)

    monkeypatch.setattr(web_transport, "for_character", lambda _id: SimpleNamespace(
        send=send, receive=receive,
    ))
    result = asyncio.run(run_session(
        {"aeliana": aeliana_session}, {"aeliana": RoleSet()},
        num_turns=1, scene_geometry=cfg.scene_geometry, items=cfg.items,
        initial_positions={"aeliana": (12.46, 8.66, "MAIN_ROOM")},
    ))
    assert messages == ["Ambiguous: Please be more explicit (Table 1, Table 3)"]
    assert len(result.turns) == 1
    assert pack.holder is None


@pytest.mark.parametrize("table_number", [4, 2])
def test_table_pickup_requires_the_item_on_that_table(aeliana_session, table_number):
    from engine.manipulation import place_on_surface
    from engine.md_loader import configure_from_place_path
    from models.thing import HOLDABLE, Thing

    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    cfg.scene_geometry.place_path = ""
    pack = Thing("backpack", label="Backpack", pickable=True, affordances={HOLDABLE})
    place_on_surface(pack, cfg.items["table_2"])
    cfg.items[pack.id] = pack
    start = (20.0, 5.0, "MAIN_ROOM")

    async def pick_up(_system, _user):
        return (
            f"**INTENT** — I pick up the backpack on table {table_number}.\n"
            "**MOVEMENT** — [23.579, 11.803]\n**TARGET** — backpack"
        )

    acted = []
    result = asyncio.run(run_session(
        {"aeliana": aeliana_session},
        {"aeliana": RoleSet(player_left=PlayerLeft(call_llm=pick_up))},
        num_turns=1, scene_geometry=cfg.scene_geometry, items=cfg.items,
        initial_positions={"aeliana": start},
        on_character_acted=lambda _cid, _turn, positions, _result: acted.append(positions),
    ))
    turn = result.turns[0].character_results[0]
    if table_number == 4:
        assert turn.narration.prose == "There is no matching item to pick up on Table 4."
        assert acted[0]["aeliana"] == start
        assert pack.holder is None
        assert pack.position.x == cfg.items["table_2"].position.x
    else:
        assert pack.holder == "aeliana"
        assert pack.id in aeliana_session.held_items


@pytest.mark.parametrize("command", [
    "I pick up the dagger on the table and I move to [27,6].",
    "Pick up the dagger on Table 2 and then walk to [27,6].",
])
def test_pick_up_from_table_then_move_keeps_the_two_targets_separate(aeliana_session, command):
    from engine.manipulation import place_on_surface
    from engine.md_loader import configure_from_place_path
    from models.thing import HOLDABLE, Thing

    cfg = configure_from_place_path("places/driftmoor/broken_lantern")
    cfg.scene_geometry.place_path = ""
    dagger = Thing("loose_dagger", label="Dagger", pickable=True, affordances={HOLDABLE})
    place_on_surface(dagger, cfg.items["table_2"])
    cfg.items[dagger.id] = dagger

    async def pick_up_then_move(_system, _user):
        return (
            f"**INTENT** — {command}\n"
            "**MOVEMENT** — none\n**TARGET** — Table 4"
        )

    result = asyncio.run(run_session(
        {"aeliana": aeliana_session},
        {"aeliana": RoleSet(player_left=PlayerLeft(call_llm=pick_up_then_move))},
        num_turns=1, scene_geometry=cfg.scene_geometry, items=cfg.items,
        initial_positions={"aeliana": (20, 5, "MAIN_ROOM")},
    ))
    action = result.turns[0].character_results[0]
    assert action.adjudication.approved
    assert action.adjudication.new_position[:2] == (27, 6)
    assert dagger.holder == "aeliana"
    assert dagger.id in aeliana_session.held_items


@pytest.mark.parametrize("followup", ["give it to Bran", "drop it on Table 2", "drop it on Table 4", "drink it"])
def test_pickup_followup_uses_pronoun_promise_in_session(aeliana_session, followup, monkeypatch):
    from engine import latn_resolver
    from models.space_time import Position
    from models.thing import CONSUMED, DRINKABLE, HOLDABLE, SUPPORTS_ITEMS, Thing

    bran = CharacterSession(
        character=PlayerCharacter(id="bran", name="Bran", race="Human", character_type="player"),
        condition=aeliana_session.condition, soul="", identity="", initial_scene="",
    )
    item = Thing("potion", label="Potion", position=Position(1, 2), zone="ROOM",
                 pickable=True, affordances={HOLDABLE, DRINKABLE})
    table = Thing("table_2", label="Table 2", position=Position(2, 2), zone="ROOM",
                  surface_height_ft=3, affordances={SUPPORTS_ITEMS})
    distant_table = Thing("table_4", label="Table 4", position=Position(20, 2), zone="ROOM",
                          surface_height_ft=3, affordances={SUPPORTS_ITEMS})
    items = {thing.id: thing for thing in (item, table, distant_table)}
    resolved = []
    force = latn_resolver.resolve_deferred_item

    def record_resolution(vp):
        target = force(vp)
        if target is item:
            resolved.append(target.holder)
        return target

    monkeypatch.setattr(latn_resolver, "resolve_deferred_item", record_resolution)

    async def command(_system, _user):
        return f"**INTENT** — I pick up the potion and {followup}.\n**TARGET** — potion"

    asyncio.run(run_session(
        {"aeliana": aeliana_session, "bran": bran},
        {"aeliana": RoleSet(player_left=PlayerLeft(call_llm=command))},
        num_turns=1, items=items,
        initial_positions={"aeliana": (1, 2, "ROOM"), "bran": (2, 2, "ROOM")},
    ))

    assert resolved == ["aeliana"]
    if followup.endswith("Table 4"):
        assert item.holder == "aeliana"
        assert item.id in aeliana_session.character.inventory
        return
    if followup.startswith("give"):
        assert item.holder == "bran"
        assert item.id in bran.character.inventory
    elif followup.startswith("drop"):
        assert item.holder is None
        assert item.position == Position(2, 2, 3)
    else:
        assert item.carry.location == CONSUMED
        assert item.holder is None
    assert item.id not in aeliana_session.character.inventory


def test_open_it_uses_the_item_examined_on_the_previous_turn(aeliana_session):
    from models.space_time import Position
    from models.thing import Interaction, Thing

    chest = Thing("chest", label="Chest", position=Position(1, 2), zone="ROOM",
                  interactions=[
                      Interaction(verb="examine", response="The chest has a brass latch."),
                      Interaction(verb="open", response="The brass latch clicks open."),
                  ])
    commands = iter(("I examine the chest", "I open it"))

    async def command(_system, _user):
        return f"**INTENT** — {next(commands)}"

    asyncio.run(run_session(
        {"aeliana": aeliana_session},
        {"aeliana": RoleSet(player_left=PlayerLeft(call_llm=command))},
        num_turns=2, items={chest.id: chest}, initial_positions={"aeliana": (1, 2, "ROOM")},
    ))
    assert any("brass latch clicks open" in note for note in aeliana_session.episodic_memory)


@pytest.mark.parametrize("placement", ["on table", "beside table", "absent"])
def test_dagger_on_a_table_question_checks_world_placement(placement):
    from engine.manipulation import place_on_surface
    from engine.session import _answer_perception_question
    from models.space_time import Position
    from models.thing import SUPPORTS_ITEMS, Thing

    table_2 = Thing("table_2", label="Table 2", position=Position(1, 1), zone="BAR",
                    surface_height_ft=3, furniture_profile="table", affordances={SUPPORTS_ITEMS})
    table_4 = Thing("table_4", label="Table 4", position=Position(2, 1), zone="BAR",
                    surface_height_ft=3, furniture_profile="table", affordances={SUPPORTS_ITEMS})
    dagger = Thing("dagger", label="dagger", position=Position(2, 2), zone="BAR")
    items = {table.id: table for table in (table_2, table_4)}
    if placement != "absent":
        items[dagger.id] = dagger
    if placement == "on table":
        place_on_surface(dagger, table_4)

    answer = _answer_perception_question(
        "is there a dagger on a table?", context=None, characters={}, actor_zone="BAR",
        scene_geometry=None, items=items,
    )
    if placement == "on table":
        assert answer == "Yes. The dagger is on Table 4."
    else:
        assert answer is not None and answer.startswith("No.")


def test_human_move_and_venue_entry_do_not_wait_for_models(aeliana_session):
    from engine import web_transport
    from engine.dm_agent import DMLeft, DMRight
    from engine.md_loader import configure_from_md
    from engine.player_router import PlayerRight
    from web_play import handle_input

    cfg = configure_from_md(Path("scenes/driftmoor.md"))
    aeliana_session.player_transport = "web"

    async def model_call(*_args):
        pytest.fail("A grounded move or venue entry must complete without a model")

    async def play():
        player = aeliana_session.character.id
        web_transport.reset(player)
        transitions = []
        game = asyncio.create_task(run_session(
            {player: aeliana_session},
            {player: RoleSet(
                player_right=PlayerRight(call_llm=model_call),
                dm_left=DMLeft(call_llm=model_call),
                dm_right=DMRight(call_llm=model_call),
            )},
            num_turns=2, scene_geometry=cfg.scene_geometry, items=cfg.items,
            initial_positions={player: (406, 341, "TOWN_COMMON")},
            on_scene_transition=lambda name, _cfg: transitions.append(name),
        ))
        async with asyncio.timeout(5):
            for command in ("I move to [463,343]", "I enter the weary traveler"):
                while not web_transport.is_awaiting(player):
                    if game.done():
                        await game
                    await asyncio.sleep(0)

                async def request_json():
                    return {"text": command}

                prompt_generation = web_transport.awaiting_generation(player)
                response = await handle_input(SimpleNamespace(
                    app={"player": player}, json=request_json,
                ))
                assert response.status == 200
                while web_transport.awaiting_generation(player) == prompt_generation and not game.done():
                    await asyncio.sleep(0)
            result = await game
        first, second = [turn.character_results[0] for turn in result.turns]
        assert first.adjudication.new_position[:2] == (463, 343)
        assert first.narration.prose == "You move to [463,343] in Town Common."
        assert second.narration.prose == "You enter the Weary Traveler."
        assert transitions == ["weary_traveler"]

    asyncio.run(play())
