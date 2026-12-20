"""Python-only combat resolution — bypasses DM-Left during active combat.

When ``in_combat`` is True and a character's intent is to attack, this module
produces an ``Adjudication`` directly without calling the DM-Left LLM.  This
eliminates hallucinated multiattacks, ignored range limits, and attacks against
dead targets that plague LLM-based adjudication.

Data flow with CombatResolver active:
    Player-Left (intent) → Player-Right (prose) → CombatResolver → DM-Right (narrate)

The resolver handles:
- Weapon selection: chooses best weapon from CharacterSession.weapons for range to target
- Auto-movement: moves attacker toward target up to speed (Python geometry) 
- Attack roll: d20 + weapon.attack_bonus vs target AC
- Damage roll: weapon.damage_dice with resistance/vulnerability applied
- Ammo tracking: decrements arrow count from character identity (best-effort)
- Condition deltas: standard table (took damage → cortisol, dealt damage → dopamine)
"""

from __future__ import annotations

import math
from engine.game_rng import rng
from engine.loadout import combat_armor_class
import re
from typing import Optional

from engine.dm_agent import Adjudication
from models.weapon import Weapon


# ---------------------------------------------------------------------------
# Condition delta table (added to attacker/target independent of LLM)
# ---------------------------------------------------------------------------

_DEALT_DAMAGE_DELTAS = {"dopamine": 0.08, "norepinephrine": 0.05}
_TOOK_DAMAGE_DELTAS  = {"cortisol": 0.12, "norepinephrine": 0.08}
_MISSED_ATTACK_DELTAS = {"cortisol": 0.04}


def _roll_damage(dice_expr: str) -> int:
    """Roll a damage expression like '1d6', '2d4+2', '1d8 slashing'."""
    total = 0
    for m in re.finditer(r'(\d+)\s*[dD]\s*(\d+)', dice_expr):
        count, sides = int(m.group(1)), int(m.group(2))
        for _ in range(count):
            total += rng().randint(1, sides)
    remainder = re.sub(r'\d+\s*[dD]\s*\d+', '', dice_expr)
    for m in re.finditer(r'([+-]\s*\d+)', remainder):
        total += int(m.group(1).replace(' ', ''))
    plain = remainder.strip()
    if re.fullmatch(r'\d+', plain):
        total += int(plain)
    return max(1, total)


def _apply_resistances(damage: int, damage_type: str, char) -> int:
    """Halve damage for resistances, double for vulnerabilities.

    ``char`` is a Character dataclass with damage_resistances and
    damage_vulnerabilities list[str] fields.
    """
    dtype = damage_type.lower()

    # Resistance: check if any resistance entry contains the damage type
    for res in getattr(char, "damage_resistances", []):
        if dtype in res.lower():
            damage = max(1, damage // 2)
            return damage  # resistance and vulnerability don't stack

    # Vulnerability
    for vuln in getattr(char, "damage_vulnerabilities", []):
        if dtype in vuln.lower():
            damage = damage * 2
            return damage

    return damage


def _distance(pos_a: tuple[float, float, str], pos_b: tuple[float, float, str]) -> float:
    return math.hypot(pos_b[0] - pos_a[0], pos_b[1] - pos_a[1])


def _move_toward(
    origin: tuple[float, float, str],
    target: tuple[float, float, str],
    max_feet: float,
    scene_geometry,
) -> tuple[float, float, str]:
    """Move from origin toward target up to max_feet. Return new position."""
    dist = _distance(origin, target)
    if dist <= max_feet or dist == 0:
        dest_x, dest_y = target[0], target[1]
    else:
        scale = max_feet / dist
        dest_x = round(origin[0] + (target[0] - origin[0]) * scale, 1)
        dest_y = round(origin[1] + (target[1] - origin[1]) * scale, 1)

    zone = ""
    if scene_geometry is not None:
        from models.space_time import Position
        z = scene_geometry.zone_at(Position(dest_x, dest_y))
        zone = (z or "").upper()

    return (dest_x, dest_y, zone)


def _best_weapon(
    weapons: list[Weapon],
    dist: float,
    prefer_ranged: bool = False,
) -> Weapon | None:
    """Pick the best weapon for the given distance to target.

    Preference order when prefer_ranged is False:
    1. Ranged weapon when dist > 10 ft (avoid melee disadvantage on ranged)
    2. Melee weapon when dist <= 10 ft
    3. Any ranged weapon still in range as fallback

    When prefer_ranged is True (character stated intent to shoot/use bow):
    1. Best ranged weapon in range, regardless of distance
    2. Fall back to melee only if no ranged weapon can reach

    Returns None if no weapon can reach the target.
    """
    if not weapons:
        return None

    ranged = [w for w in weapons if w.is_ranged and dist <= w.range_normal]
    melee  = [w for w in weapons if not w.is_ranged and dist <= w.reach + 0.5]

    best_ranged = sorted(ranged, key=lambda w: _avg_damage(w.damage_dice), reverse=True)[0] if ranged else None
    best_melee  = sorted(melee,  key=lambda w: _avg_damage(w.damage_dice), reverse=True)[0] if melee  else None

    if prefer_ranged:
        return best_ranged or best_melee
    if dist > 10 and best_ranged:
        return best_ranged
    return best_melee or best_ranged


def _avg_damage(dice_expr: str) -> float:
    """Rough expected value of a damage expression for weapon selection."""
    total = 0.0
    for m in re.finditer(r'(\d+)\s*[dD]\s*(\d+)', dice_expr):
        count, sides = int(m.group(1)), int(m.group(2))
        total += count * (sides + 1) / 2
    for m in re.finditer(r'([+-]\s*\d+)', re.sub(r'\d+\s*[dD]\s*\d+', '', dice_expr)):
        total += int(m.group(1).replace(' ', ''))
    return total


_RANGED_INTENT_RE = re.compile(
    r'\b(shoot|arrow|bow|ranged?|fire arrow|from a distance|at range)\b',
    re.IGNORECASE,
)


def _intent_prefers_ranged(intent_text: str) -> bool:
    """Return True if the intent text explicitly calls for a ranged attack."""
    return bool(_RANGED_INTENT_RE.search(intent_text or ""))


def _weapon_name_tokens(w: Weapon) -> set[str]:
    """Lowercase tokens that name a weapon in free text: its full name, its
    head noun (last word — 'crossbow' for 'Light Crossbow'), and its id with
    underscores spaced ('battle axe' for 'battle_axe')."""
    toks: set[str] = set()
    name = (w.name or "").strip().lower()
    if name:
        toks.add(name)
        toks.add(name.split()[-1])
    if getattr(w, "id", ""):
        toks.add(w.id.replace("_", " ").lower())
    return {t for t in toks if t}


def _named_weapon(
    intent_text: str, weapons: list[Weapon], dist: float
) -> Weapon | None:
    """The character's own weapon explicitly named in the intent and usable at
    this distance, or None.

    Lets "attack with my dagger" override the damage-maximizing default in
    _best_weapon (which otherwise always picks the rapier over the dagger).
    """
    text = (intent_text or "").lower()
    for w in weapons:
        if any(re.search(rf"\b{re.escape(t)}\b", text)
               for t in _weapon_name_tokens(w)):
            usable = (dist <= w.range_normal) if w.is_ranged else (dist <= w.reach + 0.5)
            if usable:
                return w
    return None


# ---------------------------------------------------------------------------
# CombatResolver
# ---------------------------------------------------------------------------

class CombatResolver:
    """Python-only combat resolver — no DM-Left LLM call.

    Call ``resolve()`` with the attacker's session and target id to get back
    an ``Adjudication`` that the session loop can use directly, then call
    DM-Right as usual for narration.
    """

    def resolve(
        self,
        *,
        character_id: str,
        turn: int,
        attacker_session,          # CharacterSession
        target_id: str,
        target_session,            # CharacterSession
        attacker_pos: tuple[float, float, str],
        target_pos: tuple[float, float, str],
        scene_geometry=None,
        game_time=None,
        intent_text: str = "",
        attack_disadvantage: bool = False,
        preferred_weapon: "Weapon | None" = None,
        thrown_weapon: "Weapon | None" = None,
        attacker_height_ft: float | None = None,
        target_height_ft: float | None = None,
        stationary_contact_distance_ft: float | None = None,
    ) -> tuple[Adjudication, list[str]]:
        """Resolve one attack action. Returns (Adjudication, log_lines).

        Movement toward the target is handled here (up to the attacker's speed).
        The Adjudication.new_position will be set to the post-move position.
        hp_damage is populated so the session loop can apply it to current_hp.
        Optional attacker_height_ft/target_height_ft are heights above each
        local floor, supplied together to enable 3D weapon range. Omission
        retains legacy planar range. Movement remains horizontal.
        """
        if stationary_contact_distance_ft is not None:
            if (not math.isfinite(stationary_contact_distance_ft)
                or stationary_contact_distance_ft < 0
):
                raise ValueError("Contact distance must be finite and nonnegative")
            if _speed_for_contact := re.search(r"(\d+)", attacker_session.character.speed or ""):
                if float(_speed_for_contact.group(1)) != 0:
                    raise ValueError("Contact distance requires stationary attack")
            else:
                raise ValueError("Stationary attack requires explicit zero speed")

        def attack_distance(a, b):
            if stationary_contact_distance_ft is not None:
                return stationary_contact_distance_ft
            # Opt in together: legacy session callers retain planar behavior.
            if attacker_height_ft is None and target_height_ft is None:
                return _distance(a, b)
            if attacker_height_ft is None or target_height_ft is None:
                raise ValueError("Both floor-relative attack heights are required")
            if not all(math.isfinite(h) for h in (attacker_height_ft, target_height_ft)):
                raise ValueError("Attack heights must be finite")
            from engine.sensory import floor_relative_position
            return floor_relative_position(scene_geometry, a, attacker_height_ft).distance_to(
                floor_relative_position(scene_geometry, b, target_height_ft)
            )

        log: list[str] = []
        attacker_char  = attacker_session.character
        target_char    = target_session.character
        # Only weapons actually in hand (plus natural weapons) can be attacked
        # with — a sheathed dagger isn't an option until it's drawn.
        from engine.loadout import wielded_weapons
        weapons        = wielded_weapons(attacker_session)

        speed_str = getattr(attacker_char, "speed", "30 ft")
        speed_m = re.search(r'(\d+)', speed_str or "")
        speed_ft = float(speed_m.group(1)) if speed_m else 30.0

        # 1. Move toward target
        dist_before = attack_distance(attacker_pos, target_pos)
        new_pos = (
            attacker_pos if thrown_weapon is not None
            else _move_toward(attacker_pos, target_pos, speed_ft, scene_geometry)
        )
        dist_after = attack_distance(new_pos, target_pos)
        if dist_before > dist_after + 0.1:
            log.append(
                f"[MOVE] {character_id} moves {dist_before - dist_after:.1f} ft "
                f"toward {target_id} → now {dist_after:.1f} ft away"
            )

        # 2. Select weapon — honor ranged intent if the character said so
        # Weapon priority: a just-picked-up weapon the caller wants used, then a
        # weapon the attacker explicitly named ("attack with my dagger"), then
        # the damage-maximizing default. All are constrained to what's wielded.
        prefer_ranged = _intent_prefers_ranged(intent_text)
        weapon = None
        if (
            preferred_weapon is not None and preferred_weapon in weapons
            and dist_after <= (
                preferred_weapon.range_normal if preferred_weapon.is_ranged
                else preferred_weapon.reach + 0.5
            )
        ):
            weapon = preferred_weapon
        weapon = (
            thrown_weapon
            or weapon
            or _named_weapon(intent_text, weapons, dist_after)
            or _best_weapon(weapons, dist_after, prefer_ranged=prefer_ranged)
        )
        if weapon is None:
            log.append(f"[COMBAT] {character_id}: no weapon can reach {target_id} at {dist_after:.1f} ft")
            adj = Adjudication(
                character_id=character_id,
                turn=turn,
                approved=True,
                new_position=new_pos,
                movement_target=(new_pos[0], new_pos[1]),
                notes=f"Moved but could not reach {target_id} with any available weapon.",
                spatial_events=["combat_initiated"],
            )
            return adj, log

        if thrown_weapon is not None:
            from models.space_time import Position

            reason = ""
            if thrown_weapon not in weapons or "thrown" not in (thrown_weapon.properties or []):
                reason = f"{thrown_weapon.name} is not ready to throw."
            elif dist_after > thrown_weapon.max_effective_range:
                reason = f"{target_char.name} is out of throwing range."
            elif scene_geometry is not None and not scene_geometry.can_see(
                Position(*attacker_pos[:2]), Position(*target_pos[:2])
            ):
                reason = f"There is no clear line to {target_char.name}."
            if reason:
                return Adjudication(character_id, turn, approved=False, notes=reason), []
            attack_disadvantage = attack_disadvantage or dist_after > thrown_weapon.range_normal

        # 3. Roll attack
        if attack_disadvantage:
            d20_a = rng().randint(1, 20)
            d20_b = rng().randint(1, 20)
            d20 = min(d20_a, d20_b)
            log.append(
                f"[ATTACK] disadvantage applied: rolls {d20_a} and {d20_b} -> using {d20}"
            )
        else:
            d20 = rng().randint(1, 20)
        total_roll = d20 + weapon.attack_bonus
        ac = combat_armor_class(target_session)
        hit = total_roll >= ac

        log.append(
            f"[ATTACK] {character_id} ({weapon.name}) → {target_id}: "
            f"d20={d20}+{weapon.attack_bonus}={total_roll} vs AC {ac} → "
            f"{'HIT' if hit else 'MISS'}"
        )

        hp_damage: dict[str, int] = {}
        attacker_deltas: dict[str, float] = {}
        target_deltas: dict[str, float] = {}

        if hit:
            raw_dmg = _roll_damage(weapon.damage_dice)
            final_dmg = _apply_resistances(raw_dmg, weapon.damage_type, target_char)
            if final_dmg != raw_dmg:
                resist_note = "halved (resistance)" if final_dmg < raw_dmg else "doubled (vulnerability)"
                log.append(
                    f"[DAMAGE] {weapon.damage_dice} → rolled {raw_dmg}, {resist_note} → {final_dmg}"
                )
            else:
                log.append(f"[DAMAGE] {weapon.damage_dice} → {final_dmg} {weapon.damage_type}")
            hp_damage[target_id] = final_dmg
            attacker_deltas.update(_DEALT_DAMAGE_DELTAS)
            target_deltas.update(_TOOK_DAMAGE_DELTAS)
        else:
            attacker_deltas.update(_MISSED_ATTACK_DELTAS)

        # 4. Build events
        events = ["combat_initiated"]

        # 5. Build notes
        location_note = (
            f"Threw from {dist_after:.1f} ft away from {target_id}."
            if thrown_weapon is not None
            else f"Moved to {new_pos[:2]}, {dist_after:.1f} ft from {target_id}."
        )
        notes_parts = [
            location_note,
            f"{weapon.name}: d20={d20}+{weapon.attack_bonus}={total_roll} vs AC {ac} → {'HIT' if hit else 'MISS'}.",
        ]
        if hit:
            notes_parts.append(f"Damage: {weapon.damage_dice} = {hp_damage.get(target_id, 0)} {weapon.damage_type}.")

        adj = Adjudication(
            character_id=character_id,
            turn=turn,
            approved=True,
            new_position=new_pos if thrown_weapon is None else None,
            movement_target=(new_pos[0], new_pos[1]) if thrown_weapon is None else None,
            condition_deltas=attacker_deltas,
            spatial_events=events,
            attacks=[{
                "target": target_id,
                "hit_bonus": weapon.attack_bonus,
                "damage_expr": weapon.damage_dice,
            }],
            notes=" ".join(notes_parts),
            hp_damage=hp_damage,
        )
        return adj, log
