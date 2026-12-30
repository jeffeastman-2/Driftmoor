"""Load scene configuration from a scene .md file + source .md files.

(The scene config file lives at ``scenes/<name>.md``; it was historically named
CONFIG.md, and some field/section names below still echo that lineage.)

The only scene loader: a scene is identified by the presence of
scenes/<name>.md, loaded by ``configure_from_md``.

Stat parsing conventions
------------------------
Players / NPCs (IDENTITY.md):
    **HP:** 12
    **AC:** 14 (leather armor)     # number extracted automatically
    **Speed:** 35 ft
    **STR:** 10 | **DEX:** 16 (+3) | **CON:** 14 (+2) | **INT:** 12 | **WIS:** 15 | **CHA:** 10

Creatures (creature.md):
    Armor Class: 11
    Hit Points: 12 (2d8 + 3)      # integer extracted; dice formula ignored
    Speed: 40 ft
    Strength: 6 (-2)              # modifier in parentheses ignored
    etc.

Initial scene prose lives in PLACE.md under:
    ## Scene Introductions
    ### <char_id>
    <prose>
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from engine.llm_bridge import make_call_llm
from engine.dm_agent import DMLeft, DMRight
from engine.player_router import PlayerLeft, PlayerRight
from engine.scene_manager import RoleSet
from engine.session import CharacterSession
from engine.weapon_loader import load_weapons, load_armors, parse_character_weapons
from engine.world_db import (
    authored_document_exists,
    authored_document_paths,
    read_authored_record,
    read_authored_text,
)
from models.character import PlayerCharacter, NPC, Creature
from models.condition import CharacterCondition, NeurochemicalState, DimensionProfile
from models.geometry_loader import load_geometry
from models.space_time import GameTime, Position, SceneGeometry
from models.weapon import Armor, Weapon


ROOT = Path(__file__).resolve().parent.parent
_AUTOGEN_SCENES_DIR = ROOT / "runtime" / "state" / "_autogen_scenes"

_NEUROCHEMICALS = (
    "dopamine", "cortisol", "norepinephrine",
    "endorphins", "serotonin", "acetylcholine", "oxytocin",
)

_SOUL_APPEND = (
    "\n\n## Names and Strangers\n"
    "You do not know the name of someone you have not yet met. "
    "When encountering a new person, refer to them by appearance or role "
    "\u2014 \"the elf\", \"the ranger\", \"the hooded figure\" \u2014 "
    "until they tell you their name. "
    "Once a name has been spoken aloud in conversation, use it naturally."
)


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _load(path: Path) -> str:
    return read_authored_text(path, default="").strip()


def _extract_section(text: str, heading: str) -> str:
    """Text under ``## heading`` up to next ``##`` or EOF."""
    pat = rf"^##\s+{re.escape(heading)}[^\n]*\n(.*?)(?=^##\s|\Z)"
    m = re.search(pat, text, re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


def _extract_subsection(text: str, heading: str) -> str:
    """Text under ``### heading`` up to next ``###``, ``##``, or EOF."""
    pat = rf"^###\s+{re.escape(heading)}[^\n]*\n(.*?)(?=^###\s|^##\s|\Z)"
    m = re.search(pat, text, re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


def _parse_meta(section_text: str) -> dict[str, str]:
    """Parse ``- **key:** value`` bullet lines into {key: value}."""
    result: dict[str, str] = {}
    for line in section_text.splitlines():
        m = re.match(r"-\s*\*\*(.+?):\*\*\s*(.+)", line.strip())
        if m:
            result[m.group(1).strip()] = m.group(2).strip()
    return result


def _parse_all_char_sections(text: str) -> dict[str, dict[str, str]]:
    """Parse every ``### char_id`` subsection under ``## Characters`` or
    ``## Resident NPCs and Creatures`` (for PLACE.md files)."""
    chars_block = _extract_section(text, "Characters")
    # Also check for PLACE.md resident NPCs/creatures section
    residents_block = _extract_section(text, "Resident NPCs and Creatures")
    if residents_block and not chars_block:
        chars_block = residents_block
    elif residents_block:
        # Merge both sections
        chars_block = chars_block + "\n" + residents_block
    result: dict[str, dict[str, str]] = {}
    headings = re.findall(r"^###\s+(\S+)", chars_block, re.MULTILINE)
    for heading in headings:
        sub = _extract_subsection(chars_block, heading)
        result[heading] = _parse_meta(sub)
    return result


def _parse_initial_positions(text: str) -> dict[str, str]:
    """Parse the scene-owned ``## Initial Positions`` character table."""
    block = _extract_section(text, "Initial Positions")
    result: dict[str, str] = {}
    for raw in block.splitlines():
        if not raw.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in raw.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        char_id, x, y = cells[:3]
        if char_id.lower() == "character" or set(char_id) <= {"-", ":"}:
            continue
        try:
            float(x)
            float(y)
            z = cells[3] if len(cells) >= 4 and cells[3] else ""
            if z:
                float(z)
        except ValueError:
            continue
        result[char_id] = f"{x}, {y}" + (f", {z}" if z else "")
    return result


def _resolve_start_position(
    char_id: str,
    pos_str: str,
    scene_geometry: SceneGeometry | None,
) -> tuple[Position, str] | None:
    """Resolve a character's starting (Position, zone).

    Placement lives in the scene's centralized ``## Initial Positions`` table.
    Legacy ``- **position:** x, y[, z]`` character bullets remain readable.
    GEOMETRY is a pure stage. The **zone is always derived** via
    ``zone_at`` — never authored — so it stays correct as ``zone_at`` becomes
    volume-aware; the full ``(x, y, z)`` is passed. Returns ``(Position, ZONE)``,
    or ``None`` when the character has no ``position``.
    """
    if not pos_str:
        return None
    nums: list[float] = []
    for part in str(pos_str).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nums.append(float(part))
        except ValueError:
            return None
    if len(nums) < 2:
        return None
    pos = Position(nums[0], nums[1], nums[2] if len(nums) >= 3 else 0.0)
    zone = scene_geometry.zone_at(pos) if scene_geometry is not None else None
    return pos, (zone or "").upper()


# ---------------------------------------------------------------------------
# IDENTITY.md stat parser (players / NPCs)
# ---------------------------------------------------------------------------

_ABILITY_SHORT = {
    "str": "strength", "dex": "dexterity", "con": "constitution",
    "int": "intelligence", "wis": "wisdom", "cha": "charisma",
}


def _written_neurochemistry(text: str) -> dict[str, float]:
    """Return only the levels, baselines and volatilities the text spells out."""
    section = re.search(
        r"^##\s+Neurochemical Baseline\s*\n(.*?)(?=^##|\Z)",
        text, re.MULTILINE | re.DOTALL,
    )
    written: dict[str, float] = {}
    for dim in _NEUROCHEMICALS if section else ():
        for suffix in ("", "_baseline", "_volatility"):
            key = f"{dim}{suffix}"
            m = re.search(
                rf"-\s*\*\*{re.escape(key)}:\*\*\s*([\d.]+)",
                section.group(1), re.IGNORECASE,
            )
            if m:
                written[key] = float(m.group(1))
    return written


def parse_identity_stats(text: str) -> dict:
    """Extract numeric combat stats from an IDENTITY.md file."""
    stats: dict = {
        "hp": 0, "ac": 0, "speed": "30 ft",
        "strength": 10, "dexterity": 10, "constitution": 10,
        "intelligence": 10, "wisdom": 10, "charisma": 10,
        "name": "", "race": "", "class_": "", "level": 1,
        "gender": "",
        "weapons": "", "armor": "", "provisions": "",
        "provider": "", "model": "", "pronouns": "",
        "player_transport": "", "channel": "", "host": "",
        "inbox": "", "outbox": "", "scene_handle": "",
        "activation": "",
    }
    # Add neurochemical defaults
    for _dim in _NEUROCHEMICALS:
        stats[_dim] = 0.5
        stats[f"{_dim}_baseline"] = 0.0
        stats[f"{_dim}_volatility"] = 0.0

    # HP, AC, Speed
    for key, pat in [
        ("hp",    r"\*\*HP:\*\*\s*(\d+)"),
        ("ac",    r"\*\*AC:\*\*\s*(\d+)"),
        ("speed", r"\*\*Speed:\*\*\s*(\d+\s*ft)"),
    ]:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            stats[key] = int(val.split()[0]) if key in ("hp", "ac") else val

    # Ability scores: **STR:** 10 (possibly followed by modifier in parens)
    for short, full in _ABILITY_SHORT.items():
        m = re.search(rf"\*\*{short.upper()}:\*\*\s*(\d+)", text, re.IGNORECASE)
        if m:
            stats[full] = int(m.group(1))

    # Name from heading: "# IDENTITY.md — Character Name"
    m = re.search(r"^#\s+IDENTITY\.md\s+[—–-]+\s+(.+)$", text, re.MULTILINE)
    if m:
        stats["name"] = m.group(1).strip()

    # Race, Class/Level, Gender
    for key, pat in [
        ("race",   r"-\s*\*\*Race:\*\*\s*(.+)"),
        ("class_", r"-\s*\*\*Class:\*\*\s*(.+)"),
        ("gender", r"-\s*\*\*Gender:\*\*\s*(.+)"),
    ]:
        m2 = re.search(pat, text, re.IGNORECASE)
        if m2:
            stats[key] = m2.group(1).strip()

    if stats["class_"]:
        m3 = re.match(r"(.+?),\s*Level\s*(\d+)", stats["class_"], re.IGNORECASE)
        if m3:
            stats["class_"] = m3.group(1).strip()
            stats["level"] = int(m3.group(2))

    # Combat Equipment section: structured weapon/armor IDs
    equip_m = re.search(
        r"^##\s+Combat Equipment\s*\n(.*?)(?=^##|\Z)",
        text, re.MULTILINE | re.DOTALL,
    )
    if equip_m:
        block = equip_m.group(1)
        wm = re.search(r"-\s*\*\*weapons:\*\*\s*(.+)", block, re.IGNORECASE)
        if wm:
            stats["weapons"] = wm.group(1).strip()
        am = re.search(r"-\s*\*\*armor:\*\*\s*(\S+)", block, re.IGNORECASE)
        if am:
            stats["armor"] = am.group(1).strip()
        pm = re.search(r"-\s*\*\*provisions:\*\*\s*(.+)", block, re.IGNORECASE)
        if pm:
            stats["provisions"] = pm.group(1).strip()

    # Creature and refactored identities may declare weapons/armor directly in
    # Combat Statistics (or elsewhere) rather than a legacy Combat Equipment
    # block. Honor those declarations when the legacy block is absent.
    if not stats["weapons"]:
        wm = re.search(r"-\s*\*\*weapons:\*\*\s*(.+)", text, re.IGNORECASE)
        if wm:
            stats["weapons"] = wm.group(1).strip()
    if not stats["armor"]:
        am = re.search(r"-\s*\*\*armor:\*\*\s*(\S+)", text, re.IGNORECASE)
        if am:
            stats["armor"] = am.group(1).strip()
    if not stats["provisions"]:
        pm = re.search(r"-\s*\*\*provisions:\*\*\s*(.+)", text, re.IGNORECASE)
        if pm:
            stats["provisions"] = pm.group(1).strip()

    # Native attack lines in creature identities, e.g.:
    #   - Claw: +4, 1d6 slashing.
    #   - Bite: +5, 1d8+3 piercing, plus ...
    # Capture the concise combat payload so creatures can synthesize their own
    # natural weapons without polluting the shared player/NPC weapon catalog.
    native_attacks: dict[str, dict[str, str | int]] = {}
    for m in re.finditer(
        r"^\s*-\s*([A-Za-z][A-Za-z '\-]+):\s*\+?(\d+)\s*,\s*([0-9dD+\- ]+)\s+([a-zA-Z]+)",
        text,
        re.MULTILINE,
    ):
        attack_name = m.group(1).strip()
        key = re.sub(r"[^a-z0-9]+", "_", attack_name.lower()).strip("_")
        native_attacks[key] = {
            "name": attack_name,
            "attack_bonus": int(m.group(2)),
            "damage_dice": m.group(3).strip().replace(" ", ""),
            "damage_type": m.group(4).strip().lower(),
        }
    if native_attacks:
        stats["native_attacks"] = native_attacks

    # Equipment section: a FLAT list of catalog id references (any order), each
    # ``id[+N][: Display Name]``, resolved against the catalogs at load time.
    # Anything that isn't a catalog id stays free-text. (A legacy
    # ``## Combat Equipment`` block above still supplies structured weapons/armor
    # for un-migrated characters; their prose ``## Equipment`` list simply
    # resolves to all-free-text.)
    eq_m = re.search(
        r"^##\s+Equipment\s*\n(.*?)(?=^##|\Z)",
        text, re.MULTILINE | re.DOTALL,
    )
    if eq_m:
        entries = [
            ln.strip()[1:].strip()
            for ln in eq_m.group(1).splitlines()
            if ln.strip().startswith("-") and ln.strip()[1:].strip()
        ]
        if entries:
            stats["equipment_entries"] = entries

    # Weapon proficiencies: a comma list of tiers (simple/martial), groups
    # (sword), or specific weapon ids — used to compute attack bonuses at load.
    wp = re.search(r"-\s*\*\*weapon proficiencies:\*\*\s*(.+)", text, re.IGNORECASE)
    if wp:
        stats["weapon_proficiencies"] = wp.group(1).strip()

    # Engine section: provider, model, pronouns
    engine_m = re.search(
        r"^##\s+Engine\s*\n(.*?)(?=^##|\Z)",
        text, re.MULTILINE | re.DOTALL,
    )
    if engine_m:
        block = engine_m.group(1)
        for key in ("provider", "model", "pronouns"):
            m = re.search(rf"-\s*\*\*{key}:\*\*\s*(\S+)", block, re.IGNORECASE)
            if m:
                stats[key] = m.group(1).strip()

    # Runtime / Transport defaults for human-channel routing.
    runtime_m = re.search(
        r"^##\s+(?:Runtime(?:\s+Defaults)?|Transport(?:\s+Defaults)?)\s*\n(.*?)(?=^##|\Z)",
        text, re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    if runtime_m:
        block = runtime_m.group(1)
        for key in (
            "player_transport",
            "channel",
            "host",
            "inbox",
            "outbox",
            "scene_handle",
            "activation",
        ):
            m = re.search(rf"-\s*\*\*{key}:\*\*\s*(.+)", block, re.IGNORECASE)
            if m:
                stats[key] = m.group(1).strip()

    # Neurochemical Baseline section
    stats.update(_written_neurochemistry(text))

    # Pronouns: also check Static Profile (- **Pronouns:** they/them)
    if not stats["pronouns"]:
        m = re.search(r"-\s*\*\*Pronouns:\*\*\s*(\S+)", text, re.IGNORECASE)
        if m:
            stats["pronouns"] = m.group(1).strip().lower()

    # Fallback: infer pronouns from explicit Gender when Pronouns is absent.
    # We only infer from a dedicated Gender field to avoid overreaching.
    if not stats["pronouns"] and stats["gender"]:
        g = stats["gender"].strip().lower()
        if g in {"female", "woman", "girl"}:
            stats["pronouns"] = "she/her"
        elif g in {"male", "man", "boy"}:
            stats["pronouns"] = "he/him"
        elif g in {"nonbinary", "non-binary", "enby"}:
            stats["pronouns"] = "they/them"

    return stats


def _char_llm_config(
    cfg: dict, dm_provider: str, dm_model: str
) -> tuple[str, str]:
    """Per-character (provider, model) for a scene.

    The scene's DM provider/model are the default for every character; a
    character's scene block may override either. LLM routing is a scene/runtime
    concern, so identities never contribute here.
    """
    return cfg.get("provider") or dm_provider, cfg.get("model") or dm_model


# A flat Equipment entry: a lower-case snake_case catalog id, an optional weapon
# attack-bonus override (+N / -N), and an optional ": Display Name" instance
# label. Anything not matching (prose like "Holy symbol") is a free-text item.
_EQUIP_ENTRY_RE = re.compile(r"^([a-z0-9_]+)([+-]\d+)?\s*(?::\s*(.+))?$")


def _parse_equip_entry(entry: str):
    """Parse ``id[+N][: Name]`` -> (id, bonus_str, name) or None for free-text."""
    m = _EQUIP_ENTRY_RE.match((entry or "").strip())
    if not m:
        return None
    return m.group(1), (m.group(2) or ""), (m.group(3) or "").strip()


def _instantiate(lib, cid: str, name: str):
    """Deep-copy a catalog template (independent per-character instance) and
    apply the optional display-name override."""
    import copy
    inst = copy.deepcopy(lib[cid])
    if name:
        inst.label = name
    return inst


def _parse_weapon_entries(raw: str) -> list[tuple[str, int]]:
    """Parse ``weapons:`` config text into ``[(id, bonus), ...]`` entries."""
    out: list[tuple[str, int]] = []
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        m = re.match(r"^(\w+)([+-]\d+)?$", entry)
        if not m:
            continue
        out.append((m.group(1), int(m.group(2)) if m.group(2) else 0))
    return out


def _parse_id_list(raw: str) -> list[str]:
    """Parse a scene-authored id list (comma/semicolon/pipe/newline separated).

    Values are normalized for matching: lower-cased, trimmed, and internal
    spaces converted to underscores (so "mug of ale" can match ``mug_of_ale``).
    """
    out: list[str] = []
    for part in re.split(r"[,;|\n]+", str(raw or "")):
        token = "_".join(part.strip().lower().split())
        if token:
            out.append(token)
    return out


def _apply_scene_carry_overrides(session, cfg: dict[str, str]) -> None:
    """Apply scene-authored starting carry-state overrides.

    Supported scene keys in each ``### <char_id>`` block:
    - ``in_hand`` / ``held_items``: comma-separated ids currently in hand
    - ``worn`` / ``worn_items``: comma-separated ids currently worn

    Weapon ids in ``in_hand`` are drawn; non-weapons are held as items. Worn
    overrides mark pack Things as WORN (display/state), and resolve conflicts by
    removing a worn item from ``held_items``.
    """
    hand_ids = _parse_id_list(cfg.get("in_hand") or cfg.get("held_items") or "")
    worn_ids = _parse_id_list(cfg.get("worn") or cfg.get("worn_items") or "")
    if not hand_ids and not worn_ids:
        return

    from engine import loadout
    from models.thing import WORN

    by_weapon_id = {str(getattr(w, "id", "")).lower(): w for w in (session.weapons or [])}
    by_weapon_name = {
        "_".join(str(getattr(w, "name", "")).lower().split()): w
        for w in (session.weapons or [])
        if getattr(w, "name", "")
    }
    by_pack_id = {str(getattr(t, "id", "")).lower(): t for t in (session.pack or [])}
    by_pack_label = {
        "_".join(str(getattr(t, "label", "")).lower().split()): t
        for t in (session.pack or [])
        if getattr(t, "label", "")
    }

    for ref in hand_ids:
        w = by_weapon_id.get(ref) or by_weapon_name.get(ref)
        if w is not None:
            loadout.draw(session, w)
            continue
        t = by_pack_id.get(ref) or by_pack_label.get(ref)
        if t is not None and getattr(t, "id", ""):
            loadout.hold_item(session, t.id)

    for ref in worn_ids:
        t = by_pack_id.get(ref) or by_pack_label.get(ref)
        if t is not None:
            t.carry.location = WORN
            if getattr(t, "id", "") in (session.held_items or []):
                loadout.stow_item(session, t.id)


def _synthesize_native_weapon(
    weapon_id: str,
    bonus: int,
    native_attacks: dict | None,
) -> Weapon | None:
    """Build a natural-weapon ``Weapon`` from creature identity attack lines.

    The weapon id convention is ``<creature>_<attack_name>``, so the suffix
    after the last underscore is used to match a parsed identity attack entry.
    """
    if not native_attacks:
        return None
    attack_key = weapon_id.rsplit("_", 1)[-1].strip().lower()
    spec = native_attacks.get(attack_key)
    if not spec:
        return None
    return Weapon(
        id=weapon_id,
        name=str(spec.get("name", attack_key.replace("_", " ").title())),
        damage_dice=str(spec.get("damage_dice", "1d4")),
        damage_type=str(spec.get("damage_type", "bludgeoning")),
        attack_bonus=bonus if bonus else int(spec.get("attack_bonus", 0) or 0),
        reach=5,
        range_normal=0,
        range_max=0,
        properties=["natural"],
        tags=["natural"],
    )


def _apply_equipment(session, id_stats, cfg, weapon_library, armor_library,
                     consumable_library, gear_library) -> None:
    """Resolve a character's equipment onto the session. Structured weapons/armor
    may come from a legacy ``## Combat Equipment`` (via ``cfg``); a flat
    ``## Equipment`` id list contributes weapons, armor, and pack Things. Each
    flat entry ``id[+N][: Name]`` is routed by which catalog holds the id;
    anything unrecognized stays a free-text possession. (``+N`` is a legacy
    manual attack-bonus override — it will be computed at runtime once the
    proficiency model lands.)"""
    from models.thing import DRINKABLE, EDIBLE
    weapons = (parse_character_weapons(cfg["weapons"], weapon_library)
               if cfg.get("weapons") else [])
    if (cfg.get("type") == "creature" or cfg.get("stat_block_file")) and cfg.get("weapons"):
        resolved_ids = {w.id for w in weapons}
        for weapon_id, bonus in _parse_weapon_entries(cfg.get("weapons", "")):
            if weapon_id in resolved_ids:
                continue
            native = _synthesize_native_weapon(
                weapon_id, bonus, id_stats.get("native_attacks")
            )
            if native is not None:
                weapons.append(native)
                resolved_ids.add(weapon_id)
    armor_id = cfg.get("armor")
    armor_name = ""
    pack: list = []
    free_text: list = []
    for entry in (id_stats.get("equipment_entries") or []):
        parsed = _parse_equip_entry(entry)
        if parsed is None:
            free_text.append(entry)
            continue
        eid, bonus, name = parsed
        if eid in weapon_library:
            import dataclasses
            from engine.loadout import weapon_attack_bonus
            w = dataclasses.replace(weapon_library[eid])
            if name:                     # ": Display Name" instance override
                w.name = name
            if bonus:                    # explicit +N: legacy manual override
                w.attack_bonus = int(bonus)
            else:                        # otherwise compute from stats + proficiency
                w.attack_bonus = weapon_attack_bonus(session.character, w)
            weapons.append(w)
        elif eid in armor_library:
            armor_id, armor_name = eid, name
        elif eid in consumable_library:
            pack.append(_instantiate(consumable_library, eid, name))
        elif eid in gear_library:
            pack.append(_instantiate(gear_library, eid, name))
        else:
            free_text.append(name or entry)
    if weapons:
        session.weapons = weapons
    if armor_id:
        a = armor_library.get(str(armor_id).strip())
        if a is not None and armor_name:      # ": Display Name" instance override
            import dataclasses
            a = dataclasses.replace(a, name=armor_name)
        session.armor = a
    # Expand containers (packs) into their contents so the items are usable —
    # a resolved catalog Thing per (id, quantity), from gear or consumables.
    import copy
    for container in list(pack):
        for cid, qty in (getattr(container, "contents", None) or []):
            src = gear_library.get(cid) or consumable_library.get(cid)
            if src is None:
                continue
            inst = copy.deepcopy(src)
            inst.quantity = qty
            inst.parent_container_id = getattr(container, "id", "")
            # Contents inherit the container's owner (a shopkeeper-owned shelf
            # makes its goods hers); a good with its own owner keeps it.
            from models.thing import resolve_owner
            inst.owner = resolve_owner(inst, container)
            pack.append(inst)
    session.pack = pack
    if free_text:
        session.character.equipment = free_text
    # Seed hunger/thirst when the character carries food/drink, so consuming
    # visibly reduces them from the start of a new run.
    if getattr(session, "condition", None) is not None and any(
            (EDIBLE in t.affordances or DRINKABLE in t.affordances) for t in pack):
        ext = session.condition.extensions
        ext.setdefault("hunger", 0.5)
        ext.setdefault("thirst", 0.5)


def _merge_neurochemistry(cfg: dict[str, str], record: dict) -> None:
    """Fill missing neurochemistry from an identity record.

    A written 0 means the chemical is absent and must be kept. A 0 that is only
    the parser's placeholder is skipped. Reading the record's own text tells
    them apart, including in worlds imported before this distinction existed.
    """
    stats = record["stats"]
    written = _written_neurochemistry("\n".join(record["prompt_lines"]))
    for dim in _NEUROCHEMICALS:
        for suffix in ("", "_baseline", "_volatility"):
            key = f"{dim}{suffix}"
            if key not in cfg and (key in written or stats.get(key)):
                cfg[key] = str(written.get(key, stats.get(key)))


def _merge_identity_defaults(cfg: dict[str, str], id_stats: dict) -> None:
    """Fill missing scene config keys from identity-derived defaults.

    Scene config remains authoritative; this only fills absent values.
    """
    # NOTE: provider/model are intentionally NOT merged from the identity.
    # LLM routing is a scene/runtime concern (see _char_llm_config): a
    # character inherits the scene's DM model unless its scene block overrides.
    for field in (
        "weapons",
        "armor",
        "pronouns",
        "player_transport",
        "channel",
        "host",
        "inbox",
        "outbox",
        "scene_handle",
        "activation",
    ):
        if not cfg.get(field) and id_stats.get(field):
            cfg[field] = str(id_stats[field])

    # Backward-compat: scene config currently stores transport mode in
    # the "player" key. If missing, map identity player_transport onto it.
    if not cfg.get("player") and id_stats.get("player_transport"):
        cfg["player"] = str(id_stats["player_transport"])


# ---------------------------------------------------------------------------
# Creature stat block parser
# ---------------------------------------------------------------------------

def parse_creature_stats(text: str) -> dict:
    """Extract stats from a creature .md file (e.g. shadowbeast.md)."""
    stats: dict = {
        "hp": 0, "ac": 0, "speed": "30 ft",
        "strength": 10, "dexterity": 10, "constitution": 10,
        "intelligence": 10, "wisdom": 10, "charisma": 10,
        "name": "", "race": "", "alignment": "", "challenge": "",
        "skills": [], "damage_resistances": [], "damage_vulnerabilities": [],
        "condition_immunities": [], "senses": [], "features": [], "actions": [],
        "tactics": "",
    }

    # Name: first non-blank line
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            stats["name"] = stripped
            break

    # Simple key: value pairs
    for key, pat in [
        ("race",      r"^Race:\s*(.+)$"),
        ("alignment", r"^Alignment:\s*(.+)$"),
        ("challenge", r"^Challenge:\s*(.+)$"),
    ]:
        m = re.search(pat, text, re.MULTILINE | re.IGNORECASE)
        if m:
            stats[key] = m.group(1).strip()

    m = re.search(r"^Speed:\s*(\d+\s*ft)", text, re.MULTILINE | re.IGNORECASE)
    if m:
        stats["speed"] = m.group(1).strip()

    m = re.search(r"Armor Class:\s*(\d+)", text, re.IGNORECASE)
    if m:
        stats["ac"] = int(m.group(1))

    m = re.search(r"Hit Points:\s*(\d+)", text, re.IGNORECASE)
    if m:
        stats["hp"] = int(m.group(1))

    for full in ("strength", "dexterity", "constitution",
                 "intelligence", "wisdom", "charisma"):
        m2 = re.search(rf"^{full.capitalize()}:\s*(\d+)", text,
                       re.MULTILINE | re.IGNORECASE)
        if m2:
            stats[full] = int(m2.group(1))

    def _collect_bullets(heading: str) -> list[str]:
        bm = re.search(
            rf"^{re.escape(heading)}[:\s]*\n(.*?)(?=^\w|\Z)",
            text, re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )
        if not bm:
            return []
        items = []
        for line in bm.group(1).splitlines():
            cleaned = re.sub(r"^[\s\u2022\-]+", "", line).strip()
            if cleaned:
                items.append(cleaned)
        return items

    stats["skills"] = _collect_bullets("Skills")
    stats["damage_resistances"] = _collect_bullets("Damage Resistances")
    stats["damage_vulnerabilities"] = _collect_bullets("Damage Vulnerabilities")
    stats["condition_immunities"] = _collect_bullets("Condition Immunities")
    stats["senses"] = _collect_bullets("Senses")
    stats["features"] = _collect_bullets("Features")

    # Actions: block between "Actions" heading and "Tactics" heading
    am = re.search(
        r"^Actions?\s*\n(.*?)(?=^Tactics?|\Z)",
        text, re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    if am:
        for line in am.group(1).splitlines():
            cleaned = re.sub(r"^[\s\u2022\-]+", "", line).strip()
            if cleaned:
                stats["actions"].append(cleaned)

    tm = re.search(r"^Tactics?:?\s*\n(.*?)$", text,
                   re.MULTILINE | re.DOTALL | re.IGNORECASE)
    if tm:
        stats["tactics"] = " ".join(
            re.sub(r"^[\s\u2022\-]+", "", ln).strip()
            for ln in tm.group(1).splitlines()
            if ln.strip()
        )

    return stats


# ---------------------------------------------------------------------------
# Scene introduction extraction from PLACE.md
# ---------------------------------------------------------------------------

def parse_scene_introductions(place_text: str) -> dict[str, str]:
    """Return {char_id: prose} from ``## Scene Introductions`` in PLACE.md."""
    block = _extract_section(place_text, "Scene Introductions")
    result: dict[str, str] = {}
    headings = re.findall(r"^###\s+(\S+)", block, re.MULTILINE)
    for heading in headings:
        result[heading] = _extract_subsection(block, heading)
    return result


# ---------------------------------------------------------------------------
# Game state sections parser
# ---------------------------------------------------------------------------

def _assemble_game_state(section_text: str, *, load_text=_load) -> str:
    """Build game_state_summary from ``## Game State Sections`` bullets.

    Each bullet has the form::

        - header: My Title | file: path/to/file.md
        - header: DM Only  | file: path/to/file.md#Section Heading
        - file: path/to/standalone.md
    """
    parts: list[str] = []
    for line in section_text.splitlines():
        line = line.strip().lstrip("-").strip()
        if not line:
            continue

        # Split on first "|"
        if "|" in line:
            left, _, right = line.partition("|")
            left, right = left.strip(), right.strip()
        else:
            left, right = "", line.strip()

        # Extract optional header label (supports "header:" and "text:" prefixes)
        header = ""
        m_h = re.match(r"(?:header|text):\s*(.+)", left, re.IGNORECASE)
        if m_h:
            header = m_h.group(1).strip()

        # Extract file reference (optionally with #SectionName anchor)
        content = ""
        m_f = re.match(r"file:\s*(.+)", right, re.IGNORECASE)
        if m_f:
            file_ref = m_f.group(1).strip()
            if "#" in file_ref:
                file_path, _, section_name = file_ref.partition("#")
                file_text = load_text(ROOT / file_path.strip())
                content = _extract_section(file_text, section_name.strip())
            else:
                content = load_text(ROOT / file_ref)
        elif not left:
            # No "|" separator — entire line interpreted as bare "file: …"
            m_bare = re.match(r"file:\s*(.+)", line, re.IGNORECASE)
            if m_bare:
                content = load_text(ROOT / m_bare.group(1).strip())

        if not content:
            continue

        block = f"# {header}\n\n{content}" if header else content
        parts.append(block)

    return "\n\n---\n\n".join(parts)


# ---------------------------------------------------------------------------
# Condition builder
# ---------------------------------------------------------------------------

def _build_condition(char_id: str, char_name: str, cfg: dict[str, str]) -> CharacterCondition:
    state_vals = {dim: float(cfg.get(dim, 0.5)) for dim in _NEUROCHEMICALS}
    state = NeurochemicalState(**state_vals)

    profiles: dict[str, DimensionProfile] = {}
    for dim in _NEUROCHEMICALS:
        b_key = f"{dim}_baseline"
        v_key = f"{dim}_volatility"
        if b_key in cfg or v_key in cfg:
            profiles[dim] = DimensionProfile(
                baseline=float(cfg.get(b_key, state_vals[dim])),
                volatility=float(cfg.get(v_key, 1.0)),
            )

    return CharacterCondition(
        character_id=char_id,
        character_name=char_name,
        state=state,
        profiles=profiles,
        need_hours_to_max={
            need: float(cfg[f"{need}_hours_to_max"])
            for need in ("hunger", "thirst")
            if f"{need}_hours_to_max" in cfg
        },
    )


# ---------------------------------------------------------------------------
# Character builders
# ---------------------------------------------------------------------------

def parse_actor_record(text: str, kind: str) -> dict:
    """Import mechanical fields separately from the actor's prompt lines."""
    from dataclasses import asdict
    from models.character_loader import _parse_purse
    from models.spellcasting import parse_spellcasting

    record = {"prompt_lines": text.strip().splitlines()}
    if kind == "identity":
        record["stats"] = parse_identity_stats(text)
        record["purse_cp"] = _parse_purse(text)
        profile = parse_spellcasting(_extract_section(text, "Spells"))
        record["spellcasting"] = asdict(profile) if profile else None
    elif kind == "creature":
        record["stats"] = parse_creature_stats(text)
    return record


def _actor_record(path: Path, kind: str) -> dict:
    record = read_authored_record(path, kind)
    return record if record is not None else parse_actor_record(_load(path), kind)


def _build_player_or_npc(
    char_id: str,
    cfg: dict[str, str],
    introductions: dict[str, str],
) -> CharacterSession:
    identity = _actor_record(ROOT / cfg["identity_file"], "identity")
    s = identity["stats"]

    # A named NPC may inherit combat statistics from a reusable Appendix-B-
    # style archetype while retaining their own identity and soul.  Explicit
    # scene values remain authoritative over the referenced stat block.
    stat_block = None
    if cfg.get("type", "player") == "npc" and cfg.get("stat_block_file"):
        stat_block = _actor_record(ROOT / cfg["stat_block_file"], "creature")["stats"]

    # scene-config overrides take precedence over parsed stats
    hp_default = stat_block["hp"] if stat_block else s["hp"]
    ac_default = stat_block["ac"] if stat_block else s["ac"]
    speed_default = stat_block["speed"] if stat_block else s["speed"]
    hp    = int(cfg["hp"])    if "hp"    in cfg else hp_default
    ac    = int(cfg["ac"])    if "ac"    in cfg else ac_default
    speed = cfg["speed"]      if "speed" in cfg else speed_default

    char_type = cfg.get("type", "player")
    faction = cfg.get("faction", "party")
    name = cfg.get("name", s["name"]) or char_id
    # Starting coin from the identity's "- **Purse:** N gp" line. Without this,
    # md-loaded characters default to 0 cp and can't afford anything (the other
    # loader, character_loader.load_player_character, already reads it).
    purse_cp = identity["purse_cp"]

    if char_type == "player":
        character = PlayerCharacter(
            id=char_id,
            name=name,
            race=cfg.get("race", s["race"]),
            character_type="player",
            character_class=cfg.get("class", s["class_"]),
            level=int(cfg.get("level", s["level"])),
            hp=hp,
            current_hp=hp,
            ac=ac,
            speed=speed,
            faction=faction,
            strength=s["strength"],
            dexterity=s["dexterity"],
            constitution=s["constitution"],
            intelligence=s["intelligence"],
            wisdom=s["wisdom"],
            charisma=s["charisma"],
            purse_cp=purse_cp,
        )
    else:
        ability_source = stat_block or s
        character = NPC(
            id=char_id,
            name=name,
            race=cfg.get("race", s["race"]),
            character_type="npc",
            role=cfg.get("role", ""),
            hp=hp,
            current_hp=hp,
            ac=ac,
            speed=speed,
            faction=faction,
            strength=ability_source["strength"],
            dexterity=ability_source["dexterity"],
            constitution=ability_source["constitution"],
            intelligence=ability_source["intelligence"],
            wisdom=ability_source["wisdom"],
            charisma=ability_source["charisma"],
            purse_cp=purse_cp,
        )

    if cfg.get("movement_radius"):
        character.movement_radius = float(cfg["movement_radius"])

    # Scene loading builds its own Character objects rather than going through
    # models.character_loader. Attach the same structured spellcasting profile
    # here so authored spells (including high-level utility spells such as
    # Teleport) work in interactive scenes instead of existing only as prose.
    if char_type == "player":
        from models.spellcasting import Spell, SpellcastingProfile

        profile = identity["spellcasting"]
        if profile is not None:
            for key in ("cantrips", "prepared", "known"):
                profile[key] = [Spell(**entry) for entry in profile[key]]
            for key in ("spell_slots_max", "spell_slots_used"):
                profile[key] = {int(level): count for level, count in profile[key].items()}
            character.spellcasting = SpellcastingProfile(**profile)

    soul = ""
    if cfg.get("soul_file"):
        soul = "\n".join(_actor_record(ROOT / cfg["soul_file"], "soul")["prompt_lines"])
    if soul:
        soul += _SOUL_APPEND

    initial_scene = introductions.get(char_id, "").strip()
    if not initial_scene:
        if char_type == "player":
            raise ValueError(
                f"Missing '### {char_id}' under '## Scene Introductions' in PLACE.md"
            )
        # Place-resident NPCs may be authored without explicit introductions.
        # Keep loader strict for players but allow non-player defaults.
        initial_scene = f"You are {name}, currently present in this location."

    return CharacterSession(
        character=character,
        condition=_build_condition(char_id, name.split()[0], cfg),
        soul=soul,
        identity="\n".join(identity["prompt_lines"]),
        initial_scene=initial_scene,
        scene_handle=cfg.get("scene_handle", ""),
    )


def _normalize_player_transport(player_value: str, channel_value: str) -> str:
    """Map scene metadata to normalized player transport mode.

    Legacy configs used ``player`` for a human's name (e.g. "Wayne").
    Unknown values are treated as ``llm`` for backward compatibility.
    """
    raw = (player_value or "").strip().lower()
    channel = (channel_value or "").strip().lower()

    # Prefer explicit channel when present.
    if channel in {"telegram", "whatsapp", "file", "llm"}:
        return channel

    if raw in {"telegram", "tg", "bot:telegram", "human:telegram"}:
        return "telegram"
    if raw in {"whatsapp", "wa", "bot:whatsapp", "human:whatsapp"}:
        return "whatsapp"
    if raw in {"file", "filesystem", "human:file"}:
        return "file"
    if raw in {"llm", "agent", "ai", "npc", ""}:
        return "llm"

    # Legacy: player name (not transport)
    return "llm"


def _warn_unarmed_combatants(characters: dict, scene_name: str) -> list[str]:
    """Flag (to stderr) characters with no structured weapons in a scene that
    can see combat. Returns the flagged character ids (for tests).

    The deterministic CombatResolver only engages for a character with at least
    one structured weapon (parsed from a ``- **weapons:** ...`` line). Without
    one, an attack silently degrades to LLM-narrated resolution that may apply
    no HP — so surface the data gap at load instead of mid-fight. Only fires
    when a hostile-faction combatant is present; otherwise the scene is social
    and weaponlessness is expected.
    """
    has_hostile = any(
        getattr(getattr(s, "character", None), "faction", "party") == "hostile"
        for s in characters.values()
    )
    if not has_hostile:
        return []
    unarmed = sorted(
        cid for cid, s in characters.items() if not getattr(s, "weapons", None)
    )
    if unarmed:
        import sys
        print(
            f"[md_loader] WARNING: combat-capable scene '{scene_name}' has "
            f"character(s) with no structured weapons; their attacks fall back "
            f"to unreliable LLM narration: {', '.join(unarmed)}. Add a "
            f"'- **weapons:** <id>+<bonus>, ...' line to each.",
            file=sys.stderr,
        )
    return unarmed


def _build_creature(
    char_id: str,
    cfg: dict[str, str],
    introductions: dict[str, str],
) -> CharacterSession:
    creature = _actor_record(ROOT / cfg["creature_file"], "creature")
    creature_text = "\n".join(creature["prompt_lines"])
    s = creature["stats"]
    name = cfg.get("name", s["name"]) or char_id

    character = Creature(
        id=char_id,
        name=name,
        race=cfg.get("race", s["race"]),
        character_type="creature",
        alignment=cfg.get("alignment", s["alignment"]),
        faction=cfg.get("faction", "hostile"),
        hp=s["hp"],
        current_hp=s["hp"],
        ac=s["ac"],
        speed=s["speed"],
        challenge=s["challenge"],
        strength=s["strength"],
        dexterity=s["dexterity"],
        constitution=s["constitution"],
        intelligence=s["intelligence"],
        wisdom=s["wisdom"],
        charisma=s["charisma"],
        skills=s["skills"],
        damage_resistances=s["damage_resistances"],
        damage_vulnerabilities=s["damage_vulnerabilities"],
        condition_immunities=s["condition_immunities"],
        senses=s["senses"],
        features=s["features"],
        actions=s["actions"],
        tactics=s["tactics"],
    )
    if cfg.get("movement_radius"):
        character.movement_radius = float(cfg["movement_radius"])

    # Soul: soul_file > inline soul > creature_text
    soul = ""
    if cfg.get("soul_file"):
        soul = "\n".join(_actor_record(ROOT / cfg["soul_file"], "soul")["prompt_lines"])
    elif cfg.get("soul"):
        soul = cfg["soul"]
    else:
        soul = creature_text
    soul += _SOUL_APPEND

    # Identity: identity_file > inline identity > creature_text
    identity = ""
    if cfg.get("identity_file"):
        identity = "\n".join(_actor_record(ROOT / cfg["identity_file"], "identity")["prompt_lines"])
    elif cfg.get("identity"):
        identity = cfg["identity"]
    else:
        identity = creature_text

    initial_scene = introductions.get(char_id, "").strip()
    if not initial_scene:
        # Place-resident creatures may be authored without explicit intros.
        initial_scene = f"You are {name}, currently present in this location."

    return CharacterSession(
        character=character,
        condition=_build_condition(char_id, name, cfg),
        soul=soul,
        identity=identity,
        initial_scene=initial_scene,
        scene_handle=cfg.get("scene_handle", ""),
    )


# ---------------------------------------------------------------------------
# Top-level entry point
# ---------------------------------------------------------------------------

def parse_scene_config_record(text: str, *, load_text=_load) -> dict:
    """Parse authored scene inputs into a JSON-ready record at import time."""
    return {
        "scene": _parse_meta(_extract_section(text, "Scene")),
        "time": _parse_meta(_extract_section(text, "Time")),
        "dm": _parse_meta(_extract_section(text, "DM")),
        "introductions": parse_scene_introductions(text),
        "characters": _parse_all_char_sections(text),
        "positions": _parse_initial_positions(text),
        "game_state_summary": _assemble_game_state(
            _extract_section(text, "Game State Sections"), load_text=load_text,
        ),
    }


def _scene_config_record(path: Path) -> dict:
    record = read_authored_record(path, "scene_config")
    return record if record is not None else parse_scene_config_record(_load(path))


def _geometry_prompt_summary(data: dict) -> str:
    """Render imported geometry compactly for adjudication prompts."""
    lines = [f"{data['name']} ({data['width']:g} × {data['height']:g} ft)"]
    for heading, entries in (
        ("Zones", {name: zone["vertices"] for name, zone in data["zones"].items()}),
        ("Landmarks", data["landmarks"]),
        ("Connections", data["connections"]),
    ):
        if entries:
            lines.append(heading)
        for name, value in entries.items():
            if isinstance(value, dict):
                value = [value[axis] for axis in ("x", "y", "z")]
            lines.append(f"- {name}: {json.dumps(value, separators=(',', ':'))}")
    if data["impassable"]:
        lines.append("Movement is constrained by engine-checked walls and impassable terrain.")
    for boundary in data["boundaries"]:
        blocked = ", ".join(boundary["blocks"])
        lines.append(f"- Boundary {boundary['name']} blocks {blocked}: {boundary['effect']}")
    return "\n".join(lines)


def configure_from_md(
    config_path: Path,
    game_time: GameTime | None = None,
    self_dm: bool = False,
    *,
    config_text: str | None = None,
    config_record: dict | None = None,
):
    """Return a SceneConfig loaded from a scene .md file (scenes/<name>.md).

    The SceneConfig class is imported lazily from engine.scene_runner to avoid
    module-level circular imports.
    """
    from engine.scene_runner import SceneConfig

    if config_record is not None:
        record = config_record
    elif config_text is not None:
        record = parse_scene_config_record(config_text.strip())
    else:
        record = _scene_config_record(config_path)

    # ── Scene metadata ──────────────────────────────────────────────────────
    scene_meta = record["scene"]
    scene_name          = scene_meta["scene_name"]
    title               = scene_meta.get("title", scene_name.upper())
    narrative_title     = scene_meta.get("narrative_title", title)
    transcript_title    = scene_meta.get("transcript_title", title)
    character_summary   = scene_meta.get("character_summary", "")
    default_turns       = int(scene_meta.get("default_turns", 4))
    geometry_file       = scene_meta.get("geometry_file", "")
    place_file          = scene_meta.get("place_file", "")

    # ── Time ────────────────────────────────────────────────────────────────
    if game_time is None:
        time_meta = record["time"]
        if time_meta:
            game_time = GameTime(
                hour=int(time_meta.get("hour", 12)),
                minute=int(time_meta.get("minute", 0)),
                day=int(time_meta.get("day", 1)),
                season=time_meta.get("season", "spring"),
                turn_duration=int(time_meta.get("turn_duration", 10)),
                absolute_turn=0,
            )

    # ── DM ──────────────────────────────────────────────────────────────────
    dm_meta     = record["dm"]
    dm_provider = dm_meta.get("provider", "ollama")
    dm_model    = dm_meta.get("model", "gemma4:26b")
    dm_delay    = float(dm_meta.get("call_delay", 2.0))
    dm_llm      = make_call_llm(dm_provider, dm_model, call_delay=dm_delay)

    # ── Scene introductions — scene .md first, PLACE.md as fallback ─────────
    introductions = dict(record["introductions"])
    place_record = _scene_config_record(ROOT / place_file) if place_file else None
    if place_record:
        introductions.update(place_record["introductions"])

    # ── Geometry ─────────────────────────────────────────────────────────────
    geometry_summary = ""
    scene_geometry: SceneGeometry | None = None
    geo_path: Path | None = None
    if geometry_file:
        geo_path = ROOT / geometry_file
        geometry_data = read_authored_record(geo_path, "geometry")
        geometry_summary = _geometry_prompt_summary(geometry_data) if geometry_data is not None else _load(geo_path)
        if authored_document_exists(geo_path):
            scene_geometry = load_geometry(geo_path)
        else:
            geo_path = None

    # ── Contents (items) ──────────────────────────────────────────
    # CONTENTS.md is expected as a sibling of GEOMETRY.md. Loading is
    # best-effort: a missing or malformed file leaves ``items`` empty so
    # legacy scenes without CONTENTS.md continue to run.
    items: dict = {}
    if geo_path is not None:
        scene_dir = geo_path.parent
        zones_dir = scene_dir / "zones"
        contents_path = scene_dir / "CONTENTS.md"
        zone_docs = [
            ROOT / doc for doc in authored_document_paths(zones_dir)
            if (ROOT / doc).parent == zones_dir
        ]
        from models.contents_loader import (
            load_contents_with_geometry,
            load_zone_contents_with_geometry,
            merge_item_geometry,
        )
        try:
            # Prefer per-zone source files when present; fall back to legacy
            # scene-level CONTENTS.md for older scenes.
            if zone_docs:
                items = load_zone_contents_with_geometry(
                    zones_dir, geo_path, scene_geometry=scene_geometry,
                )
            elif authored_document_exists(contents_path):
                items = load_contents_with_geometry(
                    contents_path, geo_path, scene_geometry=scene_geometry,
                )
            else:
                items = merge_item_geometry({}, geo_path, scene_geometry)
        except Exception as e:  # pragma: no cover - logged for diagnostics
            import sys
            src = str(zones_dir if zones_dir.exists() else contents_path)
            print(
                f"[md_loader] WARNING: failed to load scene items from {src}: {e}",
                file=sys.stderr,
            )
    if geo_path is not None:
        from engine.webs import attach_webs
        attach_webs(geo_path.parent / "WEBS.md", items, scene_geometry)
    # ── Puzzles ───────────────────────────────────────────────────────────────
    # The optional ``## Puzzles`` block of the same CONTENTS.md. Each puzzle
    # owns its own state machine (see engine.puzzles); the loader only turns
    # authored specs into live puzzle objects. Best-effort, like items.
    from engine.puzzles import PuzzleRegistry
    puzzle_registry: PuzzleRegistry = PuzzleRegistry()
    if geo_path is not None:
        zones_dir = geo_path.parent / "zones"
        contents_path = geo_path.parent / "CONTENTS.md"
        if zone_docs or authored_document_exists(contents_path):
            from models.contents_loader import load_puzzles, load_zone_puzzles
            from engine.puzzles import build_registry
            try:
                specs = (
                    load_zone_puzzles(zones_dir)
                    if zone_docs
                    else load_puzzles(contents_path)
                )
                puzzle_registry = build_registry(specs)
            except Exception as e:  # pragma: no cover - logged for diagnostics
                import sys
                print(
                    f"[md_loader] WARNING: failed to load puzzles from "
                    f"{zones_dir if zones_dir.exists() else contents_path}: {e}",
                    file=sys.stderr,
                )
    # ── Weapon / Armor libraries ──────────────────────────────────────────────
    weapons_path = ROOT / "scenario" / "things" / "WEAPONS.md"
    armor_path   = ROOT / "scenario" / "things" / "ARMOR.md"
    weapon_library = load_weapons(weapons_path)
    armor_library  = load_armors(armor_path)
    from engine.consumable_loader import load_consumables, load_gear, load_containers
    consumable_library = load_consumables(ROOT / "scenario" / "things" / "CONSUMABLES.md")
    gear_library = load_gear(ROOT / "scenario" / "things" / "GEAR.md")
    # Containers get their own catalog; merge into the gear lib so a pack id
    # resolves (and its contents expand) through the same path as plain gear.
    gear_library.update(load_containers(ROOT / "scenario" / "things" / "CONTAINERS.md"))

    # Resolve pickable weapon items (``*Weapon:* mace+1``) into base Weapons now
    # that the library is loaded, so a picked-up item can be wielded in combat.
    from engine.weapon_loader import build_item_weapon
    from models.thing import derive_affordances
    for _it in (items or {}).values():
        _spec = getattr(_it, "weapon_spec", None)
        if _spec:
            _it.weapon = build_item_weapon(
                _spec, weapon_library,
                item_id=_it.id, label=_it.label or _it.id.replace("_", " "),
            )
        # Tag each scene Thing with the affordances/effects derived from its
        # parsed fields (pickable/weapon/interactions) so the manipulation
        # dispatch and affordance-aware grounding can reason over them.
        derive_affordances(_it)

    # ── Characters ───────────────────────────────────────────────────────────
    # Parse characters from both the scene .md and place_file (if present).
    # NPCs come from place_file; players come from the scene .md.
    # When both define the same character, the scene .md takes precedence.
    char_cfgs = {char_id: dict(cfg) for char_id, cfg in record["characters"].items()}
    if place_record:
        place_char_cfgs = {char_id: dict(cfg) for char_id, cfg in place_record["characters"].items()}
        for char_id, position in place_record["positions"].items():
            if char_id in place_char_cfgs:
                place_char_cfgs[char_id]["position"] = position
        char_cfgs = {**place_char_cfgs, **char_cfgs}
    for char_id, position in record["positions"].items():
        if char_id in char_cfgs:
            char_cfgs[char_id]["position"] = position
    
    characters: dict[str, CharacterSession] = {}
    roles: dict = {}
    character_pronouns: dict[str, str] = {}
    # Placement resolved from the scene's Initial Positions table, with legacy
    # character bullets supported; zone derived from the coordinate. This
    # overrides the geometry-seeded dict below so
    # every downstream consumer reads scene-authored placement.
    scene_starting_positions: dict[str, Position] = {}

    for char_id, cfg in char_cfgs.items():
        # Pre-fill missing cfg fields from IDENTITY.md. Creatures now also use
        # this path because their combat stats may author weapons/armor and
        # neurochemistry there.
        id_stats: dict = {}
        if cfg.get("identity_file"):
            id_record = _actor_record(ROOT / cfg["identity_file"], "identity")
            id_stats = id_record["stats"]
            _merge_identity_defaults(cfg, id_stats)
            _merge_neurochemistry(cfg, id_record)

        # A named animal/creature may have an individual identity while its
        # species template provides weapons and remaining runtime defaults.
        if cfg.get("type") == "creature" and cfg.get("creature_file"):
            creature_path = ROOT / cfg["creature_file"]
            template_identity = creature_path.parent / "IDENTITY.md"
            configured_identity = ROOT / cfg["identity_file"] if cfg.get("identity_file") else None
            if authored_document_exists(template_identity) and template_identity != configured_identity:
                template_record = _actor_record(template_identity, "identity")
                template_stats = template_record["stats"]
                _merge_identity_defaults(cfg, template_stats)
                if not id_stats.get("native_attacks") and template_stats.get("native_attacks"):
                    id_stats["native_attacks"] = template_stats["native_attacks"]
                _merge_neurochemistry(cfg, template_record)

        # Named NPCs can compose their personal identity/soul with a reusable
        # humanoid archetype.  The sibling archetype IDENTITY.md supplies
        # structured weapons and condition defaults; personal/scene values win.
        if cfg.get("type") == "npc" and cfg.get("stat_block_file"):
            stat_path = ROOT / cfg["stat_block_file"]
            archetype_identity = stat_path.parent / "IDENTITY.md"
            if authored_document_exists(archetype_identity):
                archetype_record = _actor_record(archetype_identity, "identity")
                archetype_stats = archetype_record["stats"]
                _merge_identity_defaults(cfg, archetype_stats)
                if not id_stats.get("native_attacks") and archetype_stats.get("native_attacks"):
                    id_stats["native_attacks"] = archetype_stats["native_attacks"]
                _merge_neurochemistry(cfg, archetype_record)

        if cfg.get("type") == "creature":
            session = _build_creature(char_id, cfg, introductions)
        else:
            session = _build_player_or_npc(char_id, cfg, introductions)

        # Weapon proficiencies (for the runtime attack-bonus computation) must
        # be set before equipment is resolved.
        profs = id_stats.get("weapon_proficiencies")
        if profs:
            session.character.weapon_proficiencies = {
                p.strip().lower() for p in str(profs).split(",") if p.strip()}

        # Resolve equipment (structured legacy weapons/armor + the flat
        # ## Equipment id list) onto weapons / armor / pack / free-text.
        _apply_equipment(session, id_stats, cfg, weapon_library, armor_library,
                         consumable_library, gear_library)
        _apply_scene_carry_overrides(session, cfg)

        # AC semantics by actor type:
        # - players: authored AC is the natural/unarmored base (usually 10)
        # - NPCs: AC should also respond to removable armor; when unarmored we
        #   infer the natural base from the authored effective AC minus DEX,
        #   and when armored we fall back to the standard humanoid base of 10
        #   unless a future explicit natural-ac field is authored.
        # - creatures: authored AC is already the final intrinsic value.
        authored_ac = int(getattr(session.character, "ac", 0) or 0)
        dex_mod = (int(getattr(session.character, "dexterity", 10) or 10) - 10) // 2
        has_real_armor = (
            session.armor is not None
            and int(getattr(session.armor, "ac_base", 10) or 10) > 10
        )

        if cfg.get("type") == "player":
            session.character.natural_ac = authored_ac
            from engine.loadout import armor_class
            session.character.ac = armor_class(
                session.character, session.armor, session.pack)
        elif cfg.get("type") == "npc":
            if has_real_armor:
                session.character.natural_ac = 10
            else:
                session.character.natural_ac = max(10, authored_ac - dex_mod)
            from engine.loadout import armor_class
            session.character.ac = armor_class(
                session.character, session.armor, session.pack)
        else:
            session.character.natural_ac = authored_ac

        # Resolve the starting position from the scene's centralized Initial
        # Positions table (legacy per-character bullets remain readable),
        # deriving the zone from the coordinate. Record it so the turn-0
        # seeding reads scene-authored placement, and tell the LLM where it opens.
        resolved = _resolve_start_position(
            char_id, cfg.get("position", ""), scene_geometry)
        if resolved is not None:
            pos_obj, zone = resolved
            scene_starting_positions[char_id] = pos_obj
            session.initial_scene += (
                f"\n\nYour starting position: x={pos_obj.x}, y={pos_obj.y}, "
                f"zone={zone}."
            )

        # Phase 3b: per-character activation trigger (default "always").
        session.activation = cfg.get("activation", "always").strip() or "always"

        # Player transport metadata: this is routing intent only. Existing
        # LLM role wiring is unchanged until a transport router is enabled.
        session.player_transport = _normalize_player_transport(
            cfg.get("player", ""),
            cfg.get("channel", ""),
        )
        session.player_host = cfg.get("host", "").strip()
        session.player_channel = cfg.get("channel", "").strip()
        session.player_inbox = cfg.get("inbox", "").strip()
        session.player_outbox = cfg.get("outbox", "").strip()

        characters[char_id] = session

        if cfg.get("pronouns"):
            character_pronouns[char_id] = cfg["pronouns"]

        # LLM routing is a scene/runtime concern: a character inherits the
        # scene's DM provider/model unless its own scene block overrides them.
        # Identities never carry provider/model (see _merge_identity_defaults).
        provider, model = _char_llm_config(cfg, dm_provider, dm_model)
        player_llm = make_call_llm(provider, model)
        char_dm_llm = player_llm if self_dm else dm_llm
        roles[char_id] = RoleSet(
            player_left=PlayerLeft(call_llm=player_llm),
            player_right=PlayerRight(call_llm=player_llm),
            dm_left=DMLeft(call_llm=char_dm_llm),
            dm_right=DMRight(call_llm=char_dm_llm),
        )

    # Surface combatants who will silently fall back to LLM-narrated attacks
    # (no structured weapon → CombatResolver is bypassed).
    _warn_unarmed_combatants(characters, scene_name)

    # ── Game State Sections ───────────────────────────────────────────────────
    game_state_summary = record["game_state_summary"]

    # Fallback: geometry text alone
    if not game_state_summary and geometry_summary:
        game_state_summary = geometry_summary

    # When self_dm, use the first player character's LLM for narrative generation
    # to avoid hammering the DM provider (e.g. Claude 529s under load).
    narrative_provider = dm_provider
    narrative_model = dm_model
    if self_dm:
        for char_id, cfg in char_cfgs.items():
            if cfg.get("type") != "creature" and cfg.get("provider"):
                narrative_provider = cfg["provider"]
                narrative_model = cfg.get("model", dm_model)
                break

    # Scene-authored placement seeds new entities; world state then restores
    # persistent positions and mutable character/item state.
    if scene_geometry is not None and scene_geometry.place_path:
        from engine.world_db import restore_place_state
        restore_place_state(
            scene_geometry.place_path,
            characters=characters,
            items=items,
            starting_positions=scene_starting_positions,
            scene_geometry=scene_geometry,
        )
    if scene_geometry is not None:
        scene_geometry.starting_positions = scene_starting_positions

    return SceneConfig(
        scene_name=scene_name,
        title=title,
        narrative_title=narrative_title,
        transcript_title=transcript_title,
        character_summary=character_summary,
        characters=characters,
        roles=roles,
        game_state_summary=game_state_summary,
        geometry_summary=geometry_summary,
        scene_geometry=scene_geometry,
        geometry_path=geo_path,
        items=items,
        puzzles=puzzle_registry,
        default_turns=default_turns,
        game_time=game_time,
        dm_provider=dm_provider,
        dm_model=dm_model,
        narrative_provider=narrative_provider,
        narrative_model=narrative_model,
        character_pronouns=character_pronouns,
    )

def configure_from_place_path(
    place_path: str,
    *,
    game_time: GameTime | None = None,
    self_dm: bool = False,
):
    """Build SceneConfig from an authored place path.

    Scene transitions should derive from ``scenario/places/...`` as the source
    of truth. This synthesizes a minimal config document from place+geometry
    files and reuses ``configure_from_md`` for the full wiring.
    """
    place_rel = (place_path or "").strip().strip("/")
    if not place_rel:
        raise ValueError("place_path is required")

    scene_name = Path(place_rel).name or "scene"
    title = scene_name.replace("_", " ").title()
    place_file_rel = f"scenario/{place_rel}/PLACE.md"
    geometry_file_rel = f"scenario/{place_rel}/GEOMETRY.md"

    cfg_path = _AUTOGEN_SCENES_DIR / f"{scene_name}.md"
    cfg_record = {
        "scene": {
            "scene_name": scene_name,
            "title": title,
            "character_summary": title,
            "geometry_file": geometry_file_rel,
            "place_file": place_file_rel,
        },
        "time": {"hour": 12, "minute": 0, "day": 1, "season": "spring", "turn_duration": 10},
        "dm": {},
        "introductions": {},
        "characters": {},
        "positions": {},
        "game_state_summary": "",
    }
    return configure_from_md(cfg_path, game_time=game_time, self_dm=self_dm, config_record=cfg_record)
