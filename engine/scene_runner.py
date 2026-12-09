"""Common scene runner — shared logic for all scene configurations."""

import shutil
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from engine.session import CharacterSession, run_session, load_resume_state, restore_item_ownership
from engine.scene_manager import RoleSet
from engine.transcript import elaborate_session_from_dir

if TYPE_CHECKING:
    from engine.puzzles import PuzzleRegistry
from engine.narrator import generate_narrative_from_dir
from engine.map_renderer import render_interactive_map_html, render_turn_slider_html
from engine.runtime_paths import get_scene_dir, get_session_dir
from engine.world_db import authored_document_exists, read_authored_text
from engine.spell_resolver import SpellRuntimeState
from models.character import PlayerCharacter, NPC, Creature
from models.condition import (
    CharacterCondition,
    NeurochemicalState,
    DimensionProfile,
)
from models.space_time import GameTime, SceneGeometry

ROOT = Path(__file__).resolve().parent.parent


def load_file(path: Path) -> str:
    return read_authored_text(path, default="").strip()


@dataclass
class SceneConfig:
    scene_name: str
    title: str
    narrative_title: str
    transcript_title: str
    character_summary: str
    characters: dict[str, CharacterSession]
    roles: dict[str, RoleSet]
    game_state_summary: str
    geometry_summary: str = ""
    scene_geometry: SceneGeometry | None = None
    geometry_path: Path | None = None
    items: dict = field(default_factory=dict)  # {item_id: models.item.Item}
    puzzles: "PuzzleRegistry | None" = None  # engine.puzzles.PuzzleRegistry
    default_turns: int = 4
    game_time: GameTime | None = None
    dm_provider: str = "anthropic"
    dm_model: str = "claude-sonnet-4-20250514"
    narrative_provider: str = "anthropic"
    narrative_model: str = "claude-sonnet-4-20250514"
    character_pronouns: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# JSON → SceneConfig loader
# ---------------------------------------------------------------------------

def _build_character(char_id: str, cdata: dict) -> tuple[CharacterSession, str, str]:
    """Build a CharacterSession from a JSON character dict.

    Returns (session, provider, model).
    """
    ctype = cdata["type"]
    stats = {
        k: cdata.get(k, 0)
        for k in ("strength", "dexterity", "constitution",
                   "intelligence", "wisdom", "charisma")
    }

    # Faction defaults: players/npcs → "party", creatures → "hostile"
    default_faction = "hostile" if ctype == "creature" else "party"
    faction = cdata.get("faction", default_faction)

    if ctype == "player":
        character = PlayerCharacter(
            id=char_id,
            name=cdata["name"],
            race=cdata["race"],
            character_type="player",
            character_class=cdata.get("class", ""),
            level=cdata.get("level", 1),
            hp=cdata.get("hp", 0),
            current_hp=cdata.get("hp", 0),
            ac=cdata.get("ac", 0),
            speed=cdata.get("speed", "30 ft"),
            location=cdata.get("location", ""),
            faction=faction,
            **stats,
        )
    elif ctype == "npc":
        character = NPC(
            id=char_id,
            name=cdata["name"],
            race=cdata["race"],
            character_type="npc",
            role=cdata.get("role", ""),
            home_location=cdata.get("home_location", ""),
            hp=cdata.get("hp", 0),
            current_hp=cdata.get("hp", 0),
            ac=cdata.get("ac", 0),
            speed=cdata.get("speed", "30 ft"),
            knowledge=cdata.get("knowledge", []),
            active_concerns=cdata.get("active_concerns", []),
            location=cdata.get("location", ""),
            faction=faction,
            **stats,
        )
    elif ctype == "creature":
        character = Creature(
            id=char_id,
            name=cdata["name"],
            race=cdata["race"],
            character_type="creature",
            alignment=cdata.get("alignment", ""),
            faction=faction,
            hp=cdata.get("hp", 0),
            current_hp=cdata.get("hp", 0),
            ac=cdata.get("ac", 0),
            speed=cdata.get("speed", ""),
            challenge=cdata.get("challenge", ""),
            skills=cdata.get("skills", []),
            damage_resistances=cdata.get("damage_resistances", []),
            damage_vulnerabilities=cdata.get("damage_vulnerabilities", []),
            condition_immunities=cdata.get("condition_immunities", []),
            senses=cdata.get("senses", []),
            features=cdata.get("features", []),
            actions=cdata.get("actions", []),
            tactics=cdata.get("tactics", ""),
            location=cdata.get("location", ""),
            **stats,
        )
    else:
        raise ValueError(f"Unknown character type: {ctype}")

    # Condition
    cond_data = cdata["condition"]
    state = NeurochemicalState(**cond_data["state"])
    profiles = {
        k: DimensionProfile(**v) for k, v in cond_data.get("profiles", {}).items()
    }
    condition = CharacterCondition(
        character_id=char_id,
        character_name=cdata.get("condition_name", cdata["name"].split()[0]),
        state=state,
        profiles=profiles,
    )

    # Soul and identity — file path or inline string
    soul = cdata.get("soul", "")
    if cdata.get("soul_file"):
        soul = load_file(ROOT / cdata["soul_file"])
    if soul:
        soul += (
            "\n\n## Names and Strangers\n"
            "You do not know the name of someone you have not yet met. "
            "When encountering a new person, refer to them by appearance or role "
            "\u2014 \"the elf\", \"the ranger\", \"the hooded figure\" \u2014 "
            "until they tell you their name. "
            "Once a name has been spoken aloud in conversation, use it naturally."
        )
    identity = cdata.get("identity", "")
    if cdata.get("identity_file"):
        identity = load_file(ROOT / cdata["identity_file"])

    session = CharacterSession(
        character=character,
        condition=condition,
        soul=soul,
        identity=identity,
        initial_scene=cdata["initial_scene"],
        scene_handle=cdata.get("scene_handle", ""),
    )
    return session, cdata["provider"], cdata["model"]


def _build_game_state(sections: list[dict]) -> str:
    """Assemble game_state_summary from a list of sections.

    Each section dict has:
      - "header" (optional): prefixed as "# header"
      - "file" or "text": content source
    """
    parts: list[str] = []
    for section in sections:
        block = ""
        if "file" in section:
            block = load_file(ROOT / section["file"])
        elif "text" in section:
            block = section["text"]
        if section.get("header"):
            block = f"# {section['header']}\n\n{block}"
        if block:
            parts.append(block)
    return "\n\n".join(parts)


def _start_characters(characters: dict) -> list[str]:
    """Characters present on the board at scene start (active from turn 1), so
    the turn-0 map seeds only the party and dormant creatures stay fogged."""
    return [cid for cid, cs in characters.items()
            if (getattr(cs, "activation", "always") or "always") == "always"]


def _write_runtime_map(
    *,
    geometry_path: Path,
    scene_name: str,
    checkpoint_dir: Path,
    live: bool = False,
    start_characters: "list[str] | None" = None,
    item_details: dict | None = None,
    start_positions: dict | None = None,
    scene_geometry: "SceneGeometry | None" = None,
) -> None:
    """Write the runtime HTML map (full character paths from snapshots) into
    the checkpoint directory.

    The static scenario map (starting positions only) lives alongside
    ``GEOMETRY.md`` in ``scenario/places/.../<scene>/`` and is treated as a
    committed artifact. Regenerate it explicitly with::

        python -m engine.map_renderer <scene_slug>

    when geometry changes — not on every run.
    """
    runtime_map_html = checkpoint_dir / f"{scene_name}_map.html"
    try:
        render_turn_slider_html(
            geometry_path,
            runtime_map_html,
            snapshot_dir=checkpoint_dir,
            title=f"{scene_name.replace('_', ' ').title()}",
            live_refresh_secs=8 if live else None,
            start_characters=start_characters,
            item_details=item_details,
            start_positions=start_positions,
            scene_geometry=scene_geometry,
        )
        if not live:                       # per-turn live regen stays quiet
            print(f"  Written to {runtime_map_html}")
    except Exception as exc:  # noqa: BLE001 — visualization is best-effort
        if not live:
            print(f"  [map] failed: {exc}")


def _archive_existing_run(checkpoint_dir: Path) -> Path | None:
    """Preserve an existing checkpoint directory by moving it aside.

    This avoids deleting prior evidence when a new run is started in the same
    runtime session directory.
    """
    if not checkpoint_dir.exists():
        return None
    if not any(checkpoint_dir.iterdir()):
        checkpoint_dir.rmdir()
        return None

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    archived = checkpoint_dir.with_name(f"{checkpoint_dir.name}__prev_{timestamp}")
    checkpoint_dir.rename(archived)
    return archived


def _latest_checkpoint(checkpoint_dir: Path) -> Path | None:
    """Return most recent checkpoint JSON file, if any."""
    checkpoints = sorted(checkpoint_dir.glob("*.json"))
    if not checkpoints:
        return None
    return checkpoints[-1]


def print_turn_result(turn_result):
    print(f"\n{'=' * 70}")
    print(f"  TURN {turn_result.turn}  —  Initiative: {', '.join(turn_result.initiative_order)}")
    print(f"{'=' * 70}")

    for cr in turn_result.character_results:
        print(f"\n  --- {cr.character_id.upper()} ---")
        print(f"  Intent:     {cr.intent.intent}")
        if cr.intent.movement_target:
            print(f"  Move to:    {cr.intent.movement_target}")
        if cr.intent.interaction_target:
            print(f"  Interact:   {cr.intent.interaction_target}")
        if cr.output.spoken and cr.output.spoken.lower() not in ("(silent)", "(silence)", ""):
            print(f"  Spoken:     \"{cr.output.spoken}\"")
        else:
            print(f"  Spoken:     (silent)")
        print(f"  Approved:   {cr.adjudication.approved}")
        if cr.adjudication.condition_deltas:
            deltas = ", ".join(
                f"{k}: {v:+.2f}" for k, v in cr.adjudication.condition_deltas.items()
            )
            print(f"  Deltas:     {deltas}")
        if cr.adjudication.spatial_events:
            print(f"  Events:     {cr.adjudication.spatial_events}")
        print(f"\n  Narration:")
        print(f"  {cr.narration.prose}")


async def run_scene(
    config: SceneConfig,
    num_turns: int | None = None,
    *,
    resume: bool = False,
):
    """Run a scene: execute turns, print results, generate transcript + narrative."""
    if num_turns is None:
        num_turns = config.default_turns

    checkpoint_dir = get_scene_dir(config.scene_name)
    start_turn = 1
    initial_history = ""
    initial_active_characters: set[str] | None = None
    initial_positions: dict | None = None
    initial_party_examination_state: dict | None = None
    initial_spell_runtime: SpellRuntimeState | None = None

    if resume:
        from engine.world_db import open_resume_world_database

        records = open_resume_world_database().checkpoint_records(checkpoint_dir)
        if not records:
            raise RuntimeError(f"No database turns available to resume {config.scene_name}.")
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        (
            last_turn,
            last_game_minutes,
            history,
            active_chars,
            checkpoint_positions,
            party_examination_state,
            spell_runtime,
        ) = load_resume_state(checkpoint_dir, config.characters, records=records)
        print(f"Resuming {config.scene_name} after turn {last_turn}.\n")
        restore_item_ownership(checkpoint_dir, config.items, config.characters, record=records[-1])
        start_turn = last_turn + 1
        initial_history = history
        initial_active_characters = active_chars
        initial_positions = checkpoint_positions or None
        initial_party_examination_state = party_examination_state or None
        initial_spell_runtime = spell_runtime

        # Restore wall-clock position for continued play.
        if config.game_time is not None and last_game_minutes is not None:
            config.game_time.day = last_game_minutes // (24 * 60)
            remainder = last_game_minutes % (24 * 60)
            config.game_time.hour = remainder // 60
            config.game_time.minute = remainder % 60
        archived = None
    else:
        # Preserve prior run output instead of deleting it.
        archived = _archive_existing_run(checkpoint_dir)
        checkpoint_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n{config.title} — {num_turns} turns")
    print(f"Characters: {config.character_summary}")
    print(f"Checkpoints: {checkpoint_dir}\n")
    if archived is not None:
        print(f"Archived previous run to: {archived}\n")

    start = time.monotonic()
    # Regenerate the live map after every turn so an open browser tab (with the
    # page's self-refresh) follows the fog peeling back in real time.
    _runtime = {"config": config, "scene_name": config.scene_name}
    _on_turn = None
    if config.geometry_path is not None and authored_document_exists(config.geometry_path):
        def _on_turn(_turn_result):
            _cfg = _runtime["config"]
            _geom = _cfg.geometry_path
            if _geom is None or not authored_document_exists(_geom):
                return
            _scene_starts = (
                {cid: (p.x, p.y)
                 for cid, p in _cfg.scene_geometry.starting_positions.items()}
                if _cfg.scene_geometry is not None else None
            )
            _write_runtime_map(
                geometry_path=_geom, scene_name=_runtime["scene_name"],
                checkpoint_dir=checkpoint_dir, live=True,
                start_characters=_start_characters(_cfg.characters), item_details=_cfg.items or None,
                start_positions=_scene_starts, scene_geometry=_cfg.scene_geometry,
            )
        def _on_scene_transition(new_scene_name: str, new_cfg) -> None:
            _runtime["scene_name"] = new_scene_name
            _runtime["config"] = new_cfg
    try:
        result = await run_session(
            config.characters, config.roles,
            num_turns=num_turns,
            on_turn=_on_turn,
            on_scene_transition=_on_scene_transition if _on_turn is not None else None,
            game_state_summary=config.game_state_summary,
            geometry_summary=config.geometry_summary,
            scene_geometry=config.scene_geometry,
            items=config.items or None,
            puzzles=config.puzzles,
            checkpoint_dir=checkpoint_dir,
            game_time=config.game_time,
            character_pronouns=config.character_pronouns or None,
            start_turn=start_turn,
            initial_history=initial_history,
            initial_active_characters=initial_active_characters,
            initial_positions=initial_positions,
            initial_party_examination_state=initial_party_examination_state,
            initial_spell_runtime=initial_spell_runtime,
        )
    except Exception as exc:
        elapsed = time.monotonic() - start
        latest = _latest_checkpoint(checkpoint_dir)
        print(f"\n{'=' * 70}")
        print(f"  SESSION FAILED — after {elapsed:.1f}s")
        print(f"  Error: {type(exc).__name__}: {exc}")
        if latest is not None:
            print(f"  Last checkpoint: {latest}")
        else:
            print("  No checkpoint was written.")
        print(f"{'=' * 70}")
        raise
    elapsed = time.monotonic() - start

    for turn_result in result.turns:
        print_turn_result(turn_result)

    print(f"\n{'=' * 70}")
    print(f"  SESSION COMPLETE — {num_turns} turns in {elapsed:.1f}s")
    print(f"{'=' * 70}")

    print(f"\nFinal conditions:")
    for char_id, condition in result.final_conditions.items():
        d = condition.state.dopamine
        c = condition.state.cortisol
        n = condition.state.norepinephrine
        print(f"  {char_id:15s}  dop={d:.2f}  cor={c:.2f}  nor={n:.2f}")

    scene_name = config.scene_name
    print(f"\nGenerating transcript...")
    try:
        elaborate_session_from_dir(
            checkpoint_dir,
            output_path=checkpoint_dir / f"{scene_name}_transcript.txt",
            title=config.transcript_title,
        )
        print(f"  Written to {checkpoint_dir / f'{scene_name}_transcript.txt'}")
    except Exception as exc:  # noqa: BLE001 - best effort artifact generation
        print(f"  [transcript] failed: {exc}")

    print(f"Generating narrative...")
    try:
        await generate_narrative_from_dir(
            checkpoint_dir,
            provider=config.narrative_provider, model=config.narrative_model,
            title=config.narrative_title,
            character_pronouns=config.character_pronouns or None,
            output_path=checkpoint_dir / f"{scene_name}_story.txt",
        )
        print(f"  Written to {checkpoint_dir / f'{scene_name}_story.txt'}")
    except Exception as exc:  # noqa: BLE001 - best effort artifact generation
        print(f"  [narrative] failed: {exc}")

    if config.geometry_path is not None and authored_document_exists(config.geometry_path):
        _write_runtime_map(
            geometry_path=config.geometry_path,
            scene_name=scene_name,
            checkpoint_dir=checkpoint_dir,
            start_characters=_start_characters(config.characters),
            item_details=config.items or None,
            start_positions=_scene_starts, scene_geometry=config.scene_geometry,
        )
