"""Persistent world database bootstrapped from Driftmoor's authored Markdown.

The authored files seed a world once.  At runtime, authored documents are
read from SQLite and mutable world state is written to SQLite.  Turn
checkpoints remain a separate concern and continue to use their existing JSON
format.

Set ``DRIFTMOOR_WORLD_ID`` to select a campaign, or
``DRIFTMOOR_WORLD_DB`` to select an explicit database path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIO_ROOT = REPO_ROOT / "scenario"
SCENES_ROOT = REPO_ROOT / "scenes"
SCHEMA_VERSION = 1


def _world_db_path() -> Path:
    explicit = os.environ.get("DRIFTMOOR_WORLD_DB", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    world_id = os.environ.get("DRIFTMOOR_WORLD_ID", "default").strip() or "default"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", world_id).strip("-._") or "default"
    return REPO_ROOT / "runtime" / "worlds" / slug / "world.sqlite3"


class WorldDatabase:
    """Small SQLite repository for authored documents and live world state."""

    def __init__(self, path: Path):
        self.path = Path(path).expanduser().resolve()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def exists(self) -> bool:
        return self.path.is_file()

    def bootstrap_if_needed(self) -> bool:
        """Create and seed a new world DB; return True only when created.

        Existing databases are never re-imported from Markdown on startup.
        The import is atomic, so an interrupted first import can safely retry.
        """
        created = not self.exists()
        if not created:
            self._check_schema()

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            self._create_schema(db)
            complete = db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'bootstrapped_at'"
            ).fetchone()
            if complete:
                return False
            authored_paths = self._authored_paths()
            if not authored_paths:
                raise RuntimeError(
                    f"No authored Markdown found under {SCENARIO_ROOT} or {SCENES_ROOT}"
                )
            now = _utc_now()
            for path in authored_paths:
                relative = path.relative_to(REPO_ROOT).as_posix()
                content = path.read_text(encoding="utf-8")
                digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
                db.execute(
                    """INSERT OR REPLACE INTO authored_documents
                       (path, content, sha256, imported_at)
                       VALUES (?, ?, ?, ?)""",
                    (relative, content, digest, now),
                )
            db.execute(
                "INSERT INTO world_meta(key, value) VALUES (?, ?)",
                ("bootstrapped_at", now),
            )
            db.execute(
                "INSERT INTO world_meta(key, value) VALUES (?, ?)",
                ("authored_document_count", str(len(authored_paths))),
            )
        return created

    def _authored_paths(self) -> list[Path]:
        paths: list[Path] = []
        for root in (SCENARIO_ROOT, SCENES_ROOT):
            if root.is_dir():
                paths.extend(path for path in root.rglob("*.md") if path.is_file())
        return sorted(set(paths), key=lambda path: path.relative_to(REPO_ROOT).as_posix())

    @staticmethod
    def _create_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS world_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS authored_documents (
                path TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS world_state (
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                place_id TEXT NOT NULL DEFAULT '',
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (entity_type, entity_id)
            );
            CREATE INDEX IF NOT EXISTS world_state_place_idx
                ON world_state(place_id, entity_type);

            CREATE TABLE IF NOT EXISTS world_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                place_id TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS world_events_entity_idx
                ON world_events(entity_type, entity_id, event_id);
            """
        )
        db.execute(
            "INSERT OR REPLACE INTO world_meta(key, value) VALUES (?, ?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )

    def _check_schema(self) -> None:
        with self.connect() as db:
            try:
                row = db.execute(
                    "SELECT value FROM world_meta WHERE key = 'schema_version'"
                ).fetchone()
            except sqlite3.OperationalError as exc:
                raise RuntimeError(
                    f"World DB at {self.path} is missing its schema; move it aside "
                    "or select another DRIFTMOOR_WORLD_DB."
                ) from exc
            if row is None or int(row["value"]) != SCHEMA_VERSION:
                found = row["value"] if row else "none"
                raise RuntimeError(
                    f"World DB schema {found} is incompatible with expected "
                    f"schema {SCHEMA_VERSION}: {self.path}"
                )

    def read_document(self, path: str | Path) -> str | None:
        relative = _repo_relative(path)
        if relative is None:
            return None
        with self.connect() as db:
            row = db.execute(
                "SELECT content FROM authored_documents WHERE path = ?",
                (relative,),
            ).fetchone()
        return str(row["content"]) if row else None

    def has_document(self, path: str | Path) -> bool:
        relative = _repo_relative(path)
        if relative is None:
            return False
        with self.connect() as db:
            return db.execute(
                "SELECT 1 FROM authored_documents WHERE path = ?", (relative,)
            ).fetchone() is not None

    def document_paths(self, directory: str | Path = "") -> list[str]:
        if str(directory).strip() in {"", "."}:
            prefix = ""
        else:
            relative = _repo_relative(directory)
            if relative is None:
                return []
            prefix = relative.rstrip("/") + "/"
        with self.connect() as db:
            rows = db.execute("SELECT path FROM authored_documents ORDER BY path").fetchall()
        return [
            str(row["path"]) for row in rows
            if str(row["path"]).startswith(prefix)
        ]

    def get_state(self, entity_type: str, entity_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT state_json FROM world_state
                   WHERE entity_type = ? AND entity_id = ?""",
                (entity_type, entity_id),
            ).fetchone()
        return json.loads(row["state_json"]) if row else None

    def state_rows(self, place_id: str, entity_type: str | None = None) -> list[dict]:
        query = """SELECT entity_type, entity_id, place_id, state_json
                   FROM world_state WHERE place_id = ?"""
        args: tuple = (place_id,)
        if entity_type is not None:
            query += " AND entity_type = ?"
            args = (place_id, entity_type)
        with self.connect() as db:
            rows = db.execute(query, args).fetchall()
        return [
            {
                "entity_type": str(row["entity_type"]),
                "entity_id": str(row["entity_id"]),
                "place_id": str(row["place_id"]),
                "state": json.loads(row["state_json"]),
            }
            for row in rows
        ]

    def states_in_place(self, place_id: str, entity_type: str | None = None) -> dict[str, dict]:
        query = "SELECT entity_type, entity_id, state_json FROM world_state WHERE place_id = ?"
        args: tuple = (place_id,)
        if entity_type is not None:
            query += " AND entity_type = ?"
            args = (place_id, entity_type)
        with self.connect() as db:
            rows = db.execute(query, args).fetchall()
        return {
            str(row["entity_id"]): json.loads(row["state_json"])
            for row in rows
        }

    def set_state(
        self,
        entity_type: str,
        entity_id: str,
        state: dict,
        *,
        place_id: str = "",
        event_type: str = "state_changed",
        source: str = "runtime",
    ) -> None:
        self.save_states([{
            "entity_type": entity_type,
            "entity_id": entity_id,
            "place_id": place_id,
            "state": state,
            "event_type": event_type,
            "source": source,
        }])

    def save_states(self, updates: list[dict]) -> None:
        """Atomically persist changed entities and append matching world events."""
        now = _utc_now()
        with self.connect() as db:
            for update in updates:
                entity_type = str(update["entity_type"])
                entity_id = str(update["entity_id"])
                place_id = str(update.get("place_id", ""))
                state = update.get("state") or {}
                payload = json.dumps(
                    state, ensure_ascii=False, sort_keys=True, default=str,
                )
                old = db.execute(
                    """SELECT place_id, state_json FROM world_state
                       WHERE entity_type = ? AND entity_id = ?""",
                    (entity_type, entity_id),
                ).fetchone()
                if old and old["place_id"] == place_id and old["state_json"] == payload:
                    continue
                db.execute(
                    """INSERT INTO world_state
                       (entity_type, entity_id, place_id, state_json, updated_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(entity_type, entity_id) DO UPDATE SET
                         place_id=excluded.place_id,
                         state_json=excluded.state_json,
                         updated_at=excluded.updated_at""",
                    (entity_type, entity_id, place_id, payload, now),
                )
                db.execute(
                    """INSERT INTO world_events
                       (occurred_at, event_type, entity_type, entity_id, place_id,
                        source, payload_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        now,
                        str(update.get("event_type", "state_changed")),
                        entity_type,
                        entity_id,
                        place_id,
                        str(update.get("source", "runtime")),
                        payload,
                    ),
                )


def _repo_relative(path: str | Path) -> str | None:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = REPO_ROOT / candidate
    try:
        relative = candidate.resolve().relative_to(REPO_ROOT.resolve())
    except (OSError, ValueError):
        return None
    return relative.as_posix()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_active_database: WorldDatabase | None = None


def ensure_world_database() -> WorldDatabase:
    """Open the selected campaign DB, importing authored Markdown if new."""
    global _active_database
    path = _world_db_path()
    if _active_database is None or _active_database.path != path:
        _active_database = WorldDatabase(path)
        created = _active_database.bootstrap_if_needed()
        if created:
            print(
                f"Created world database: {path} "
                f"({_authored_document_count(_active_database)} authored documents)"
            )
    return _active_database


def _authored_document_count(database: WorldDatabase) -> int:
    with database.connect() as db:
        row = db.execute(
            "SELECT value FROM world_meta WHERE key = 'authored_document_count'"
        ).fetchone()
    return int(row["value"]) if row else 0


def read_authored_text(path: str | Path, *, default: str | None = None) -> str:
    """Read an authored document from the world DB, never the source file.

    Non-authored paths (for example runtime-generated configuration files) are
    not stored in ``authored_documents`` and return ``default`` when supplied.
    """
    database = ensure_world_database()
    text = database.read_document(path)
    if text is not None:
        return text
    relative = _repo_relative(path)
    if relative and (relative.startswith("scenario/") or relative.startswith("scenes/")):
        if default is not None:
            return default
        raise FileNotFoundError(
            f"Authored document {relative!r} is not present in world DB "
            f"{database.path}. Rebuild or migrate the world DB explicitly."
        )
    if default is not None:
        return default
    return Path(path).read_text(encoding="utf-8")


def authored_document_exists(path: str | Path) -> bool:
    return ensure_world_database().has_document(path)


def authored_document_paths(directory: str | Path = "") -> list[str]:
    return ensure_world_database().document_paths(directory)


def restore_place_state(
    place_id: str,
    *,
    characters: dict | None = None,
    items: dict | None = None,
    starting_positions: dict | None = None,
    scene_geometry=None,
) -> None:
    """Apply persisted world state to entities already loaded for a place."""
    from models.space_time import Position

    database = ensure_world_database()
    for row in database.state_rows(place_id):
        state = row["state"]
        if row["entity_type"] == "item":
            item = (items or {}).get(row["entity_id"])
            if item is None and items is not None and state.get("definition"):
                item = _restore_item_definition(state["definition"])
                if item is not None:
                    items[row["entity_id"]] = item
            if item is None:
                continue
            item.holder = state.get("holder")
            item.owner = state.get("owner")
            item.zone = state.get("zone") or getattr(item, "zone", None)
            item.state = state.get("state") or getattr(item, "state", {}) or {}
            if state.get("discovered_by") is not None:
                item.discovered_by = set(state["discovered_by"])
            carry = state.get("carry_state")
            if isinstance(carry, dict) and getattr(item, "carry", None) is not None:
                for key, value in carry.items():
                    if hasattr(item.carry, key):
                        setattr(item.carry, key, value)
            if state.get("x") is not None and state.get("y") is not None:
                item.position = Position(
                    float(state["x"]), float(state["y"]), float(state.get("z") or 0.0),
                )
        elif row["entity_type"] == "character":
            cs = (characters or {}).get(row["entity_id"])
            if cs is None:
                continue
            char = cs.character
            if state.get("inventory") is not None:
                char.inventory = list(state["inventory"])
            if state.get("current_hp") is not None:
                char.current_hp = int(state["current_hp"])
            if state.get("wielded") is not None:
                cs.wielded = list(state["wielded"])
            if state.get("held_items") is not None:
                cs.held_items = list(state["held_items"])
            if state.get("x") is not None and state.get("y") is not None:
                position = Position(float(state["x"]), float(state["y"]))
                if starting_positions is not None:
                    starting_positions[row["entity_id"]] = position
                if scene_geometry is not None:
                    scene_geometry.starting_positions[row["entity_id"]] = position


def _restore_item_definition(definition: dict):
    """Recreate a runtime-created Thing (for example, a dropped kit item)."""
    from models.thing import Effect, Interaction, Thing
    from models.weapon import Armor, Weapon

    if not isinstance(definition, dict) or not definition.get("id"):
        return None
    values = dict(definition)
    weapon_data = values.pop("weapon", None)
    armor_data = values.pop("armor", None)
    interaction_data = values.pop("interactions", []) or []
    effect_data = values.pop("effects", []) or []
    values["interactions"] = [
        Interaction(**entry) for entry in interaction_data if isinstance(entry, dict)
    ]
    values["effects"] = [
        Effect(**entry) for entry in effect_data if isinstance(entry, dict)
    ]
    values["affordances"] = set(values.get("affordances") or [])
    if isinstance(weapon_data, dict):
        values["weapon"] = Weapon(**weapon_data)
    if isinstance(armor_data, dict):
        values["armor"] = Armor(**armor_data)
    return Thing(**values)
