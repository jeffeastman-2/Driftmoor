"""Persistent, LATN-classified character posture actions."""

from __future__ import annotations

import math
import re
from typing import Optional

POSTURE_DIMS = ("sit", "stand", "kneel", "prone")
POSTURE_BY_DIM = {
    "sit": "seated",
    "stand": "standing",
    "kneel": "kneeling",
    "prone": "prone",
}


def resolve_posture(intent_text: str) -> Optional[str]:
    """Return the requested persistent posture, using LATN verb dimensions."""
    from engine.latn_resolver import intent_action_dims

    dims = intent_action_dims(intent_text or "", POSTURE_DIMS)
    for dim in POSTURE_DIMS:
        if dim in dims:
            return POSTURE_BY_DIM[dim]
    return None


def resolve_seating_target(intent_text, items, scene_geometry, actor_position):
    """Return a destination or an explanation when the named support fails."""
    from engine.latn import LATNLayerExecutor, use_lexicon
    from engine.latn_adapter import _np_text
    from engine.latn_integration import build_context
    from models.thing import CONSUMED, SITTABLE

    lexicon, adapter = build_context(items, {}, "", scene_geometry)
    with use_lexicon(lexicon):
        result = LATNLayerExecutor(adapter).execute_layer3(intent_text)
    for pp in result.prepositional_phrases:
        if pp.preposition not in {"on", "onto", "at", "in", "into"}:
            continue
        np = pp.noun_phrase
        name = _np_text(np)
        if not name:
            continue
        if name in {"ground", "floor"}:
            return None, None
        # LATN can stop the NP before a numeric label suffix. Preserve an
        # explicit numbered name such as "barber chair 3.25".
        numbered = re.search(
            rf"\b{re.escape(name)}\s+(\d+(?:\.\d+)?)\b", intent_text,
            re.IGNORECASE,
        )
        matches = [(score, entity.item) for score, entity in
                   adapter.resolve_noun_phrase(np) if getattr(entity, "item", None) is not None]
        if numbered:
            label = f"{name} {numbered[1]}"
            matches = [(score, item) for score, item in matches
                       if item.label.casefold() == label.casefold()]
            name = label
        # A generic profile name describes every instance, including a locally
        # named one whose display label exactly matches the profile.
        for index, (score, item) in enumerate(matches):
            if name == item.furniture_profile.replace("_", " "):
                matches[index] = (1.0, item)
        best = max((score for score, _ in matches), default=0)
        candidates = [item for score, item in matches if score == best
                      and SITTABLE in item.affordances and item.position is not None
                      and item.holder is None and item.carry.location != CONSUMED]
        if not candidates:
            legacy = _legacy_seating_target(name, scene_geometry, actor_position)
            if legacy is not None:
                return legacy, None
            return None, f"{name} is unavailable as a seat."
        if len(candidates) > 1 and (np.vector.isa("definite") or np.determiner == "the"):
            labels = ", ".join(item.label or item.id for item in candidates)
            return None, f"Ambiguous: Please be more explicit ({labels})"
        ax, ay = actor_position[:2] if actor_position else (0.0, 0.0)
        item = min(candidates, key=lambda seat: (
            math.hypot(seat.position.x - ax, seat.position.y - ay), seat.id))
        return (item.position.x, item.position.y, (item.zone or "").upper()), None
    return None, None


def _legacy_seating_target(name, scene_geometry, actor_position):
    """Keep Landmark seating available in snapshots seeded before the catalog."""
    from engine.world_db import authored_document_exists

    words = set(re.findall(r"[a-z0-9]+", name.lower()))
    furniture = words & {"chair", "seat", "bench", "stool", "throne", "bed"}
    if not furniture or scene_geometry is None:
        return None
    if authored_document_exists("scenario/things/FURNITURE.md"):
        return None

    ax, ay = actor_position[:2] if actor_position else (0.0, 0.0)
    candidates = [
        (math.hypot(pos.x - ax, pos.y - ay), landmark, pos)
        for landmark, pos in scene_geometry.landmarks.items()
        if furniture & set(re.findall(r"[a-z0-9]+", landmark.lower()))
    ]
    if not candidates:
        return None
    _, _, pos = min(candidates)
    return pos.x, pos.y, (scene_geometry.zone_at(pos) or "").upper()


def apply_posture(cs, posture: str) -> None:
    """Commit posture and synchronize the mechanical prone condition."""
    cs.posture = posture
    conditions = getattr(cs.character, "conditions", None)
    if conditions is None:
        return
    conditions[:] = [c for c in conditions if str(c).lower() != "prone"]
    if posture == "prone":
        conditions.append("prone")


def settle_posture(
    cs, posture: str, current_position: tuple | None,
    target: tuple | None = None, reach_ft: float = 5.0,
) -> bool:
    """Apply posture only after reaching optional furniture."""
    if target is not None:
        if current_position is None:
            return False
        if math.hypot(
            float(current_position[0]) - float(target[0]),
            float(current_position[1]) - float(target[1]),
        ) > reach_ft:
            return False
    apply_posture(cs, posture)
    return True
