"""Elapsed game-time hunger, thirst, and HP loss from unmet needs."""

from __future__ import annotations

from models.condition import CharacterCondition

# Hours to reach maximum need from zero, and minutes per HP at maximum.
NEED_RULES = {"hunger": (72, 360), "thirst": (24, 60)}


def advance_needs(condition: CharacterCondition, elapsed_minutes: int) -> dict[str, int]:
    """Advance the meters and return the HP cost accrued at maximum need."""
    if elapsed_minutes <= 0:
        return {}

    damage = {}
    for need, (default_hours, damage_interval) in NEED_RULES.items():
        capacity_minutes = condition.need_hours_to_max.get(need, default_hours) * 60
        if capacity_minutes <= 0:
            continue
        level = condition.extensions.get(need, 0.0)
        to_max = (1.0 - level) * capacity_minutes
        condition.extensions[need] = min(1.0, level + elapsed_minutes / capacity_minutes)
        exposure = condition.need_damage_minutes.get(need, 0.0) if level >= 1.0 else 0.0
        exposure += max(0.0, elapsed_minutes - to_max)
        # Tiny floating-point errors at exact interval boundaries must not delay damage.
        hp = int((exposure + 1e-9) // damage_interval)
        condition.need_damage_minutes[need] = max(0.0, exposure - hp * damage_interval)
        if hp:
            damage[need] = hp
    return damage
