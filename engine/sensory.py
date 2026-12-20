"""Structured contacts with optional floor-relative 3D ranges; planar occlusion."""
import math

from models.senses import resolve_senses
from models.space_time import Position


def floor_relative_position(geometry, xy, height_above_floor_ft=0.0):
    """Convert authored height to scene-local elevation without changing storage."""
    planar = Position(xy[0], xy[1])
    floor = geometry.floor_z_at(planar) if geometry is not None else 0.0
    return Position(planar.x, planar.y, floor + height_above_floor_ft)


def classify_contact(observer, target, geometry, visual_ft, nonvisual_ft):
    """Shared detection predicate; nonvisual range currently ignores occlusion."""
    distance = observer.distance_to(target)
    # Occlusion remains the existing planar model; only range becomes 3D.
    sees = geometry.can_see(
        Position(observer.x, observer.y), Position(target.x, target.y)
    ) and distance <= visual_ft
    sensed = not sees and nonvisual_ft > 0 and distance <= nonvisual_ft
    return sees, sensed


def observe_contacts(observer_id, geometry, positions, active, characters, *, heights=None, items=None, body_heights=None):
    """Return only detected contacts, never hidden target coordinates/health.

    Stable IDs are experimental tracking handles. Range is rounded as in the
    existing prose perception. Visual bearing is quantized in world axes;
    nonvisual contacts carry no bearing. This models existing omnidirectional
    perception, not eight cameras, web sensing, or acoustic propagation.
    Supplying heights opts into floor-relative 3D distance; omission preserves
    legacy planar range. Occlusion remains horizontal in both cases.
    """
    own = positions[observer_id]
    point = (
        floor_relative_position(geometry, own, heights.get(observer_id, 0.0))
        if heights is not None else Position(own[0], own[1])
    )
    character = characters[observer_id].character
    senses = resolve_senses(
        race=character.race, senses=getattr(character,"senses",None), features=getattr(character,"features",None),
    )
    ambient = geometry.ambient_sight_range(own[2])
    visual = math.inf if ambient is None else max(ambient, senses.darkvision_ft)
    contacts = []
    for cid in sorted(positions):
        if cid == observer_id or cid not in active:
            continue
        other = positions[cid]
        target = (
            floor_relative_position(geometry, other, heights.get(cid, 0.0))
            if heights is not None else Position(other[0], other[1])
        )
        sees, sensed = classify_contact(
            point, target, geometry, visual, senses.nonvisual_range_ft,
        )
        if not (sees or sensed):
            continue
        distance = point.distance_to(target)
        contacts.append({
            "track_id": cid,
            "modality": "vision" if sees else "nonvisual",
            "range_ft": round(distance / 5) * 5,
            "elevation_angle_deg": (
                round(math.degrees(math.atan2(
                    target.z-point.z, point.horizontal_distance_to(target)
                )) / 15) * 15 if sees else None
            ),
            "bearing_deg": (
                (round(math.degrees(math.atan2(target.y-point.y, target.x-point.x)) / 15) * 15) % 360
                if sees else None
            ),
        })
    if items:
        from engine.webs import contacts as web_contacts
        contacts.extend(web_contacts(observer_id,geometry,positions,active,characters,items,
                                     heights=heights,body_heights=body_heights))
    return {
        "contacts": contacts,
        "self": {
            "hp": character.current_hp,
            **({"height_above_floor_ft": heights.get(observer_id, 0.0)} if heights is not None else {}),
        },
    }
