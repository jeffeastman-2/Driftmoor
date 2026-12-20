"""Driftmoor web play — play a scene in the browser (Phase 2, replaces Telegram).

Runs a scene in-process with the human player's I/O bridged to a web page via the
web transport: a streaming narration log and the live fog-of-war map, with an
input box for stating intent (and asking the DM questions). NPCs run on their
LLMs as usual.

    python web_play.py [SCENE] [--player gilthaness] [--turns N] [--port 8080]

Needs the scene's model backend reachable (e.g. local Ollama for gemma4), same
as run_scene.py. Starts a fresh run each launch.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from env_boot import load_project_dotenv

load_project_dotenv()  # provider keys / env, same as run_scene

from engine.md_loader import configure_from_md, configure_from_place_path  # noqa: E402
from engine.session import (  # noqa: E402
    run_session, _clean_spoken_output, load_resume_state,
    restore_item_ownership,
)
from engine.map_renderer import render_turn_slider_html  # noqa: E402
from engine import web_transport                         # noqa: E402


def _turn_entries(checkpoint_dir: Path, player_id: str | None = None) -> list[dict]:
    """Per-turn transcript, including the human player's submitted actions."""
    out: list[dict] = []
    for f in checkpoint_dir.glob("day1_*.json"):
        if f.stem.endswith("transcript"):
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        lines = []
        for cr in data.get("character_results", []):
            cid = cr.get("character_id", "?")
            prose = ((cr.get("narration") or {}).get("prose") or "").strip()
            output = cr.get("output") or {}
            spoken = _clean_spoken_output(output.get("spoken") or "")
            # Unquoted browser input is stored as an action, not speech. Keep
            # that original text in the durable transcript for the human
            # player; otherwise a reload shows only the DM's half of play.
            action = (output.get("action") or "").strip() if cid == player_id else ""
            if prose or spoken or action:
                lines.append({"cid": cid, "prose": prose,
                              "spoken": spoken, "action": action})
        if lines:
            out.append({"turn": int(data.get("turn", 0)), "lines": lines})
    out.sort(key=lambda e: e["turn"])
    return out


def _latest_web_checkpoint_dir(scene: str, root: Path = Path("runtime/state")) -> Path | None:
    """Newest timestamped web run for ``scene`` that contains checkpoints."""
    candidates = [
        path for path in root.glob(f"*__web__/{scene}")
        if path.is_dir() and any(path.glob("*.json"))
    ]
    return max(candidates, key=lambda path: path.parent.name, default=None)


def _latest_checkpoint_data(checkpoint_dir: Path, *, player_id: str | None = None) -> dict:
    """Checkpoint with the greatest engine turn number."""
    records = []
    for path in checkpoint_dir.glob("*.json"):
        if path.stem.endswith("transcript"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if player_id is not None and player_id not in (data.get("current_positions") or {}):
                continue
            records.append((int(data.get("turn", 0)), path.name, data))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return max(records, key=lambda record: (record[0], record[1]))[2] if records else {}


def _player_resume_checkpoint(checkpoint_dir: Path, latest: dict, player_id: str, *, records=None) -> dict:
    """Recover from older runs whose last scene transition lost the player."""
    positions = latest.get("current_positions")
    if (not isinstance(positions, dict) or player_id in positions
            or player_id in (latest.get("hp") or {})):
        return latest
    if records is None:
        previous = _latest_checkpoint_data(checkpoint_dir, player_id=player_id)
    else:
        previous = next((turn for turn in reversed(records)
                         if player_id in (turn.get("current_positions") or {})), {})
    if (previous.get("scene_place_path")
            and previous["scene_place_path"] != latest.get("scene_place_path")):
        return previous
    return latest


def _visited_place_paths(checkpoint_dir: Path, current: str, player_id: str | None = None, *, records=None) -> set[str]:
    """Place paths recorded in this viewer's durable session history."""
    visited = {current.strip("/")}
    if records is None:
        records = []
        for path in checkpoint_dir.glob("day*.json"):
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                continue
    for data in records:
        positions = data.get("current_positions")
        if player_id is not None and isinstance(positions, dict) and player_id not in positions:
            continue
        place = str(data.get("scene_place_path") or "").strip("/")
        if place:
            visited.add(place)
    return visited


def _resume_place_path(scene: str, checkpoint: dict) -> str:
    """Current authored place, including inference for pre-metadata saves."""
    authored = str(checkpoint.get("scene_place_path") or "").strip().strip("/")
    if authored:
        return authored
    if scene != "driftmoor":
        return ""
    active = set(checkpoint.get("active_characters") or [])
    nonplayers = active - {"gilthaness"}
    if not nonplayers:
        return "places/driftmoor"
    matches = []
    root = Path("scenario/places/driftmoor")
    for place_file in root.rglob("PLACE.md"):
        text = place_file.read_text(encoding="utf-8")
        residents = set(re.findall(r"^###\s+([a-z0-9_]+)\s*$", text, re.MULTILINE))
        score = len(nonplayers & residents)
        if score and nonplayers <= residents:
            rel = place_file.parent.relative_to(Path("scenario")).as_posix()
            matches.append((score, len(place_file.parts), rel))
    return max(matches, default=(0, 0, "places/driftmoor"))[2]


def _item_icon(label: str, authored: str = "") -> str:
    from engine.item_icons import item_icon
    return item_icon(label, authored)


# Words that mark a possession as WORN (vs merely carried). (An "Ingested"
# bucket may join these someday.)
_WORN_KEYWORDS = (
    "armor", "mail", "plate", "cloak", "boots", "gauntlet", "helm", "helmet",
    "bracer", "bracelet", "amulet", "ring", "robe", "belt", "pendant",
    "necklace", "shield", "vestment", "circlet", "worn",
)


def _is_worn(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in _WORN_KEYWORDS)


def _player_inventory(cs, items: dict | None) -> dict:
    """The player's current possessions and vitals from the live character:
    ``{"hand": [...], "worn": [...], "carried": [...], "purse": str,
    "hp": "current/max", "ac": int|None}`` (each gear entry {icon, label}).
    Read live so it's current even at turn 0. Wielded weapons + held items
    are in hand; armor and worn gear (by keyword) are worn; everything else
    carried — non-wielded weapons, tools, kits, picked-up scene items. HP/AC
    live in the persistent sidebar instead of the turn prompt, since the
    latter is otherwise omitted for the web transport."""
    if cs is None:
        return {"hand": [], "worn": [], "carried": [], "purse": "",
                "hp": "", "ac": None}
    char = getattr(cs, "character", None)
    weapons = list(getattr(cs, "weapons", None) or [])
    weapon_ids = {w.id for w in weapons}
    weapon_names = [w.name.lower() for w in weapons if getattr(w, "name", "")]
    wielded = set(getattr(cs, "wielded", None) or [])
    held = list(getattr(cs, "held_items", None) or [])
    held_set = set(held)
    inv = list(getattr(char, "inventory", None) or [])
    equipment = list(getattr(char, "equipment", None) or [])
    armor = getattr(cs, "armor", None)
    pack = list(getattr(cs, "pack", None) or [])
    pack_by_id = {getattr(p, "id", ""): p for p in pack}

    def item_chip(iid: str) -> dict:
        it = (items or {}).get(iid)
        if it is None:
            it = pack_by_id.get(iid)
        label = ((getattr(it, "label", "") or "").strip()
                 or (getattr(it, "name", "") or "").strip()   # e.g. bought "Bolts (20)"
                 or iid.replace("_", " "))
        return {"icon": _item_icon(label, getattr(it, "emoji", "")), "label": label}

    def gear_chip(text: str) -> dict:
        label = re.sub(r"\s*\([^)]*\)", "", text).strip()  # drop "(1d8 piercing)"
        return {"icon": _item_icon(label), "label": label}

    def content_chip(content_id: str, qty: int) -> dict:
        it = (items or {}).get(content_id)
        label = ((getattr(it, "label", "") or "").strip()
                 or (getattr(it, "name", "") or "").strip()
                 or content_id.replace("_", " "))
        if qty > 1:
            label = f"{label} ×{qty}"
        return {"icon": _item_icon(label), "label": label}

    hand: list[dict] = []
    worn: list[dict] = []
    carried: list[dict] = []
    seen_content_ids: set[str] = set()
    for w in weapons:                      # wielded -> in hand; else carried
        chip = {"icon": _item_icon(w.name), "label": w.name}
        (hand if w.id in wielded else carried).append(chip)
    for iid in held:                       # held non-weapon gear (e.g. a torch)
        hand.append(item_chip(iid))
    worn_labels: set[str] = set()
    if armor is not None and getattr(armor, "name", ""):  # structured armor
        worn.append({"icon": _item_icon(armor.name), "label": armor.name})
        worn_labels.add(armor.name.lower())
    for iid in inv:                        # carried scene gear not in hand
        if iid in weapon_ids or iid in held_set:
            continue                       # already shown as a weapon / in hand
        it = (items or {}).get(iid) or pack_by_id.get(iid)
        chip = item_chip(iid)
        state = getattr(getattr(it, "carry", None), "location", "")
        from models.thing import WORN
        (worn if state == WORN else carried).append(chip)
    # Free-text possessions from the character sheet: worn (armor, trinkets) vs
    # carried (tools, kits). Skip entries that just restate a weapon, or an
    # armor already covered by the structured armor above.
    for entry in equipment:
        low = entry.lower()
        if any(wn and wn in low for wn in weapon_names):
            continue
        chip = gear_chip(entry)
        if chip["label"].lower() in worn_labels:
            continue
        (worn if _is_worn(entry) else carried).append(chip)
    inv_set = set(inv)
    for prov in pack:   # food, drink, tools, wearables
        from models.thing import WORN
        if getattr(prov, "id", "") in held_set:
            continue
        # A bought/taken item lives in BOTH char.inventory (rendered by the `inv`
        # loop above) and the pack (so use/eat/drink can reach it). Render it once
        # -- skip here if the `inv` loop already showed it.
        if getattr(prov, "id", "") in inv_set:
            continue
        parent_container_id = getattr(prov, "parent_container_id", "")
        if parent_container_id and parent_container_id not in held_set:
            continue
        if parent_container_id:
            seen_content_ids.add(getattr(prov, "id", ""))
        label = getattr(prov, "label", None) or getattr(prov, "id", "")
        qty = int(getattr(prov, "quantity", 1) or 1)
        if qty > 1:
            label = f"{label} ×{qty}"
        chip = {"icon": _item_icon(label, getattr(prov, "emoji", "")), "label": label}
        state = getattr(getattr(prov, "carry", None), "location", "")
        (worn if state == WORN else carried).append(chip)

    # Held scene-item containers may author their own contents directly; surface
    # those contents only while the container is in hand, matching the pack rule.
    for iid in held:
        it = (items or {}).get(iid)
        for content_id, qty in (getattr(it, "contents", None) or []):
            if content_id in seen_content_ids:
                continue
            seen_content_ids.add(content_id)
            carried.append(content_chip(content_id, int(qty or 1)))
    from models.currency import format_coins
    purse_cp = getattr(char, "purse_cp", 0) or 0
    max_hp = getattr(char, "hp", None)
    hp_text = ""
    if max_hp is not None:
        current_hp = getattr(char, "current_hp", max_hp)
        hp_text = f"{current_hp}/{max_hp}"
    ac = getattr(char, "ac", None)
    extensions = getattr(getattr(cs, "condition", None), "extensions", {})
    needs = {kind: f"{extensions[kind]:.0%}" for kind in ("hunger", "thirst")
             if kind in extensions}
    return {"hand": hand, "worn": worn, "carried": carried,
            "purse": format_coins(purse_cp) if purse_cp else "",
            "hp": hp_text, "ac": ac, **needs}


_NAME_TITLES = {"sister", "brother", "father", "mother", "lord", "lady",
                "the", "of", "ser", "sir", "captain"}


def _rt(app: web.Application) -> dict:
    """Mutable runtime state container (safe to mutate post-startup)."""
    return app["runtime"]


def _highlight_names(characters) -> list[str]:
    """Names of every player and monster to highlight in the log — each
    character's id tokens plus the distinctive words of its name (titles
    dropped). Lower-cased and de-duped; matched case-insensitively client-side,
    longest first so multi-word names (e.g. "giant spider") win over a token."""
    names: set[str] = set()
    for cid, cs in (characters or {}).items():
        names.add(cid.replace("_", " "))
        for tok in cid.split("_"):
            if len(tok) >= 4:
                names.add(tok)
        nm = getattr(getattr(cs, "character", None), "name", "") or ""
        for tok in nm.replace(",", " ").split():
            t = tok.strip()
            if len(t) >= 4 and t.lower() not in _NAME_TITLES:
                names.add(t)
    return sorted({n.lower() for n in names if n.strip()}, key=len, reverse=True)


async def handle_index(request: web.Request) -> web.Response:
    rt = _rt(request.app)
    scene = rt["scene"].replace("_", " ").title()
    names = _highlight_names(rt["config"].characters)
    # Build the highlight regex source in Python (re.escape + json.dumps handle
    # all escaping) so the page JS needs no fragile backslash literals.
    pattern = (r"\b(" + "|".join(re.escape(n) for n in names) + r")\b") if names else ""
    page = (_PAGE.replace("__TITLE__", scene)
            .replace("__NAME_PATTERN__", json.dumps(pattern)))
    # no-cache so a new run never serves a stale page from a previous version
    # (e.g. an older inventory bar that didn't know the Worn/Carried groups).
    return web.Response(text=page, content_type="text/html",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


async def handle_map(request: web.Request) -> web.Response:
    # no-cache so the iframe's periodic reload always gets the freshly-rendered
    # map (with the latest mid-turn positions), never a stale cached copy.
    headers = {"Cache-Control": "no-cache, no-store, must-revalidate"}
    rt = _rt(request.app)
    f = request.app["checkpoint_dir"] / f"{rt['scene']}_map.html"
    if not f.exists():
        return web.Response(text="<p>No map yet — waiting for the first turn…</p>",
                            content_type="text/html", headers=headers)
    return web.Response(text=f.read_text(encoding="utf-8"),
                        content_type="text/html", headers=headers)


async def handle_input(request: web.Request) -> web.Response:
    data = await request.json()
    text = (data.get("text") or "").strip()
    if text:
        web_transport.submit_inbound(request.app["player"], text)
    return web.json_response({"ok": True})


def _rewrite_geometry_coordinates(
    text: str, coordinates: dict[str, tuple[float, float]]
) -> str:
    """Rewrite matching x/y cells in the Landmarks and Items tables."""
    for heading in ("Landmarks", "Items"):
        match = re.search(
            rf"(##\s+{heading}\b.*?)(?=\n##\s+|\Z)", text, re.DOTALL
        )
        if not match:
            continue
        section = match.group(1)

        def replace_row(row_match: re.Match) -> str:
            name = row_match.group(2).strip()
            if name not in coordinates:
                return row_match.group(0)
            x, y = coordinates[name]
            return (
                f"{row_match.group(1)}{x:g}{row_match.group(3)}"
                f"{y:g}{row_match.group(4)}"
            )

        updated = re.sub(
            r"^(\|\s*([^|]+?)\s*\|\s*)[-+0-9.]+(\s*\|\s*)"
            r"[-+0-9.]+(\s*\|.*)$",
            replace_row, section, flags=re.MULTILINE,
        )
        text = text[:match.start(1)] + updated + text[match.end(1):]
    return text


def _rewrite_landmark_coordinates(text: str, coordinates: dict[str, tuple[float, float]]) -> str:
    """Backward-compatible name for geometry target coordinate rewriting."""
    return _rewrite_geometry_coordinates(text, coordinates)


def _rewrite_initial_positions(
    text: str, coordinates: dict[str, tuple[float, float]]
) -> str:
    """Rewrite matching rows in PLACE.md's Initial Positions table."""
    match = re.search(
        r"(##\s+Initial Positions\b.*?)(?=\n##\s+|\Z)", text, re.DOTALL
    )
    if not match:
        return text
    section = match.group(1)

    def replace_row(row: re.Match) -> str:
        char_id = row.group(2).strip()
        if char_id not in coordinates:
            return row.group(0)
        x, y = coordinates[char_id]
        return f"{row.group(1)}{x:g}{row.group(3)}{y:g}{row.group(4)}"

    updated = re.sub(
        r"^(\|\s*([^|]+?)\s*\|\s*)[-+0-9.]+(\s*\|\s*)"
        r"[-+0-9.]+(\s*\|.*)$",
        replace_row, section, flags=re.MULTILINE,
    )
    return text[:match.start(1)] + updated + text[match.end(1):]


def _rewrite_routes(text: str, routes: list[dict]) -> str:
    """Replace authored Routes rows with validated editor coordinates."""
    match = re.search(r"(##\s+Routes\b.*?)(?=\n##\s+|\Z)", text, re.DOTALL)
    if not match:
        return text
    section = match.group(1)
    by_name = {route["name"]: route for route in routes}

    def replace_row(row: re.Match) -> str:
        name = row.group(2).strip()
        route = by_name.get(name)
        if route is None:
            return row.group(0)
        vertices = " ".join(f"({x:g},{y:g})" for x, y in route["vertices"])
        return f"{row.group(1)}{vertices} {row.group(3)}"

    updated = re.sub(
        r"^(\|\s*([^|]+?)\s*\|\s*[^|]+?\s*\|\s*)[^|]+(\|\s*)$",
        replace_row, section, flags=re.MULTILINE,
    )
    return text[:match.start(1)] + updated + text[match.end(1):]


def _geometry_stamp(app: web.Application) -> tuple[str, int, int] | None:
    """Return a cheap identity for the active runtime geometry file."""
    cfg = _rt(app)["config"]
    path = Path(cfg.geometry_path).resolve()
    try:
        stat = path.stat()
    except OSError:
        return None
    return str(path), stat.st_mtime_ns, stat.st_size


def _reload_geometry_from_disk(app: web.Application) -> None:
    """Reload only geometry, preserving the running scene and party state."""
    cfg = _rt(app)["config"]
    sg = getattr(cfg, "scene_geometry", None)
    if sg is None or not getattr(sg, "place_path", ""):
        raise ValueError("no active place to refresh")
    fresh_cfg = configure_from_place_path(sg.place_path, game_time=cfg.game_time)
    sg.reload_from(fresh_cfg.scene_geometry)
    app["geometry_stamp"] = _geometry_stamp(app)
    _render_map(app)


async def handle_refresh_geometry(request: web.Request) -> web.Response:
    """Re-parse the active GEOMETRY.md without resetting gameplay state."""
    try:
        _reload_geometry_from_disk(request.app)
    except Exception as exc:  # noqa: BLE001 — surface the parse error to the editor
        raise web.HTTPBadRequest(text=f"failed to reload geometry: {exc}") from None
    return web.json_response({"ok": True})


async def handle_map_visuals(request: web.Request) -> web.Response:
    """Persist validated overlay edits for only the currently loaded place."""
    data = await request.json()
    raw_records = data.get("visuals")
    raw_npcs = data.get("npc_positions", [])
    if not isinstance(raw_records, list) or len(raw_records) > 200:
        raise web.HTTPBadRequest(text="visuals must be a list")
    if not isinstance(raw_npcs, list) or len(raw_npcs) > 200:
        raise web.HTTPBadRequest(text="npc_positions must be a list")
    if not raw_records and not raw_npcs:
        raise web.HTTPBadRequest(text="nothing to save")

    cfg = _rt(request.app)["config"]
    geometry_path = Path(cfg.geometry_path).resolve()
    place_dir = geometry_path.parent
    place_path = place_dir / "PLACE.md"
    geometry_text = geometry_path.read_text(encoding="utf-8")
    landmark_names = set(getattr(cfg.scene_geometry, "landmarks", {}) or {})
    item_names: set[str] = set()
    items_section = re.search(
        r"##\s+Items\b(.*?)(?=\n##\s+|\Z)", geometry_text, re.DOTALL
    )
    if items_section:
        item_names = {
            match.group(1).strip()
            for match in re.finditer(r"^\|\s*([^|]+?)\s*\|", items_section.group(1), re.MULTILINE)
            if match.group(1).strip().lower() not in {"id", "---"}
        }
    visual_targets = landmark_names | item_names
    records: list[dict] = []
    coordinates: dict[str, tuple[float, float]] = {}
    for raw in raw_records:
        if not isinstance(raw, dict):
            raise web.HTTPBadRequest(text="invalid visual record")
        rec = {key: str(raw.get(key, "")).strip() for key in
               ("id", "asset", "target", "layer")}
        if not re.fullmatch(r"[a-z0-9_.-]+", rec["id"]):
            raise web.HTTPBadRequest(text="invalid visual id")
        if not re.fullmatch(r"[a-zA-Z0-9_./-]+\.(?:svg|png|webp)", rec["asset"]):
            raise web.HTTPBadRequest(text="invalid visual asset")
        asset_path = (place_dir / rec["asset"]).resolve()
        driftmoor_root = next(
            (parent for parent in (place_dir, *place_dir.parents)
             if parent.name == "driftmoor"),
            place_dir,
        )
        if not asset_path.is_relative_to(driftmoor_root) or not asset_path.is_file():
            raise web.HTTPBadRequest(text="visual asset is outside Driftmoor or missing")
        if rec["target"] not in visual_targets:
            raise web.HTTPBadRequest(text=f"unknown visual target: {rec['target']}")
        if not re.fullmatch(r"[a-z0-9_.-]+", rec["layer"]):
            raise web.HTTPBadRequest(text="invalid visual layer")
        try:
            for key in ("x", "y", "width", "height", "rotation"):
                rec[key] = float(raw[key])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="invalid visual coordinates") from None
        if not all(math.isfinite(rec[key]) for key in ("x", "y", "width", "height", "rotation")):
            raise web.HTTPBadRequest(text="non-finite visual coordinates")
        if not (0.05 <= rec["width"] <= 1000 and 0.05 <= rec["height"] <= 1000):
            raise web.HTTPBadRequest(text="visual size is out of range")
        coordinates[rec["target"]] = (rec["x"], rec["y"])
        records.append(rec)

    authored_positions = set()
    from engine.world_db import authored_document_exists, read_authored_text
    place_text = (
        read_authored_text(place_path)
        if authored_document_exists(place_path) or place_path.is_file() else ""
    )
    initial_section = re.search(
        r"##\s+Initial Positions\b(.*?)(?=\n##\s+|\Z)", place_text, re.DOTALL
    )
    if initial_section:
        authored_positions = {
            m.group(1).strip()
            for m in re.finditer(r"^\|\s*([^|]+?)\s*\|", initial_section.group(1), re.MULTILINE)
            if m.group(1).strip().lower() not in {"character", "---"}
        }
    npc_coordinates: dict[str, tuple[float, float]] = {}
    for raw in raw_npcs:
        if not isinstance(raw, dict):
            raise web.HTTPBadRequest(text="invalid NPC position")
        char_id = str(raw.get("id", "")).strip()
        cs = (getattr(cfg, "characters", None) or {}).get(char_id)
        char_type = getattr(getattr(cs, "character", None), "character_type", "")
        if char_id not in authored_positions or char_type == "player":
            raise web.HTTPBadRequest(text=f"unknown editable NPC: {char_id}")
        try:
            x, y = float(raw["x"]), float(raw["y"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="invalid NPC coordinates") from None
        if not math.isfinite(x) or not math.isfinite(y):
            raise web.HTTPBadRequest(text="non-finite NPC coordinates")
        npc_coordinates[char_id] = (x, y)

    lines = [
        f"# VISUALS.md — {place_dir.name.replace('_', ' ').title()} Map Overlays", "",
        "| id | asset | target | x | y | width | height | rotation | layer |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for rec in records:
        lines.append(
            f"| {rec['id']} | {rec['asset']} | {rec['target']} | "
            f"{rec['x']:g} | {rec['y']:g} | {rec['width']:g} | "
            f"{rec['height']:g} | {rec['rotation']:g} | {rec['layer']} |")

    updated_geometry = _rewrite_geometry_coordinates(geometry_text, coordinates)
    if records:
        (place_dir / "VISUALS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        geometry_path.write_text(updated_geometry, encoding="utf-8")
    if npc_coordinates:
        place_path.write_text(
            _rewrite_initial_positions(place_text, npc_coordinates), encoding="utf-8"
        )

    # Keep the live in-memory geometry consistent immediately; a full place
    # reload is not required for subsequent map regeneration in this session.
    for name, (x, y) in coordinates.items():
        if name in cfg.scene_geometry.landmarks:
            cfg.scene_geometry.landmarks[name] = type(
                cfg.scene_geometry.landmarks[name]
            )(x, y)
        thing = (getattr(cfg, "items", None) or {}).get(name)
        if thing is not None and getattr(thing, "position", None) is not None:
            thing.position = type(thing.position)(x, y)
    for char_id, (x, y) in npc_coordinates.items():
        current = cfg.scene_geometry.starting_positions[char_id]
        cfg.scene_geometry.starting_positions[char_id] = type(current)(x, y, current.z)
    _render_map(request.app)
    return web.json_response({
        "ok": True, "saved": len(records), "npcs_saved": len(npc_coordinates)
    })


async def handle_map_routes(request: web.Request) -> web.Response:
    """Persist draggable regional route vertices to the active GEOMETRY.md."""
    data = await request.json()
    raw_routes = data.get("routes")
    if not isinstance(raw_routes, list) or not raw_routes or len(raw_routes) > 50:
        raise web.HTTPBadRequest(text="routes must be a non-empty list")

    cfg = _rt(request.app)["config"]
    geometry_path = Path(cfg.geometry_path).resolve()
    geometry_text = geometry_path.read_text(encoding="utf-8")
    from engine.map_renderer import parse_geometry
    authored = {
        name: len(vertices)
        for name, _kind, vertices in parse_geometry(geometry_text)["routes"]
    }
    routes: list[dict] = []
    seen: set[str] = set()
    for raw in raw_routes:
        name = str(raw.get("name", "")).strip() if isinstance(raw, dict) else ""
        vertices = raw.get("vertices") if isinstance(raw, dict) else None
        if name not in authored or name in seen:
            raise web.HTTPBadRequest(text=f"unknown or duplicate route: {name}")
        if not isinstance(vertices, list) or len(vertices) != authored[name]:
            raise web.HTTPBadRequest(text=f"route vertex count changed: {name}")
        clean: list[tuple[float, float]] = []
        for vertex in vertices:
            if not isinstance(vertex, list) or len(vertex) != 2:
                raise web.HTTPBadRequest(text=f"invalid vertex in route: {name}")
            try:
                x, y = float(vertex[0]), float(vertex[1])
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text=f"invalid vertex in route: {name}") from None
            if not math.isfinite(x) or not math.isfinite(y):
                raise web.HTTPBadRequest(text=f"non-finite vertex in route: {name}")
            clean.append((x, y))
        routes.append({"name": name, "vertices": clean})
        seen.add(name)
    if seen != set(authored):
        raise web.HTTPBadRequest(text="all authored routes must be included")

    geometry_path.write_text(_rewrite_routes(geometry_text, routes), encoding="utf-8")
    _render_map(request.app)
    return web.json_response({"ok": True, "saved": len(routes)})


async def handle_events(request: web.Request) -> web.StreamResponse:
    """SSE: DM/prompt lines (from the outbound queue) interleaved with per-turn
    narration (from the checkpoints)."""
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    })
    await resp.prepare(request)
    cd, player = request.app["checkpoint_dir"], request.app["player"]
    sent: set[int] = set()
    last_inv: dict | None = None
    # What this connection has already shown for the primary per-turn
    # prompt, tracked by web_transport's awaiting generation counter rather
    # than the awaiting boolean or the prompt text. The boolean can flip
    # True -> False -> True between two polls when a turn resolves faster
    # than the ~0.8s poll interval (a fast-pathed move with no LLM
    # narration), which would make the whole cycle invisible to a "did the
    # boolean change" check — the poller would never re-arm, and the player
    # would be stuck until a reload re-derives state from scratch. Comparing
    # prompt text has its own gap (the prompt is often intentionally empty,
    # so two different turns can look identical). The generation counter
    # bumps on every set_awaiting() call in either direction, so it always
    # differs across even a same-poll-window cycle, and reconnect/replay
    # still works the same way (a fresh connection starts at None, so it
    # always treats the current state as new).
    last_generation_shown: int | None = None
    error_reported = False
    # A bare SSE comment (": keep-alive") is invisible to the browser's
    # EventSource API — onmessage only fires for "data:" lines — so a
    # connection that's gone quietly dead (a laptop sleep/wake cycle, a
    # network change, a long-lived tab's connection silently dropped by an
    # intermediary) can leave the client's readyState reporting OPEN
    # forever with no error and no reconnect, waiting on a stream that
    # will never write to it again. A periodic real "data:" heartbeat the
    # client *can* see lets it detect that and force a reconnect itself.
    last_heartbeat = time.monotonic()
    try:
        while True:
            cfg = _rt(request.app)["config"]
            items = cfg.items
            player_cs = cfg.characters.get(player)
            # Sub-dialog asides (spell help, a DM answer to a question) —
            # anything that isn't the primary prompt, which is handled
            # separately below since it needs replay-safe delivery this
            # one-shot queue can't provide.
            for msg in web_transport.drain_outbound(player):
                await resp.write(
                    f"data: {json.dumps({'type': 'dm', 'text': msg})}\n\n".encode())
            # Whether it's the player's turn — reported on generation change (see
            # last_generation_shown above) so the browser can enable/disable its
            # input even when a turn started and finished between two polls.
            generation = web_transport.awaiting_generation(player)
            if generation != last_generation_shown:
                last_generation_shown = generation
                active = web_transport.is_awaiting(player)
                await resp.write(
                    f"data: {json.dumps({'type': 'turnstate', 'active': active})}\n\n"
                    .encode())
                if active:
                    current_prompt = web_transport.latest_prompt(player)
                    if current_prompt:
                        await resp.write(
                            f"data: {json.dumps({'type': 'dm', 'text': current_prompt})}\n\n"
                            .encode())
            # Live per-character narration as the turn unfolds (progress before
            # the turn's authoritative checkpoint lands below).
            for act in web_transport.drain_actions():
                act["type"] = "action"
                await resp.write(f"data: {json.dumps(act)}\n\n".encode())
            for entry in _turn_entries(cd, player):
                if entry["turn"] in sent:
                    continue
                sent.add(entry["turn"])
                entry["type"] = "turn"
                await resp.write(f"data: {json.dumps(entry)}\n\n".encode())
            inv = _player_inventory(player_cs, items)
            if inv != last_inv:
                last_inv = inv
                await resp.write(
                    f"data: {json.dumps({'type': 'inventory', **inv})}\n\n".encode())

            # If the background session task crashed, surface it in-band so the
            # browser does not look frozen with input disabled.
            task = request.app.get("session_task")
            if task is not None and task.done() and not error_reported:
                err = task.exception()
                if err is not None:
                    error_reported = True
                    await resp.write(
                        f"data: {json.dumps({'type': 'dm', 'text': f'[web_play error] {err}'})}\n\n".encode())
                    await resp.write(
                        f"data: {json.dumps({'type': 'turnstate', 'active': False})}\n\n".encode())
            now = time.monotonic()
            if now - last_heartbeat >= 10.0:
                last_heartbeat = now
                await resp.write(
                    f"data: {json.dumps({'type': 'heartbeat', 't': now})}\n\n".encode())
            await resp.write(b": keep-alive\n\n")
            await asyncio.sleep(0.8)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return resp


def _render_map(app: web.Application, live_positions: dict | None = None) -> None:
    """(Re)write the scene map. ``live_positions`` stamps the latest frame with
    mid-turn positions so the map shows where everyone is now. Best-effort."""
    rt = _rt(app)
    cfg, cd, scene = rt["config"], app["checkpoint_dir"], rt["scene"]
    # Turn-0 (and every) map seeds character markers from scene-authored
    # placement, not the GEOMETRY: geometry is a pure stage now.
    sg = getattr(cfg, "scene_geometry", None)
    start_positions = (
        {cid: (p.x, p.y) for cid, p in sg.starting_positions.items()}
        if sg is not None else None
    )
    editable_npcs = {
        cid for cid, cs in cfg.characters.items()
        if getattr(getattr(cs, "character", None), "character_type", "") != "player"
        and sg is not None and cid in sg.starting_positions
    }
    try:
        render_turn_slider_html(
            cfg.geometry_path, cd / f"{scene}_map.html",
            snapshot_dir=cd, title=scene.replace("_", " ").title(),
            # Refresh faster than scene_runner's batch maps so per-initiative
            # moves are visible while watching live play.
            live_refresh_secs=4, start_characters=rt["start_characters"],
            item_details=cfg.items, live_positions=live_positions,
            start_positions=start_positions, scene_geometry=sg,
            editable_start_characters=editable_npcs,
            visited_places=rt.get("visited_places", set()))
    except Exception:  # noqa: BLE001 — map is best-effort
        pass


async def _session_task(app: web.Application) -> None:
    rt = _rt(app)
    cfg, cd = rt["config"], app["checkpoint_dir"]

    def _on_character_acted(cid: str, turn: int, positions: dict, cr) -> None:
        # Runs synchronously inside the turn loop's own window, right after each
        # character acts — so the map and the log update per-initiative instead
        # of only at end of turn (a separate async task gets starved by the busy
        # session loop). Map first, then stream this character's narration.
        web_transport.publish_positions(positions)
        _render_map(app, live_positions=positions)
        prose = (getattr(cr.narration, "prose", "") or "").strip()
        spoken = _clean_spoken_output(
            getattr(cr.output, "spoken", "") or "")
        action = (
            (getattr(cr.output, "action", "") or "").strip()
            if cid == app["player"] else ""
        )
        if prose or spoken or action:
            web_transport.publish_action(
                {"turn": turn, "cid": cid, "prose": prose,
                 "spoken": spoken, "action": action})

    def _on_scene_transition(scene_name: str, new_cfg) -> None:
        rt["scene"] = scene_name
        rt["config"] = new_cfg
        rt.setdefault("visited_places", set()).add(
            new_cfg.scene_geometry.place_path.strip("/")
        )
        app["geometry_stamp"] = _geometry_stamp(app)
        rt["start_characters"] = [
            cid for cid, cs in new_cfg.characters.items()
            if (getattr(cs, "activation", "always") or "always") == "always"
        ]
        _render_map(app)

    resume = app.get("resume_state") or {}
    await run_session(
        cfg.characters, cfg.roles, num_turns=app["turns"],
        game_state_summary=cfg.game_state_summary,
        geometry_summary=cfg.geometry_summary,
        scene_geometry=cfg.scene_geometry,
        # Keep the exact scene dictionary shared with the live map renderer;
        # an empty dict is still the registry for runtime-created drops.
        items=cfg.items, puzzles=cfg.puzzles,
        checkpoint_dir=cd, game_time=cfg.game_time,
        character_pronouns=cfg.character_pronouns or None,
        on_turn=lambda _tr: _render_map(app),
        on_character_acted=_on_character_acted,
        on_scene_transition=_on_scene_transition,
        scene_owner_id=app["player"],
        start_turn=int(resume.get("start_turn", 1)),
        initial_history=resume.get("history", ""),
        initial_active_characters=resume.get("active_characters"),
        initial_positions=resume.get("positions"),
        initial_party_examination_state=resume.get("party_examination_state"),
        initial_spell_runtime=resume.get("spell_runtime"),
    )


async def _geometry_watch_task(app: web.Application) -> None:
    """Apply editor/compiler changes to a running scene automatically."""
    while True:
        await asyncio.sleep(1.0)
        current = _geometry_stamp(app)
        previous = app.get("geometry_stamp")
        if current is None or previous is None:
            app["geometry_stamp"] = current
        elif current != previous:
            try:
                _reload_geometry_from_disk(app)
            except (OSError, ValueError):
                # A file can briefly be between writes; retain the old stamp so
                # the next poll retries after the compiler has finished.
                continue


async def _on_startup(app: web.Application) -> None:
    # Render an initial (turn 0) map from the GEOMETRY starting positions so the
    # browser shows the party's starting layout before the first turn lands.
    _render_map(app, live_positions=(app.get("resume_state") or {}).get("positions"))
    app["geometry_stamp"] = _geometry_stamp(app)
    app["geometry_watch_task"] = asyncio.create_task(_geometry_watch_task(app))
    app["session_task"] = asyncio.create_task(_session_task(app))


async def _on_cleanup(app: web.Application) -> None:
    for name in ("session_task", "geometry_watch_task"):
        task = app.get(name)
        if task is not None:
            task.cancel()


_PAGE = """<!doctype html><html><head><meta charset='utf-8'>
<title>__TITLE__ — Driftmoor</title><style>
:root{color-scheme:dark;}
body{margin:0;font-family:ui-sans-serif,system-ui,sans-serif;background:#0e0e12;color:#e6e6e6;
  display:flex;flex-direction:column;height:100vh;}
header{padding:8px 14px;font-size:15px;font-weight:700;border-bottom:1px solid #2a2a33;}
.cols{display:flex;flex:1;min-height:0;}
.cols{display:grid;grid-template-columns:48% 8px minmax(320px,1fr);}
.log{overflow-y:auto;padding:10px 14px;border-right:1px solid #2a2a33;min-width:260px;}
.split{cursor:col-resize;background:#1a1a22;border-left:1px solid #2a2a33;border-right:1px solid #2a2a33;}
.split:hover{background:#252532;}
.map{min-width:320px;}.map iframe{width:100%;height:100%;border:0;background:#0e0e12;}
.turn{margin:0 0 12px;}.turn h3{margin:0 0 4px;font-size:12px;color:#8a8a99;
  letter-spacing:.05em;text-transform:uppercase;}
.line{margin:0 0 6px;font-size:14px;line-height:1.45;}
.player-action{margin:0 0 4px;color:#aaa;font-size:14px;line-height:1.45;}
.player-action .you{font-weight:700;color:#9ecbff;}
.cid{font-weight:700;color:#9ecbff;}.spoken{color:#cfe8c0;font-style:italic;}
.name{font-weight:700;color:#9ecbff;}
.dm{margin:0 0 12px;padding:8px 10px;background:#15212e;border-left:3px solid #4a90d9;
  white-space:pre-wrap;font-size:13px;line-height:1.4;border-radius:3px;}
form{display:flex;gap:8px;padding:8px 14px;border-top:1px solid #2a2a33;}
input{flex:1;font:inherit;padding:7px 10px;background:#1a1a22;color:#e6e6e6;
  border:1px solid #3a3a44;border-radius:4px;}
input:disabled{opacity:.5;cursor:not-allowed;}
button{font:inherit;padding:7px 14px;cursor:pointer;}
button:disabled{opacity:.5;cursor:not-allowed;}
.status{padding:3px 10px;font-size:11px;letter-spacing:.03em;color:#8a8a99;
  border-top:1px solid #2a2a33;transition:color .15s,background .15s;}
.status.active{color:#7fd18c;background:#132015;font-weight:600;}
.inv{display:flex;gap:3px 8px;align-items:center;flex-wrap:wrap;padding:3px 10px;
  border-top:1px solid #2a2a33;font-size:11px;line-height:1.25;}
.inv .grp{display:flex;gap:3px 4px;align-items:center;flex-wrap:wrap;}
.inv .lbl{color:#8a8a99;font-size:10px;text-transform:uppercase;letter-spacing:.05em;}
.chip{display:inline-flex;gap:3px;align-items:center;padding:1px 5px;border-radius:9px;
  background:#1a1a22;border:1px solid #3a3a44;}
.chip.hand{border-color:#4a90d9;background:#15212e;}
.chip.worn{border-color:#7a6a3a;background:#1e1a10;}
.chip.coin{border-color:#c9a227;background:#211d0f;color:#f0d477;font-weight:600;}
.chip.hp{border-color:#c94a4a;background:#2a1414;color:#f0a0a0;font-weight:600;}
.chip.ac{border-color:#6a8fae;background:#131c22;}
.chip.empty{opacity:.8;font-style:italic;}
.chip .ic{font-size:12px;line-height:1;}
</style></head><body>
<header>__TITLE__ — you are playing in the browser</header>
<div class='cols' id='cols'>
  <div class='log' id='log'></div>
    <div class='split' id='split' title='Drag to resize narration/map panes'></div>
  <div class='map'><iframe id='mapframe' src='/map'></iframe></div>
</div>
<div class='inv' id='inv'>
    <span class='grp'><span class='lbl'>In hand</span>
        <span class='chip hand empty'>Nothing in hand</span></span>
</div>
<div class='status' id='turnstatus'>Waiting for your turn…</div>
<form id='f'><input id='in' autocomplete='off' disabled
  placeholder='Waiting for your turn…'>
  <button id='send' type='submit' disabled>Send</button></form>
<script>
const log=document.getElementById('log');
function esc(s){const d=document.createElement('div');d.textContent=s;return d.innerHTML;}
function atBottom(){return log.scrollHeight-log.scrollTop-log.clientHeight<140;}
function add(node){const b=atBottom();log.appendChild(node);if(b)log.scrollTop=log.scrollHeight;}
let es=new EventSource('/events');
let lastMsgTime=Date.now();
const turnBlocks={};
const NAME_PATTERN=__NAME_PATTERN__;
const NAME_RE=NAME_PATTERN?new RegExp(NAME_PATTERN,'gi'):null;
function hi(s){return NAME_RE?s.replace(NAME_RE,'<span class="name">$1</span>'):s;}
function qhi(s){return esc(s);}
function speechKey(s){return (s||'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();}
function nameOf(cid){return (cid||'').split('_').map(w=>w?w[0].toUpperCase()+w.slice(1):w).join(' ');}
// One unified line per character:  "spoken" narration  — every player/monster
// name is highlighted, and the narration already opens with the actor's name,
// so no separate name prefix is needed. (A spoken-only line, with no narration
// to name the speaker, still gets a name prefix so the quote is attributed.)
function lineHTML(l){
  let body='';
  let action='';
  if(l.action)action='<p class="player-action"><span class="you">you</span>: '+esc(l.action)+'</p>';
  const repeated=l.spoken&&l.prose&&speechKey(l.prose).includes(speechKey(l.spoken));
  if(l.spoken&&!repeated)body+='<span class="spoken">“'+qhi(l.spoken)+'”</span> ';
  if(l.prose){
    // Mark quotation spans while this is still plain escaped text. Doing this
    // after hi() would mistake class="name" in its generated markup for speech.
    let prose=esc(l.prose);
    prose=prose.replace(/([“"])([^“”"]+)([”"])/g,'<span class="spoken">$1$2$3</span>');
    prose=hi(prose);
    body+=prose;
  }
  else if(l.spoken)body='<span class="name">'+esc(nameOf(l.cid))+'</span>: '+body;
  return action+(body?'<p class="line">'+body+'</p>':'');
}
function turnBlock(t){
  let b=turnBlocks[t];
  if(!b){b=document.createElement('div');b.className='turn';
    b.innerHTML='<h3>Turn '+t+'</h3>';add(b);turnBlocks[t]=b;}
  return b;
}
function handleMessage(e){
  lastMsgTime=Date.now();
  const m=JSON.parse(e.data);
  if(m.type==='heartbeat')return;
  if(m.type==='dm'){
    // The web prompt is often intentionally empty now (position/perception/
    // carrying already live in the map and sidebar) — an empty text still
    // means it's our move, it just has nothing new to say.
    if(m.text){const d=document.createElement('div');d.className='dm';d.textContent=m.text;add(d);}
    setTurn(true);
  }else if(m.type==='action'){
    // Live per-character narration: append to its turn block as it happens.
    const b=turnBlock(m.turn);const at=atBottom();
    b.insertAdjacentHTML('beforeend',lineHTML(m));
    if(at)log.scrollTop=log.scrollHeight;
  }else if(m.type==='turn'){
    // Authoritative end-of-turn record: replace the block built live (also the
    // sole source on reconnect/replay), so nothing is duplicated.
    const b=turnBlock(m.turn);
    b.innerHTML='<h3>Turn '+m.turn+'</h3>'+m.lines.map(lineHTML).join('');
  }else if(m.type==='inventory'){
    renderInv(m);
  }else if(m.type==='turnstate'){
    // Authoritative turn state from the server (also fires on reconnect), so
    // the input line settles correctly even if a one-shot 'dm' event was missed.
    setTurn(m.active);
  }
}
es.onmessage=handleMessage;
// EventSource's readyState can report OPEN forever on a connection an
// intermediary silently killed (laptop sleep/wake, a network change, a
// long-lived tab) — no error ever fires, so there's nothing to react to.
// Bare SSE comment keep-alives are invisible to onmessage, so the server
// also sends a real "data:" heartbeat (see handle_events) that this can
// actually see. If too long passes with no message of any kind, force a
// fresh connection rather than waiting on one that may never write again.
function reconnectES(){
  try{es.close();}catch(_){}
  es=new EventSource('/events');
  es.onmessage=handleMessage;
  lastMsgTime=Date.now();
}
setInterval(()=>{
  if(Date.now()-lastMsgTime>25000)reconnectES();
},5000);
function renderInv(m){
  const inv=document.getElementById('inv');
  const chips=(arr,cls)=>arr.map(x=>'<span class="chip '+cls+'"><span class="ic">'
    +x.icon+'</span>'+esc(x.label)+'</span>').join('');
    const grp=(label,arr,cls,opts={})=>{
        const items=(arr&&arr.length)?chips(arr,cls):'';
        const empty=(opts.emptyText)
            ?'<span class="chip '+cls+' empty">'+esc(opts.emptyText)+'</span>':'';
        if(!items && !empty && !opts.always)return '';
        return '<span class="grp"><span class="lbl">'+label+'</span>'+(items||empty)+'</span>';
    };
    const hp=grp('HP',(m.hp?[{icon:'❤️',label:m.hp}]:[]),'hp');
    const ac=grp('AC',(m.ac!=null?[{icon:'🛡️',label:String(m.ac)}]:[]),'ac');
    const coin=grp('Coin',(m.purse?[{icon:'🪙',label:m.purse}]:[]),'coin');
    const hunger=grp('Hunger',(m.hunger?[{icon:'',label:m.hunger}]:[]),'');
    const thirst=grp('Thirst',(m.thirst?[{icon:'',label:m.thirst}]:[]),'');
    const h=hp+ac+coin+hunger+thirst
        +grp('In hand',m.hand,'hand',{always:true,emptyText:'Nothing in hand'})
        +grp('Worn',m.worn,'worn')
    +grp('Carried',m.carried,'carried');  // (+ grp('Ingested',m.ingested,...) someday)
  inv.innerHTML=h||'<span class="lbl">No possessions yet</span>';
}
const f=document.getElementById('f'),inp=document.getElementById('in'),
      sendBtn=document.getElementById('send'),
      turnStatus=document.getElementById('turnstatus');
const cols=document.getElementById('cols'),split=document.getElementById('split');
const SPLIT_KEY='driftmoor:webplay:split:px';
function setSplit(px){
    const w=cols.clientWidth||1200;
    const minL=260, minR=320;
    const clamped=Math.max(minL,Math.min(w-minR,Math.round(px)));
    cols.style.gridTemplateColumns=clamped+'px 8px minmax('+minR+'px,1fr)';
    try{localStorage.setItem(SPLIT_KEY,String(clamped));}catch(_){}}
try{
    const saved=parseInt(localStorage.getItem(SPLIT_KEY)||'',10);
    if(Number.isFinite(saved))setSplit(saved);
}catch(_){}
let drag=false;
split.addEventListener('pointerdown',ev=>{
    drag=true;split.setPointerCapture(ev.pointerId);ev.preventDefault();
});
split.addEventListener('pointermove',ev=>{
    if(!drag)return;
    const r=cols.getBoundingClientRect();
    setSplit(ev.clientX-r.left);
});
split.addEventListener('pointerup',()=>{drag=false;});
split.addEventListener('pointercancel',()=>{drag=false;});
window.addEventListener('keydown',ev=>{
    if(ev.key==='Escape'&&drag){drag=false;}
});
window.addEventListener('message',ev=>{
    const m=ev.data||{};
    if(!m||m.type!=='driftmoor-map-dblclick')return;
    if(inp.disabled)return; // only draft moves during your active turn
    const x=Number(m.x),y=Number(m.y);
    if(!Number.isFinite(x)||!Number.isFinite(y))return;
    const pt='['+x.toFixed(0)+','+y.toFixed(0)+']';
    const cmd='I move to '+pt;
    const prev=inp.value.trim();
    if(!prev)inp.value=cmd;
    else if(m.shift)inp.value=prev+', '+pt;
    else if(/I move to (?:\\[[^\\]]+\\](?:,\\s*)?)+/i.test(prev))
        inp.value=prev.replace(/I move to (?:\\[[^\\]]+\\](?:,\\s*)?)+/i,cmd);
    else inp.value=prev+(/[.!?]\\s*$/.test(prev)?' ':'. ')+cmd;
    inp.focus();
    inp.setSelectionRange(inp.value.length,inp.value.length);
});
// Single source of truth for the input's live/idle state. A 'dm' SSE event
// (turn prompt or DM answer) flips us live; submitting an intent flips us idle
// until the next prompt arrives, so out-of-turn input is impossible.
function setTurn(active){
  inp.disabled=!active;sendBtn.disabled=!active;
  turnStatus.className=active?'status active':'status';
  turnStatus.textContent=active
    ?'● Your turn — state your intent, or ask the DM a question':'Waiting for your turn…';
  inp.placeholder=active
    ?'State your intent (or ask the DM a question)…':'Waiting for your turn…';
  if(active)inp.focus();
}
f.addEventListener('submit',async ev=>{
  ev.preventDefault();if(inp.disabled)return;const t=inp.value.trim();if(!t)return;
  inp.value='';setTurn(false);
  const e=document.createElement('div');e.className='line';
  e.innerHTML='<span class="cid">you</span>: '+esc(t);add(e);
  await fetch('/input',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({text:t})});
});
// The map reloads itself (only while parked on the latest turn) via its own
// live-refresh; don't force-reload the iframe here, or it interrupts Play and
// manual scrubbing through past turns.
</script>
</body></html>"""


def _build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Driftmoor web play")
    ap.add_argument("scene", nargs="?", default="echoing_caverns")
    ap.add_argument("--player", default="gilthaness")
    ap.add_argument("--turns", type=int, default=None)
    ap.add_argument(
        "--resume", action="store_true",
        help="Continue the newest checkpointed web run for this scene.",
    )
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument(
        "--host",
        default="127.0.0.1",
        help=(
            "Interface to bind (default: 127.0.0.1, local only). "
            "Use 0.0.0.0 only on a trusted private network."
        ),
    )
    return ap


def main():
    args = _build_arg_parser().parse_args()

    checkpoint_dir = None
    records = []
    if args.resume:
        from engine.world_db import open_resume_world_database

        database = open_resume_world_database()
        checkpoint_dir = next(
            (directory for directory in database.checkpoint_directories()
             if directory.name == args.scene and directory.parent.name.endswith("__web__")),
            None,
        )
        if checkpoint_dir is None:
            raise SystemExit(f"--resume: no previous database turn found for {args.scene}.")
        records = database.checkpoint_records(checkpoint_dir)
    else:
        from engine.world_db import reset_world_database

        reset_world_database()
    base_cfg = configure_from_md(Path("scenes") / f"{args.scene}.md")
    cfg = base_cfg
    checkpoint_data: dict = {}
    recovered_player_scene = False
    if checkpoint_dir is not None:
        latest_checkpoint = records[-1]
        checkpoint_data = _player_resume_checkpoint(
            checkpoint_dir, latest_checkpoint, args.player, records=records,
        )
        recovered_player_scene = checkpoint_data is not latest_checkpoint
        place_path = _resume_place_path(args.scene, checkpoint_data)
        if place_path and place_path != f"places/{args.scene}":
            cfg = configure_from_place_path(
                place_path, game_time=base_cfg.game_time)
            # Place-local configs contain residents, while the original
            # scene config owns the transport-backed player.
            if args.player in base_cfg.characters:
                cfg.characters[args.player] = base_cfg.characters[args.player]
                if args.player in base_cfg.roles:
                    cfg.roles[args.player] = base_cfg.roles[args.player]
                if args.player in base_cfg.character_pronouns:
                    cfg.character_pronouns[args.player] = base_cfg.character_pronouns[args.player]
    if args.player not in cfg.characters:
        raise SystemExit(
            f"No character '{args.player}' in {args.scene}. "
            f"Choose from: {', '.join(cfg.characters)}")
    cfg.characters[args.player].player_transport = "web"
    web_transport.reset(args.player)

    if checkpoint_dir is None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%S")
        checkpoint_dir = Path("runtime/state") / f"{stamp}__web__" / args.scene
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    resume_state = {}
    if args.resume and checkpoint_data:
        (
            last_turn, last_minutes, history, active, positions,
            examination_state, spell_runtime,
        ) = load_resume_state(
            checkpoint_dir, cfg.characters,
            through_turn=checkpoint_data["turn"] if recovered_player_scene else None,
            records=records,
        )
        if recovered_player_scene:
            from engine.world_db import restore_place_state

            restore_place_state(place_path, characters=cfg.characters, items=cfg.items,
                                scene_geometry=cfg.scene_geometry)
            for cid, position in cfg.scene_geometry.starting_positions.items():
                if cid in positions:
                    zone = cfg.scene_geometry.zone_at(position) or positions[cid][2]
                    positions[cid] = (position.x, position.y, zone.upper())
            # Retain existing checkpoint history and continue at a new turn ID.
            last_turn = latest_checkpoint["turn"]
            clock = latest_checkpoint.get("game_time")
            if clock:
                last_minutes = clock["day"] * 24 * 60 + clock["hour"] * 60 + clock["minute"]
        else:
            restore_item_ownership(checkpoint_dir, cfg.items, cfg.characters, record=latest_checkpoint)
        if cfg.game_time is not None and last_minutes is not None:
            cfg.game_time.day = last_minutes // (24 * 60)
            remainder = last_minutes % (24 * 60)
            cfg.game_time.hour = remainder // 60
            cfg.game_time.minute = remainder % 60
        resume_state = {
            "start_turn": last_turn + 1,
            "history": history,
            "active_characters": active,
            "positions": positions or None,
            "party_examination_state": examination_state or None,
            "spell_runtime": spell_runtime,
        }

    app = web.Application()
    app["runtime"] = {
        "config": cfg,
        "scene": args.scene,
        "visited_places": _visited_place_paths(
            checkpoint_dir, cfg.scene_geometry.place_path, args.player, records=records
        ),
    }
    app["player"] = args.player
    app["checkpoint_dir"] = checkpoint_dir
    # Interactive browser sessions should stay open by default. Authored
    # default_turns values are useful for finite scene runs, but made the
    # browser appear hung when it silently stopped accepting input at that cap.
    app["turns"] = args.turns if args.turns is not None else 40
    app["resume_state"] = resume_state
    # Party = characters active from turn 1; only these seed the turn-0 map, so
    # dormant creatures (e.g. a lurking spider) stay fogged until discovered.
    app["runtime"]["start_characters"] = [
        cid for cid, cs in cfg.characters.items()
        if (getattr(cs, "activation", "always") or "always") == "always"
    ]
    app.add_routes([
        web.get("/", handle_index),
        web.get("/map", handle_map),
        web.get("/events", handle_events),
        web.post("/input", handle_input),
        web.post("/map-visuals", handle_map_visuals),
        web.post("/map-routes", handle_map_routes),
        web.post("/refresh-geometry", handle_refresh_geometry),
    ])
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    verb = "Resuming" if resume_state else "Playing"
    print(f"{verb} {args.scene} as {args.player} -> {checkpoint_dir}")
    display_host = "localhost" if args.host in {"127.0.0.1", "::1"} else args.host
    print(f"Open http://{display_host}:{args.port}/")
    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        print(
            "WARNING: web_play has no application authentication. "
            "Bind beyond localhost only on a trusted private network."
        )
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
