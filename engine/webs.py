"""Persistent silk items shared by narrated scenes and offline creature experiments.

Contact volumes are axis-aligned, floor-relative boxes in WEBS.md. Connected
intact boxes conduct contact information. They are not opaque or automatically
restraining. Dynamic HP is stored in Thing.state for ordinary item persistence.
"""
import json
import math
from pathlib import Path
from models.space_time import Position


def has_feature(character, name):
    features = getattr(character, "features", ()) or ()
    return name.lower() in str(features).lower()


def attach_webs(path, items, geometry):
    """Attach authored mechanical data to existing scene items; fail on bad data."""
    path = Path(path)
    if not path.exists():
        return
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in path.read_text().splitlines() if line.strip().startswith("|")]
    if len(rows) < 2:
        raise ValueError(f"No web table in {path}")
    header = rows[0]
    required = ["id", "owner", "x_min", "y_min", "x_max", "y_max", "z_min", "z_max", "hp"]
    if header != required:
        raise ValueError(f"Unexpected web table columns in {path}")
    seen = set()
    for row in rows[2:]:
        if len(row) != len(header):
            raise ValueError("Malformed web row")
        entry = dict(zip(header, row));key = entry["id"]
        if key not in items or key in seen:
            raise ValueError(f"Missing or duplicate web item {key}")
        seen.add(key)
        values = [float(entry[k]) for k in required[2:]]
        x0,y0,x1,y1,z0,z1,hp = values
        if not all(math.isfinite(v) for v in values) or x0 >= x1 or y0 >= y1 or z0 < 0 or z0 >= z1 or hp <= 0:
            raise ValueError(f"Invalid web dimensions/HP: {key}")
        points = [Position(x,y) for x in (x0+.01,x1-.01) for y in (y0+.01,y1-.01)]
        if not all(geometry.zone_at(p) for p in points):
            raise ValueError(f"Web {key} extends outside authored zones")
        floors = [geometry.floor_z_at(p) for p in points]
        if max(floors)-min(floors) > .01:
            raise ValueError("Web boxes currently require a flat floor")
        item = items[key]
        if item.position is None or not (x0 <= item.position.x <= x1 and y0 <= item.position.y <= y1):
            raise ValueError(f"Web item placement outside its volume: {key}")
        item.state.update({"web_bounds":json.dumps([x0,y0,x1,y1,z0+floors[0],z1+floors[0]]),
                           "web_owner":entry["owner"],"web_hp":str(hp),"web_max_hp":str(hp)})


def live_webs(items):
    return {key:item for key,item in (items or {}).items()
            if "web_bounds" in item.state and float(item.state.get("web_hp",0)) > 0
            and item.holder is None}


def _bounds(item):
    return json.loads(item.state["web_bounds"])


def _overlap(a,b):
    return all(max(a[lo],b[lo]) <= min(a[hi],b[hi]) + 1e-8
               for lo,hi in ((0,2),(1,3),(4,5)))


def _touching(point, item, body_height=0):
    x0,y0,x1,y1,z0,z1 = _bounds(item)
    return x0 <= point.x <= x1 and y0 <= point.y <= y1 and point.z <= z1 and point.z+body_height >= z0


def contacts(observer_id, geometry, positions, active, characters, items, *, heights=None, body_heights=None):
    """Only current silk contacts; never expose race, HP, identity or intent.

    Track ids are mechanical handles, consistent with structured visual senses.
    Output is deliberately coarse (5 ft/45 degrees), with no target body shape.
    No transmission across a destroyed/disconnected patch or to an airborne actor.
    """
    if observer_id not in positions or not has_feature(characters[observer_id].character,"web sense"):
        return []
    from engine.sensory import floor_relative_position
    heights = heights or {};body_heights = body_heights or {}
    webs = live_webs(items)
    point = floor_relative_position(geometry,positions[observer_id],heights.get(observer_id,0))
    reached = {key for key,item in webs.items() if _touching(point,item,body_heights.get(observer_id,0))}
    frontier = list(reached)
    while frontier:
        key = frontier.pop()
        for other,item in webs.items():
            if other not in reached and _overlap(_bounds(webs[key]),_bounds(item)):
                reached.add(other);frontier.append(other)
    result = []
    for cid in sorted(active):
        if cid == observer_id or cid not in positions or characters[cid].character.current_hp <= 0:
            continue
        target = floor_relative_position(geometry,positions[cid],heights.get(cid,0))
        if not any(_touching(target,webs[key],body_heights.get(cid,0)) for key in reached):
            continue
        result.append({"track_id":cid,"modality":"web","range_ft":round(point.distance_to(target)/5)*5,
                       "bearing_deg":round(math.degrees(math.atan2(target.y-point.y,target.x-point.x))/45)*45 % 360,
                       "elevation_angle_deg":None})
    return result


def damage_web(item, amount, damage_type="slashing"):
    if not math.isfinite(amount) or amount < 0 or "web_bounds" not in item.state:
        raise ValueError("Web damage requires a web and finite nonnegative damage")
    amount = 0 if damage_type in ("bludgeoning","poison","psychic") else amount*(2 if damage_type=="fire" else 1)
    before = float(item.state["web_hp"])
    item.state["web_hp"] = str(max(0,before-amount))
    return before-float(item.state["web_hp"])


def repair_web(item, amount, actor_id):
    if not math.isfinite(amount) or amount <= 0 or "web_bounds" not in item.state:
        raise ValueError("Repair requires a web and positive finite amount")
    if item.state["web_owner"] != actor_id:
        raise ValueError("Only the owning spider can repair this web")
    before = float(item.state["web_hp"])
    item.state["web_hp"] = str(min(float(item.state["web_max_hp"]),before+amount))
    return float(item.state["web_hp"])-before


def _segment_interval(start,end,bounds):
    lo,hi = 0.,1.
    for axis,(lower,upper) in enumerate(((0,2),(1,3),(4,5))):
        delta = end[axis]-start[axis]
        if abs(delta) < 1e-10:
            if not bounds[lower] <= start[axis] <= bounds[upper]:
                return None
        else:
            a = (bounds[lower]-start[axis])/delta;b = (bounds[upper]-start[axis])/delta
            lo = max(lo,min(a,b));hi = min(hi,max(a,b))
            if hi <= lo:
                return None
    return lo,hi


def limit_movement(character, origin, destination, budget, geometry, items, *, height=0):
    """Spend 2 feet of budget per foot inside intact silk, 1 elsewhere.

    Endpoint z follows the local floor; only linear/flat paths are represented.
    Web Walker ignores silk costs. Geometry/barrier checks still follow this.
    """
    from engine.sensory import floor_relative_position
    start = floor_relative_position(geometry,origin,height)
    end = floor_relative_position(geometry,destination,height)
    distance = start.horizontal_distance_to(end)
    if distance < 1e-9:
        return destination
    intervals = [] if has_feature(character,"web walker") else [
        interval for item in live_webs(items).values()
        if (interval := _segment_interval((start.x,start.y,start.z),(end.x,end.y,end.z),_bounds(item))) is not None]
    breaks = sorted({0.,1.,*(t for interval in intervals for t in interval)})
    available = max(0,budget)
    for left,right in zip(breaks,breaks[1:]):
        middle = (left+right)/2
        multiplier = 2 if any(a <= middle <= b for a,b in intervals) else 1
        cost = (right-left)*distance*multiplier
        if cost > available:
            t = left+available/(distance*multiplier)
            return (start.x+t*(end.x-start.x),start.y+t*(end.y-start.y),"")
        available -= cost
    return destination
