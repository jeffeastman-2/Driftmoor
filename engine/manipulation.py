"""Unified, affordance-gated manipulation of a character's kit possessions.

One dispatch for draw/wield, sheathe/stow, drop, and wear/remove over a
character's KIT Things (weapons, armor) — replacing the per-verb kit stopgaps
that special-cased weapons because they weren't scene ``Item``s. The kit is
surfaced as Things by ``loadout.materialize_things``; each verb declares the
affordance it requires and the carry-state transition it performs, reuses the
loadout hand-budget primitives, and returns a :class:`ManipulationResult` of
narration side-effects for the caller to apply (so this module stays free of the
turn loop's narration helpers and is easy to unit-test).

Scene-item transfers (a torch on the floor, handing a relic to an ally) keep
flowing through ``session._handle_item_transfer``; this covers exactly the
possessions that used to be invisible to it — kit Weapons and Armor.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Optional

from models.thing import DRINKABLE, EDIBLE, HOLDABLE, SUPPORTS_ITEMS, WEAPON, WEARABLE


# Kit-manipulation verb signals classify_verb reads (grounded by LATN, not regex;
# vocabulary lives in engine.latn_lexicon). "draw" = weapon-ready verbs
# (draw/wield/unsheathe/brandish); "hold" = generic take-in-hand (get/hold/carry);
# "consume" covers eat/drink/… with the eat-vs-drink split decided by state here.
# drop/stow/take stay transfer verbs (detect_transfer_verb).
_KIT_VERB_DIMS = ("eat", "drink", "consume", "draw", "hold",
                  "sheathe", "wear", "remove")

_NAME_MATCH_STOPWORDS = {
    "a", "an", "and", "at", "by", "for", "from", "in", "into",
    "is", "it", "my", "of", "on", "or", "the", "then", "to",
    "with", "your", "his", "her", "their", "this", "that",
}


@dataclass
class ManipulationResult:
    """Side-effects of a manipulation, for the caller to fold into the turn."""

    applied: bool = False
    log: list = field(default_factory=list)        # -> attack_log lines
    events: list = field(default_factory=list)     # -> recent_events (turn, text)
    memory: list = field(default_factory=list)     # -> _append_memory_note lines


def _name_tokens(thing) -> list[str]:
    """Lower-case identifying tokens for a kit Thing — its name/label + id, plus
    any CATEGORY tags (a rapier's `sword`/`blade`). So "draw my sword" grounds to
    the rapier and "drink the water" finds a "Waterskin" with id "water". Nouns
    attend to category tags."""
    from engine.combat_resolver import _weapon_name_tokens
    toks: list[str] = []
    w = getattr(thing, "weapon", None)
    if w is not None:
        toks += list(_weapon_name_tokens(w))
        toks += [t.lower() for t in (getattr(w, "tags", None) or [])]
    else:
        text = " ".join(filter(None, [getattr(thing, "label", ""), getattr(thing, "id", "")]))
        toks += [t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 1]
        if getattr(thing, "armor", None) is not None:
            toks += ["armor"]
        low = text.lower()
        if any(k in low for k in ("pack", "backpack")):
            toks += ["pack", "backpack", "bag", "satchel"]
        elif any(k in low for k in ("bag", "satchel")):
            toks += ["bag", "satchel", "pack"]
        elif "pouch" in low:
            toks += ["pouch"]
    toks += [t.lower() for t in (getattr(thing, "tags", None) or [])]  # Thing-level categories
    # Labels such as "Green and brown studded leather" must not match a
    # command just because it contains the connector "and" (e.g. "move ...
    # and drop my pack").
    return [token for token in toks if token not in _NAME_MATCH_STOPWORDS]


def _is_accessible_possession(cs, thing) -> bool:
    """True when ``thing`` is currently reachable for direct manipulation.

    Container children (pack contents expanded from a parent container) are
    only directly usable while that parent container is in hand. This keeps
    grounding/manipulation aligned with inventory visibility semantics.
    """
    parent_id = str(getattr(thing, "parent_container_id", "") or "").strip()
    if not parent_id:
        return True
    held = set(getattr(cs, "held_items", None) or [])
    return parent_id in held


def _is_pack_like_container(thing) -> bool:
    """Heuristic: pack/bag-like containers are wearable even when authored as
    generic scene props (e.g. a dropped/picked backpack)."""
    text = " ".join(
        filter(None, [str(getattr(thing, "label", "")), str(getattr(thing, "id", ""))])
    ).lower()
    return any(k in text for k in ("pack", "backpack", "bag", "pouch", "satchel"))


def find_possessed_thing(cs, intent_text: str):
    """The kit Thing (in ``cs.things``) named in ``intent_text``, or None.

    Call ``loadout.materialize_things(cs)`` first so ``cs.things`` reflects the
    current kit. Lets a possession verb act on a kit weapon/armor by name."""
    text = (intent_text or "").lower()
    for thing in (getattr(cs, "things", None) or []):
        if not _is_accessible_possession(cs, thing):
            continue
        if any(re.search(rf"\b{re.escape(tok)}\b", text) for tok in _name_tokens(thing)):
            return thing
    return None


def find_possessed_scene_thing(cs, intent_text: str, items: Optional[dict],
                               interaction_target: Optional[str] = None):
    """A held scene item named in intent/target text, or None.

    This is the fallback when an item is carried from the scene registry but is
    not part of ``cs.things`` (kit/materialized possessions).
    """
    if not items:
        return None
    actor_id = getattr(getattr(cs, "character", None), "id", "")
    if not actor_id:
        return None
    text = " ".join(filter(None, [(intent_text or "").lower(), (interaction_target or "").lower()]))
    held = set(getattr(cs, "held_items", None) or [])
    for thing in items.values():
        if getattr(thing, "holder", None) != actor_id:
            continue
        tid = str(getattr(thing, "id", "") or "")
        if tid and tid not in held:
            continue
        if not _is_accessible_possession(cs, thing):
            continue
        if any(re.search(rf"\b{re.escape(tok)}\b", text) for tok in _name_tokens(thing)):
            return thing
    return None


def find_consumed_scene_thing(cs, intent_text: str, items: Optional[dict]):
    """A formerly possessed consumable named by an attempted repeat use."""
    from models.thing import CONSUMED
    actor_id = getattr(getattr(cs, "character", None), "id", "")
    text = (intent_text or "").lower()
    for thing in (items or {}).values():
        if (getattr(thing, "holder", None) != actor_id
                and getattr(thing, "owner", None) != actor_id):
            continue
        if getattr(getattr(thing, "carry", None), "location", "") != CONSUMED:
            continue
        if any(re.search(rf"\b{re.escape(tok)}\b", text)
               for tok in _name_tokens(thing)):
            return thing
    return None


def can_wear(thing) -> bool:
    affordances = getattr(thing, "affordances", set()) or set()
    return WEAPON not in affordances and (WEARABLE in affordances or _is_pack_like_container(thing))


def classify_verb(intent_text: str, thing) -> Optional[str]:
    """Map free-text intent + the target's affordances to a canonical verb:
    ``drop`` / ``sheathe`` / ``draw`` / ``wear`` / ``remove`` / ``eat`` (or None).

    Each verb is gated on the affordance it requires — this is where "wield the
    potion" is refused (a potion has no ``weapon`` affordance, so no verb
    classifies) while "drink the potion" resolves to ``eat``."""
    from engine.verb_resolver import detect_transfer_verb
    from engine import latn_resolver
    aff = getattr(thing, "affordances", set()) or set()
    tv = detect_transfer_verb(intent_text)
    if tv == "drop":
        return "drop"
    verbs = latn_resolver.intent_action_dims(intent_text, _KIT_VERB_DIMS)
    # Consumption is state-gated: eat-words apply to solids, drink-words to
    # liquids, and a generic "consume" to whichever the thing affords -- so
    # "drink the bread" / "eat the mead" don't classify (refused), as before.
    if "eat" in verbs and EDIBLE in aff:
        return "eat"
    if "drink" in verbs and DRINKABLE in aff:
        return "drink"
    if "consume" in verbs:
        if EDIBLE in aff:
            return "eat"
        if DRINKABLE in aff:
            return "drink"
    carry = getattr(thing, "carry", None)
    carry_loc = getattr(carry, "location", "") if carry is not None else ""
    if WEAPON not in aff and "remove" in verbs and (
        WEARABLE in aff or carry_loc == "worn" or _is_pack_like_container(thing)
    ):
        return "remove"
    if "wear" in verbs and can_wear(thing):
        return "wear"
    if WEARABLE in aff and WEAPON not in aff:
        if "remove" in verbs:
            return "remove"
    if HOLDABLE in aff and WEAPON not in aff:
        if tv == "drop":
            return "drop"
        if tv == "stow" or "sheathe" in verbs:
            return "stow"
        # Non-weapons should not answer to weapon verbs like "wield/draw" -- only
        # the generic "hold" signal (get/hold/carry) or a "take" transfer.
        if tv == "take" or "hold" in verbs:
            return "hold"
    if WEAPON in aff:  # draw/sheathe are weapon verbs (a potion won't wield)
        if tv == "stow" or "sheathe" in verbs:
            return "sheathe"
        if tv == "take" or "draw" in verbs or "hold" in verbs:
            return "draw"
    return None


_SURFACE_REFERENCE = re.compile(
    r"\s+(?P<prep>on|onto|from)\s+(?:(?P<article>the|a|an)\s+)?(?P<target>.+?)[.!?]*$",
    re.IGNORECASE,
)


def resolve_drop_surface(intent_text, items, actor_pos):
    """Return a supporting Thing or explain why placement cannot happen."""
    from engine.verb_resolver import detect_transfer_verb

    if detect_transfer_verb(intent_text) != "drop":
        return None, None
    match = _SURFACE_REFERENCE.search((intent_text or "").strip())
    if (not match or match["prep"].casefold() == "from"
            or match["target"].strip().casefold() in {"floor", "ground"}):
        return None, None
    return _resolve_item_surface(match, items, actor_pos, prefer_reachable=True)


def surface_names(surface):
    """Names for an instance and its generic furniture type."""
    profile = getattr(surface, "furniture_profile", "").replace("_", " ")
    names = {(surface.label or "").casefold(), surface.id.replace("_", " ").casefold()}
    if profile:
        names.update((profile, profile.rsplit(" ", 1)[-1]))
    return names - {""}


def _resolve_item_surface(match, items, actor_pos, *, prefer_reachable=False):
    from models.thing import CONSUMED

    article, name = match["article"], match["target"]
    name = name.strip().casefold().replace("_", " ")
    candidates = [
        item for item in (items or {}).values()
        if SUPPORTS_ITEMS in item.affordances and item.position is not None
        and item.holder is None and item.carry.location != CONSUMED
        and name in surface_names(item)
    ]
    if not candidates:
        return None, f"No available surface matches {name}."
    if prefer_reachable:
        reachable = [surface for surface in candidates if item_in_reach(surface, actor_pos)]
        if reachable:
            candidates = reachable
    if len(candidates) > 1 and (article or "").casefold() not in {"a", "an"}:
        labels = ", ".join(surface.label or surface.id for surface in candidates)
        return None, f"Ambiguous: Please be more explicit ({labels})"

    def distance(surface):
        return math.hypot(surface.position.x - actor_pos[0], surface.position.y - actor_pos[1])

    return min(candidates, key=lambda target: (distance(target), target.id)), None


def item_in_reach(item, actor_pos):
    return math.hypot(item.position.x - actor_pos[0], item.position.y - actor_pos[1]) <= 5


def _surface_position(surface):
    from models.space_time import Position

    pos = surface.position
    return Position(pos.x, pos.y, pos.z + surface.surface_height_ft)


def is_on_surface(thing, surface) -> bool:
    """Check the same world state that placement writes."""
    from models.thing import CONSUMED

    return (
        thing is not surface and surface.position is not None
        and SUPPORTS_ITEMS in surface.affordances and not surface.holder
        and surface.carry.location != CONSUMED and not thing.holder
        and thing.carry.location != CONSUMED
        and thing.position == _surface_position(surface)
        and (thing.zone or "").casefold() == (surface.zone or "").casefold()
    )


def place_on_surface(thing, surface) -> None:
    thing.position = _surface_position(surface)
    thing.zone = surface.zone


def split_surface_pickup_then_move(intent_text, items):
    """Expose the parsed clauses to the session's existing action handlers."""
    text = intent_text or ""
    if not {"and", "then"}.intersection(text.casefold().split()):
        return text, None
    from engine.latn_integration import build_context
    from engine.latn_resolver import split_surface_pickup_then_move as parse_clauses

    lexicon, adapter = build_context(items, {}, "")
    return parse_clauses(text, lexicon=lexicon, adapter=adapter)


def resolve_surface_pickup(intent_text, items, actor_pos):
    """Ground a pickup to Things actually placed on the named surface."""
    from engine.verb_resolver import _match_item, detect_transfer_verb

    text = split_surface_pickup_then_move(intent_text, items)[0].strip()
    if detect_transfer_verb(text) != "take":
        return None, None
    match = _SURFACE_REFERENCE.search(text)
    if not match:
        return None, None
    name = match["target"].strip().casefold().replace("_", " ")
    if name in {"floor", "ground"}:
        return None, None
    generic_name = re.sub(r"\s+\d+$", "", name)
    if match["prep"].casefold() == "from" and not any(
        SUPPORTS_ITEMS in item.affordances and {name, generic_name} & surface_names(item)
        for item in (items or {}).values()
    ):
        # "From" also introduces container and possession references.
        return None, None

    surface, error = _resolve_item_surface(match, items, actor_pos, prefer_reachable=True)
    if error:
        return None, error

    if match["prep"].casefold() == "on":
        from engine.latn_integration import build_context
        from engine.latn_resolver import resolve_pickup_on_surface

        lexicon, adapter = build_context(items, {}, "")
        item = resolve_pickup_on_surface(text, surface, lexicon=lexicon, adapter=adapter)
    else:
        candidates = {
            item.id: item for item in (items or {}).values()
            if item.pickable and is_on_surface(item, surface)
        }
        item = _match_item(text[:match.start()], candidates, None)
    if item is None:
        return None, f"There is no matching item to pick up on {surface.label or surface.id}."
    return item, None


def apply_manipulation(cs, verb: str, thing, *, items, actor_pos, actor_zone: str,
                       character_id: str, game_time, turn_num: int, drop_surface=None) -> ManipulationResult:
    """Apply a canonical manipulation verb to a kit ``thing``, mutating the
    loadout/scene and returning the narration side-effects. Re-materializes
    ``cs.things`` afterwards so its carry-state view stays fresh."""
    from engine import loadout
    res = ManipulationResult()
    handle = getattr(cs, "scene_handle", "") or getattr(
        getattr(cs, "character", None), "name", "") or character_id
    name = (
        getattr(thing, "label", None)
        or getattr(thing, "name", None)
        or getattr(thing, "id", "")
    )
    weapon = getattr(thing, "weapon", None)
    ts = f"{game_time.hour}:{game_time.minute:02d}" if game_time else f"t{turn_num}"
    thing_id = getattr(thing, "id", "")

    if not _is_accessible_possession(cs, thing):
        loadout.materialize_things(cs)
        return res

    if verb == "draw" and weapon is not None:
        log: list = []
        loadout.draw(cs, weapon, log)
        if log:
            res.log.append(f"[LOADOUT] {character_id}: " + ", ".join(log))
        res.applied = True
    elif verb == "sheathe" and weapon is not None:
        log = []
        loadout.sheathe(cs, weapon, log)
        if log:
            res.log.append(f"[LOADOUT] {character_id}: " + ", ".join(log))
        res.applied = True
    elif verb == "drop":
        if weapon is not None:
            _drop_weapon_to_ground(cs, weapon, items, actor_pos, actor_zone, character_id)
        else:
            armor = getattr(cs, "armor", None)
            if armor is not None and getattr(thing, "armor", None) is not None and armor.id == thing_id:
                cs.armor = None
                character = getattr(cs, "character", None)
                if character is not None and getattr(character, "ac", None) is not None:
                    character.ac = loadout.armor_class(character, cs.armor, cs.pack)
            _drop_pack_thing_to_ground(cs, thing, items, actor_pos, actor_zone, character_id)

        destination = f"on the ground in {(actor_zone or 'this zone').upper()}"
        if drop_surface is not None:
            place_on_surface(items[thing_id], drop_surface)
            destination = f"on {drop_surface.label or drop_surface.id}"
        res.log.append(
            f"[ITEM-TRANSFER] {character_id} drops {name} {destination}: "
            f"{handle} sets it down. Narrate the drop."
        )
        res.events.append((turn_num, f"{ts} | {handle} drops the {name} {destination}."))
        res.memory.append(f"Turn {turn_num}: you dropped your {name} {destination}.")
        res.applied = True
    elif verb == "hold" and weapon is None and thing_id:
        if loadout.hold_item(cs, thing_id):
            res.log.append(
                f"[ITEM] {character_id} holds {name}: {handle} takes it in hand. Narrate it."
            )
            res.events.append((turn_num, f"{ts} | {handle} takes up {name}."))
            res.memory.append(f"Turn {turn_num}: you took {name} in hand.")
            res.applied = True
    elif verb == "stow" and weapon is None and thing_id:
        if loadout.stow_item(cs, thing_id):
            carry = getattr(thing, "carry", None)
            if carry is not None:
                from models.thing import CARRIED
                carry.location = CARRIED
            res.log.append(
                f"[ITEM] {character_id} stows {name}: {handle} puts it away. Narrate it."
            )
            res.events.append((turn_num, f"{ts} | {handle} stows {name}."))
            res.memory.append(f"Turn {turn_num}: you put away {name}.")
            res.applied = True
    elif verb in ("eat", "drink"):
        # Consume a holdable consumable: it leaves play and its effects transfer
        # onto the character (heal / neurochemical nudge / satiety / status),
        # source-agnostic — a potion and a loaf run the same pipe.
        from engine import effects
        from models.thing import CONSUMED
        notes = effects.apply_thing_effects(cs, thing, consume_verb=verb)
        qty = int(getattr(thing, "quantity", 1) or 1)
        if qty > 1:
            thing.quantity = qty - 1           # deplete one from the stack; the rest remain
        else:
            loadout.stow_item(cs, thing_id)     # consumed things occupy no hand
            thing.carry.location = CONSUMED    # last one — used up, leaves the pack
            pack = getattr(cs, "pack", None)
            if pack is not None:
                cs.pack = [p for p in pack if p is not thing]
            inv = getattr(getattr(cs, "character", None), "inventory", None)
            if inv is not None and thing_id in inv:
                inv.remove(thing_id)
            thing.holder = None
        detail = (" (" + ", ".join(notes) + ")") if notes else ""
        pres, past = ("drinks", "drank") if verb == "drink" else ("eats", "ate")
        res.log.append(
            f"[ITEM] {character_id} {pres} {name}{detail}: {handle} uses it up. "
            f"Narrate it and any effect.")
        res.events.append((turn_num, f"{ts} | {handle} {pres} the {name}."))
        res.memory.append(f"Turn {turn_num}: you {past} the {name}{detail}.")
        res.applied = True
    elif verb == "wear":
        from models.thing import WORN
        if thing_id:
            loadout.stow_item(cs, thing_id)  # if it was in hand, free the hand
        if getattr(thing, "armor", None) is not None:
            cs.armor = thing.armor
            cs.pack = [p for p in (getattr(cs, "pack", None) or []) if p is not thing]
        else:
            carry = getattr(thing, "carry", None)
            if carry is not None:
                carry.location = WORN
        if getattr(getattr(cs, "character", None), "ac", None) is not None:
            cs.character.ac = loadout.armor_class(cs.character, cs.armor, cs.pack)
        res.log.append(
            f"[ITEM] {character_id} wears {name}: {handle} puts it on. Narrate it."
        )
        res.events.append((turn_num, f"{ts} | {handle} wears {name}."))
        res.memory.append(f"Turn {turn_num}: you put on {name}.")
        res.applied = True
    elif verb == "remove":
        from models.thing import CARRIED
        if getattr(thing, "armor", None) is not None:
            cs.armor = None
            carry = getattr(thing, "carry", None)
            if carry is not None:
                carry.location = CARRIED
            if thing not in (getattr(cs, "pack", None) or []):
                if getattr(cs, "pack", None) is None:
                    cs.pack = []
                cs.pack.append(thing)
        else:
            carry = getattr(thing, "carry", None)
            if carry is not None:
                carry.location = CARRIED
        if getattr(getattr(cs, "character", None), "ac", None) is not None:
            cs.character.ac = loadout.armor_class(cs.character, cs.armor, cs.pack)
        res.log.append(
            f"[ITEM] {character_id} removes {name}: {handle} takes it off. Narrate it."
        )
        res.events.append((turn_num, f"{ts} | {handle} removes {name}."))
        res.memory.append(f"Turn {turn_num}: you took off {name}.")
        res.applied = True

    loadout.materialize_things(cs)
    return res


def _drop_weapon_to_ground(cs, weapon, items, actor_pos, actor_zone: str,
                           character_id: str) -> None:
    """Take a kit weapon out of hand, remove it from the kit, and materialize a
    loose, pickable Thing where the character stands so it can be picked back up."""
    from engine import loadout
    from models.thing import IN_WORLD, Thing, derive_affordances
    from models.space_time import Position
    loadout.sheathe(cs, weapon)
    cs.weapons = [w for w in (getattr(cs, "weapons", None) or []) if w.id != weapon.id]
    inventory = getattr(getattr(cs, "character", None), "inventory", None)
    if inventory is not None and weapon.id in inventory:
        inventory.remove(weapon.id)
    ax, ay = float(actor_pos[0]), float(actor_pos[1])
    it = (items or {}).get(weapon.id) if items is not None else None
    if it is None:
        it = Thing(id=weapon.id, label=weapon.name,
                   description=f"A {weapon.name.lower()} lies where it was dropped.",
                   pickable=True, weapon=weapon,
                   position=Position(ax, ay), zone=actor_zone, holder=None)
        if items is not None:
            items[weapon.id] = it
    else:
        it.holder = None
        it.position = Position(ax, ay)
        it.zone = actor_zone
        it.weapon = weapon
        it.pickable = True
    it.carry.location = IN_WORLD
    it.carry.hands = 0
    derive_affordances(it)
    it.discovered_by.add(character_id)


def _drop_pack_thing_to_ground(cs, thing, items, actor_pos, actor_zone: str,
                               character_id: str) -> None:
    """Remove a non-weapon kit possession from the pack and place it in-world."""
    from engine import loadout
    from models.thing import IN_WORLD, derive_affordances
    from models.space_time import Position

    thing_id = getattr(thing, "id", "")
    if thing_id:
        loadout.stow_item(cs, thing_id)
    inventory = getattr(getattr(cs, "character", None), "inventory", None)
    if inventory is not None and thing_id in inventory:
        inventory.remove(thing_id)
    cs.pack = [p for p in (getattr(cs, "pack", None) or []) if p is not thing]
    ax, ay = float(actor_pos[0]), float(actor_pos[1])
    thing.holder = None
    thing.position = Position(ax, ay)
    thing.zone = actor_zone
    thing.carry.location = IN_WORLD
    thing.carry.hands = 0
    if items is not None and thing_id:
        items[thing_id] = thing
    derive_affordances(thing)
    thing.discovered_by.add(character_id)
