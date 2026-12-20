"""Persistent world database bootstrapped from Driftmoor's authored Markdown.

The authored files seed each fresh run. At runtime, authored documents are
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
from typing import Iterable, Iterator


REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIO_ROOT = REPO_ROOT / "scenario"
SCENES_ROOT = REPO_ROOT / "scenes"
SCHEMA_VERSION = 2


_ITEM_CATALOGS = {
    f"scenario/things/{name}.md": name.lower()
    for name in ("WEAPONS", "ARMOR", "GEAR", "CONSUMABLES", "CONTAINERS", "FURNITURE")
}


def _import_item_catalog(db, kind: str, text: str) -> None:
    from engine.consumable_loader import _parse_table

    rows = _parse_table(text)
    db.executemany(
        "INSERT INTO item_catalog_entries (catalog, type_id, name, properties_json) "
        "VALUES (?, ?, ?, ?)",
        (
            (kind, row["id"], row.get("name") or row["id"],
             json.dumps({key: value for key, value in row.items() if key not in {"id", "name"}}))
            for row in rows if row.get("id")
        ),
    )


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
        with self.connect() as db:
            # File creation precedes schema creation. Serialize first opens
            # before deciding whether this world needs its initial import.
            db.execute("BEGIN IMMEDIATE")
            created = db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None
            if not created:
                self._check_schema(db)
            self._create_schema(db)
            complete = db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'bootstrapped_at'"
            ).fetchone()
            if not complete:
                authored_paths = self._authored_paths()
                if not authored_paths:
                    raise RuntimeError(
                        f"No authored Markdown found under {SCENARIO_ROOT} or {SCENES_ROOT}"
                    )
                now = _utc_now()
                for path in authored_paths:
                    relative = path.relative_to(REPO_ROOT).as_posix()
                    content = path.read_text(encoding="utf-8")
                    if relative in _ITEM_CATALOGS:
                        _import_item_catalog(db, _ITEM_CATALOGS[relative], content)
                        continue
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

            # Older worlds already contain the original catalog imports.
            # Convert those snapshots in place so resume keeps their authored version.
            for path, kind in _ITEM_CATALOGS.items():
                document = db.execute(
                    "SELECT content FROM authored_documents WHERE path = ?", (path,),
                ).fetchone()
                if document:
                    _import_item_catalog(db, kind, document["content"])
                    db.execute("DELETE FROM authored_documents WHERE path = ?", (path,))

            db.execute(
                """INSERT OR IGNORE INTO item_instances
                   (item_id, place_id, zone, holder_id, x, y, z, state_json, updated_at)
                   SELECT entity_id, place_id, json_extract(state_json, '$.zone'),
                          json_extract(state_json, '$.holder'), json_extract(state_json, '$.x'),
                          json_extract(state_json, '$.y'), json_extract(state_json, '$.z'),
                          state_json, updated_at
                   FROM world_state WHERE entity_type = 'item'"""
            )
            db.execute("DELETE FROM world_state WHERE entity_type = 'item'")

            placements_imported = db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'item_placements_imported_at'"
            ).fetchone()
            if not placements_imported:
                self._import_item_placements(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('item_placements_imported_at', ?)",
                    (_utc_now(),),
                )

            definitions_imported = db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'item_definitions_imported_at'"
            ).fetchone()
            if not definitions_imported:
                self._import_item_definitions(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('item_definitions_imported_at', ?)",
                    (_utc_now(),),
                )

            parsed_content = db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'geometry_records_imported_at'"
            ).fetchone()
            if not parsed_content:
                self._import_parsed_geometry(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('geometry_records_imported_at', ?)",
                    (_utc_now(),),
                )

            if not db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'place_records_imported_at'"
            ).fetchone():
                self._import_parsed_places(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('place_records_imported_at', ?)",
                    (_utc_now(),),
                )

            if not db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'scene_configs_imported_at'"
            ).fetchone():
                self._import_scene_configs(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('scene_configs_imported_at', ?)",
                    (_utc_now(),),
                )

            if not db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'actor_records_imported_at'"
            ).fetchone():
                self._import_actor_inputs(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('actor_records_imported_at', ?)",
                    (_utc_now(),),
                )

            if not db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'puzzle_records_imported_at'"
            ).fetchone():
                self._import_puzzle_specs(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('puzzle_records_imported_at', ?)",
                    (_utc_now(),),
                )

            if not db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'shop_and_visual_records_imported_at'"
            ).fetchone():
                self._import_stock_and_artwork(db)
                db.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('shop_and_visual_records_imported_at', ?)",
                    (_utc_now(),),
                )

            structured = db.execute(
                "SELECT 1 FROM world_meta WHERE key = 'structured_content_imported_at'"
            ).fetchone()
            if not structured:
                self._import_structured_content(db)
                db.execute(
                    "INSERT INTO world_meta(key, value) VALUES (?, ?)",
                    ("structured_content_imported_at", _utc_now()),
                )
        return created

    def _authored_paths(self) -> list[Path]:
        paths: list[Path] = []
        for root in (SCENARIO_ROOT, SCENES_ROOT):
            if root.is_dir():
                paths.extend(path for path in root.rglob("*.md") if path.is_file())
        return sorted(set(paths), key=lambda path: path.relative_to(REPO_ROOT).as_posix())

    @staticmethod
    def _import_item_placements(db: sqlite3.Connection) -> None:
        from models.contents_loader import _parse_geometry_items_table

        documents = db.execute(
            "SELECT path, content FROM authored_documents WHERE path LIKE '%/GEOMETRY.md'"
        ).fetchall()
        db.executemany(
            """INSERT INTO authored_item_placements
               (geometry_key, item_id, x, y, z, label, type_reference)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                (doc["path"], item_id, row["x"], row["y"], row["z"], row["label"], row["thing"])
                for doc in documents
                for item_id, row in _parse_geometry_items_table(doc["content"]).items()
            ),
        )

    @staticmethod
    def _import_item_definitions(db: sqlite3.Connection) -> None:
        from dataclasses import asdict
        from models.contents_loader import parse_contents_md, parse_zone_md

        documents = db.execute(
            """SELECT path, content FROM authored_documents
               WHERE path LIKE 'scenario/places/%/CONTENTS.md'
                  OR path LIKE 'scenario/places/%/zones/%.md'"""
        ).fetchall()
        for doc in documents:
            source = doc["path"]
            text = doc["content"]
            items = (parse_contents_md(text)["items"]
                     if source.endswith("/CONTENTS.md") else parse_zone_md(text))
            for item_id, item in items.items():
                fields = asdict(item)
                fields.pop("raw", None)
                fields["affordances"] = sorted(fields["affordances"])
                fields["discovered_by"] = sorted(fields["discovered_by"])
                db.execute(
                    """INSERT INTO authored_item_definitions (source_key, item_id, definition)
                       VALUES (?, ?, ?)""",
                    (source, item_id, json.dumps(fields)),
                )

    @staticmethod
    def _import_parsed_geometry(db: sqlite3.Connection) -> None:
        from engine.map_renderer import parse_geometry
        from models.geometry_loader import geometry_import_record

        documents = db.execute(
            "SELECT path, content FROM authored_documents WHERE path LIKE '%/GEOMETRY.md'"
        ).fetchall()
        for doc in documents:
            geometry = geometry_import_record(doc["content"])
            map_data = parse_geometry(doc["content"])
            for field in ("reveal_on_entry", "reveal_layout"):
                map_data[field] = sorted(map_data[field])
            db.executemany(
                "INSERT INTO authored_records (source_key, record_kind, data_json) VALUES (?, ?, ?)",
                (
                    (doc["path"], kind, json.dumps(data))
                    for kind, data in (("geometry", geometry), ("map", map_data))
                ),
            )

    @staticmethod
    def _import_parsed_places(db: sqlite3.Connection) -> None:
        from models.place_loader import parse_place_md

        documents = db.execute(
            "SELECT path, content FROM authored_documents WHERE path LIKE '%/PLACE.md'"
        ).fetchall()
        db.executemany(
            "INSERT INTO authored_records (source_key, record_kind, data_json) VALUES (?, 'place', ?)",
            ((doc["path"], json.dumps(parse_place_md(doc["content"]))) for doc in documents),
        )

    @staticmethod
    def _import_scene_configs(db: sqlite3.Connection) -> None:
        from engine.md_loader import parse_scene_config_record

        documents = {
            row["path"]: row["content"]
            for row in db.execute("SELECT path, content FROM authored_documents")
        }

        def load_text(path: Path) -> str:
            return documents.get(_repo_relative(path), "").strip()

        db.executemany(
            "INSERT INTO authored_records (source_key, record_kind, data_json) VALUES (?, 'scene_config', ?)",
            (
                (source, json.dumps(parse_scene_config_record(text, load_text=load_text)))
                for source, text in documents.items()
                if source.startswith("scenes/") or source.endswith("/PLACE.md")
            ),
        )

    @staticmethod
    def _import_actor_inputs(db: sqlite3.Connection) -> None:
        from engine.md_loader import parse_actor_record

        documents = db.execute(
            """SELECT path, content FROM authored_documents
               WHERE path LIKE '%/IDENTITY.md' OR path LIKE '%/CREATURE.md'
                  OR path LIKE '%/SOUL.md'"""
        ).fetchall()
        db.executemany(
            "INSERT INTO authored_records (source_key, record_kind, data_json) VALUES (?, ?, ?)",
            (
                (doc["path"], kind, json.dumps(parse_actor_record(doc["content"], kind)))
                for doc in documents
                for kind in (Path(doc["path"]).stem.lower(),)
            ),
        )

    @staticmethod
    def _import_puzzle_specs(db: sqlite3.Connection) -> None:
        from dataclasses import asdict
        from models.contents_loader import parse_puzzles

        documents = db.execute(
            """SELECT path, content FROM authored_documents
               WHERE path LIKE '%/CONTENTS.md' OR path LIKE '%/zones/%.md'"""
        ).fetchall()
        db.executemany(
            "INSERT INTO authored_records (source_key, record_kind, data_json) VALUES (?, 'puzzles', ?)",
            (
                (doc["path"], json.dumps({key: asdict(spec) for key, spec in parse_puzzles(doc["content"]).items()}))
                for doc in documents
            ),
        )

    @staticmethod
    def _import_stock_and_artwork(db: sqlite3.Connection) -> None:
        from engine.map_renderer import parse_visual_overlays
        from models.place_thing_loader import parse_shop_stock

        documents = db.execute(
            """SELECT path, content FROM authored_documents
               WHERE path LIKE '%/CONTENTS.md' OR path LIKE '%/VISUALS.md'"""
        ).fetchall()
        for doc in documents:
            if doc["path"].endswith("/VISUALS.md"):
                kind, data = "visual_overlays", parse_visual_overlays(doc["content"])
            else:
                kind, data = "shop_stock", parse_shop_stock(doc["content"])
            db.execute(
                "INSERT INTO authored_records (source_key, record_kind, data_json) VALUES (?, ?, ?)",
                (doc["path"], kind, json.dumps(data)),
            )

    def _import_structured_content(self, db: sqlite3.Connection) -> None:
        """Populate the first typed actor/place records from the DB's source texts."""
        documents = {
            str(row["path"]): str(row["content"])
            for row in db.execute(
                "SELECT path, content FROM authored_documents ORDER BY path"
            )
        }
        now = _utc_now()

        from models.character_loader import (
            parse_creature_md,
            parse_family_md,
            parse_npc_identity,
            parse_player_identity,
        )

        parsed_identities: dict[str, dict] = {}
        for path, content in documents.items():
            if not path.startswith(("scenario/animals/", "scenario/people/", "scenario/creatures/")):
                continue
            if Path(path).name != "IDENTITY.md":
                continue
            parsed = (
                parse_player_identity(content)
                if "/players/" in path
                else parse_npc_identity(content)
            )
            parsed_identities[path] = parsed
            db.execute(
                """INSERT OR IGNORE INTO identity_profiles
                   (identity_id, source_path, parsed_json, source_text, imported_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    path, path,
                    json.dumps(parsed, ensure_ascii=False, sort_keys=True, default=str),
                    content, now,
                ),
            )

        for path, content in documents.items():
            if not path.startswith(("scenario/animals/", "scenario/people/", "scenario/creatures/")):
                continue
            if Path(path).name != "SOUL.md":
                continue
            db.execute(
                """INSERT OR IGNORE INTO soul_profiles
                   (soul_id, source_path, instructions, imported_at)
                   VALUES (?, ?, ?, ?)""",
                (path, path, content.strip(), now),
            )

        # Legacy Haverstead profiles are individual characters too, even though
        # they have not yet been split into IDENTITY.md and SOUL.md files.
        legacy_family: dict[str, tuple[str, dict]] = {}
        family_root = "scenario/people/npcs/haversteads/"
        for path, content in documents.items():
            if not path.startswith(family_root) or Path(path).suffix.lower() != ".md":
                continue
            if Path(path).name in {"IDENTITY.md", "SOUL.md"}:
                continue
            parsed = parse_family_md(content)
            legacy_family[path] = (content, parsed)
            db.execute(
                """INSERT OR IGNORE INTO identity_profiles
                   (identity_id, source_path, parsed_json, source_text, imported_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    path, path,
                    json.dumps(parsed, ensure_ascii=False, sort_keys=True, default=str),
                    content, now,
                ),
            )

        species_templates: dict[str, str] = {}
        for path, content in documents.items():
            if not path.startswith("scenario/creatures/") or Path(path).name != "CREATURE.md":
                continue
            parsed = parse_creature_md(content)
            template_id = Path(path).parent.relative_to("scenario").as_posix()
            sibling_dir = Path(path).parent.as_posix()
            identity_path = f"{sibling_dir}/IDENTITY.md"
            soul_path = f"{sibling_dir}/SOUL.md"
            identity_data = parsed_identities.get(identity_path, {})
            species_name = _species_name(identity_data.get("race"))
            type_name = _creature_type_name(parsed.get("race", ""))
            if not species_name:
                # A standalone creature definition names a species. Variants
                # use their companion identity (e.g. Drow Mage -> Drow).
                if "/npc_archetypes/" not in path:
                    species_name = str(parsed.get("name") or Path(path).parent.name)
            species_id = _ensure_species(db, species_name, type_name, path) if species_name else ""
            creature_type_id = _ensure_creature_type(db, type_name) if type_name else None
            if species_id:
                species_templates.setdefault(species_id, template_id)
            db.execute(
                """INSERT OR IGNORE INTO character_templates
                   (template_id, name, species_id, creature_type_id, source_path,
                    profile_json, identity_id, soul_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    template_id,
                    str(parsed.get("name") or Path(path).parent.name),
                    species_id or None,
                    creature_type_id,
                    path,
                    json.dumps(parsed, ensure_ascii=False, sort_keys=True, default=str),
                    identity_path if identity_path in parsed_identities else None,
                    soul_path if soul_path in documents else None,
                ),
            )

        # Characters share one table regardless of whether their source files
        # were under animals/, people/players/, or people/npcs/.
        for path, parsed in parsed_identities.items():
            if not path.startswith(("scenario/animals/", "scenario/people/")):
                continue
            name = str(parsed.get("name") or Path(path).parent.name)
            species_name = _species_name(parsed.get("race"))
            species_id = (
                _ensure_species(
                    db, species_name, _default_creature_type(species_name), path,
                )
                if species_name else None
            )
            template_id = species_templates.get(species_id or "")
            soul_path = f"{Path(path).parent.as_posix()}/SOUL.md"
            character_id = Path(path).parent.name
            profile_json = json.dumps(parsed, ensure_ascii=False, sort_keys=True, default=str)
            db.execute(
                """INSERT OR IGNORE INTO characters
                   (character_id, display_name, species_id, template_id,
                    identity_id, soul_id, source_path, profile_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    character_id, name, species_id, template_id, path,
                    soul_path if soul_path in documents else None, path, profile_json,
                ),
            )
            inserted = db.execute(
                "SELECT 1 FROM characters WHERE character_id = ? AND source_path = ?",
                (character_id, path),
            ).fetchone()
            if inserted:
                _import_character_classes(db, character_id, path, documents[path])

        for path, (_content, parsed) in legacy_family.items():
            character_id = Path(path).stem
            name = str(parsed.get("name") or character_id)
            db.execute(
                """INSERT OR IGNORE INTO characters
                   (character_id, display_name, identity_id, source_path, profile_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    character_id, name, path, path,
                    json.dumps(parsed, ensure_ascii=False, sort_keys=True, default=str),
                ),
            )

        self._import_place_records(db, documents, parsed_identities, species_templates, now)

    def _import_place_records(
        self,
        db: sqlite3.Connection,
        documents: dict[str, str],
        parsed_identities: dict[str, dict],
        species_templates: dict[str, str],
        now: str,
    ) -> None:
        """Import logical place hierarchy and authored resident instances."""
        place_docs = {
            path: content for path, content in documents.items()
            if path.startswith("scenario/places/") and Path(path).name == "PLACE.md"
        }
        db.execute(
            """INSERT OR IGNORE INTO zones
               (zone_id, parent_zone_id, zone_kind, name, description, metadata_json)
               VALUES ('places', NULL, 'world', 'World', '', '{}')"""
        )
        for path in sorted(place_docs, key=lambda item: (item.count("/"), item)):
            place_dir = Path(path).parent
            relative_path = place_dir.relative_to("scenario/places")
            relative = relative_path.as_posix()
            zone_id = "places" if relative == "." else f"places/{relative}"
            parent_relative = relative_path.parent.as_posix()
            parent_path = (
                "scenario/places/PLACE.md" if parent_relative == "."
                else f"scenario/places/{parent_relative}/PLACE.md"
            )
            parent_id = (
                "places" if parent_relative == "." else f"places/{parent_relative}"
            ) if (
                parent_path in place_docs and zone_id != "places"
            ) else "places"
            title = _document_title(place_docs[path], fallback=place_dir.name)
            description = _markdown_section(place_docs[path], "Description and Atmosphere")
            if zone_id != "places":
                db.execute(
                    """INSERT OR IGNORE INTO zones
                       (zone_id, parent_zone_id, zone_kind, name, description,
                        source_path, metadata_json)
                       VALUES (?, ?, 'place', ?, ?, ?, '{}')""",
                    (zone_id, parent_id, title, description, path),
                )
            facts = _markdown_bullets(_markdown_section(place_docs[path], "Shared Facts"))
            facts.extend(_markdown_bullets(_markdown_section(place_docs[path], "Lore")))
            for order, fact in enumerate(facts):
                fact_id = f"{zone_id}#fact-{order + 1}"
                db.execute(
                    """INSERT OR IGNORE INTO zone_facts
                       (fact_id, zone_id, fact_text, visibility, source_path, source_order)
                       VALUES (?, ?, ?, 'shared', ?, ?)""",
                    (fact_id, zone_id, fact, path, order),
                )

        for path, content in place_docs.items():
            place_dir = Path(path).parent
            relative = place_dir.relative_to("scenario/places").as_posix()
            zone_id = "places" if relative == "." else f"places/{relative}"
            for child_name, child_description in _place_zone_sections(content).items():
                child_id = f"{zone_id}#{_slug(child_name)}"
                db.execute(
                    """INSERT OR IGNORE INTO zones
                       (zone_id, parent_zone_id, zone_kind, name, description,
                        source_path, metadata_json)
                       VALUES (?, ?, 'subzone', ?, ?, ?, '{}')""",
                    (child_id, zone_id, child_name, child_description, path),
                )
            resident_sections = _resident_character_sections(content)
            for character_id, config in resident_sections.items():
                identity_path = config.get("identity_file", "").strip()
                soul_path = config.get("soul_file", "").strip()
                creature_path = (
                    config.get("creature_file", "")
                    or config.get("stat_block_file", "")
                ).strip()
                template_id = (
                    Path(creature_path).parent.relative_to("scenario").as_posix()
                    if creature_path.startswith("scenario/creatures/") else None
                )
                if template_id and not db.execute(
                    "SELECT 1 FROM character_templates WHERE template_id = ?",
                    (template_id,),
                ).fetchone():
                    template_id = None
                identity_data = parsed_identities.get(identity_path, {})
                species_name = _species_name(identity_data.get("race"))
                species_id = (
                    _ensure_species(
                        db, species_name, _default_creature_type(species_name), identity_path,
                    )
                    if species_name else None
                )
                if species_id is None and template_id:
                    row = db.execute(
                        "SELECT species_id FROM character_templates WHERE template_id = ?",
                        (template_id,),
                    ).fetchone()
                    species_id = str(row["species_id"]) if row and row["species_id"] else None
                parsed = dict(identity_data)
                parsed["instance_config"] = config
                display_name = str(identity_data.get("name") or character_id)
                source_path = f"{path}#{character_id}"
                db.execute(
                    """INSERT OR IGNORE INTO characters
                       (character_id, display_name, species_id, template_id,
                        identity_id, soul_id, source_path, profile_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        character_id, display_name, species_id, template_id,
                        identity_path if identity_path in parsed_identities else None,
                        soul_path if soul_path in documents else None,
                        source_path,
                        json.dumps(parsed, ensure_ascii=False, sort_keys=True, default=str),
                    ),
                )
                position = _parse_position(config.get("position", ""))
                db.execute(
                    """INSERT OR IGNORE INTO character_state
                       (character_id, zone_id, x, y, z, state_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        character_id, zone_id,
                        position[0] if position else None,
                        position[1] if position else None,
                        position[2] if position else None,
                        json.dumps({"authored_place": zone_id}), now,
                    ),
                )

        self._import_geometry_records(db, documents, place_docs)

    def _import_geometry_records(
        self,
        db: sqlite3.Connection,
        documents: dict[str, str],
        place_docs: dict[str, str],
    ) -> None:
        """Import legacy map outlines as planar surfaces, never as 3D volumes."""
        place_zones = {
            path: ("places" if Path(path).parent == Path("scenario/places")
                   else f"places/{Path(path).parent.relative_to('scenario/places').as_posix()}")
            for path in place_docs
        }
        # Register every geometry-defined zone before resolving map links so a
        # destination does not depend on the order files happen to be read.
        for source_path, content in documents.items():
            if (
                not source_path.startswith("scenario/places/")
                or Path(source_path).name != "GEOMETRY.md"
            ):
                continue
            place_path = f"{Path(source_path).parent.as_posix()}/PLACE.md"
            owner_zone_id = place_zones.get(place_path)
            if not owner_zone_id:
                continue
            for row in _markdown_table(content, "Zones"):
                name = str(row.get("name", "")).strip()
                if not name:
                    continue
                child_id = f"{owner_zone_id}#{_slug(name)}"
                db.execute(
                    """INSERT OR IGNORE INTO zones
                       (zone_id, parent_zone_id, zone_kind, name, source_path)
                       VALUES (?, ?, 'subzone', ?, ?)""",
                    (child_id, owner_zone_id, name.replace("_", " ").title(), source_path),
                )
        known_zone_ids = {
            str(row[0]) for row in db.execute("SELECT zone_id FROM zones")
        }
        for source_path, content in documents.items():
            if (
                not source_path.startswith("scenario/places/")
                or Path(source_path).name != "GEOMETRY.md"
            ):
                continue
            place_dir = Path(source_path).parent
            place_path = f"{place_dir.as_posix()}/PLACE.md"
            if place_path not in place_zones:
                continue
            owner_zone_id = place_zones[place_path]
            scene = _geometry_scene_metadata(content)
            frame_id = f"{owner_zone_id}@local"
            origin = _parse_position(scene.get("origin", "")) or (
                0.0, 0.0, _float_or_none(scene.get("z_level")) or 0.0,
            )
            db.execute(
                """INSERT OR IGNORE INTO spatial_frames
                   (frame_id, owner_zone_id, origin_x, origin_y, origin_z,
                    width, height, units, transform_json, source_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    frame_id, owner_zone_id, origin[0], origin[1], origin[2],
                    _float_or_none(scene.get("width")), _float_or_none(scene.get("height")),
                    str(scene.get("units") or "feet"),
                    json.dumps({"authored_scene": scene}, sort_keys=True), source_path,
                ),
            )

            # GEOMETRY.md's render_z is a drawing layer, not elevation. These
            # old XY polygons are therefore stored on a neutral scene plane.
            zones_by_name: dict[str, str] = {}
            for index, row in enumerate(_markdown_table(content, "Zones")):
                name = str(row.get("name", "")).strip()
                coords = _parse_vertices(str(row.get("vertices", "")), origin[2])
                if not name or len(coords) < 3:
                    continue
                logical_zone = f"{owner_zone_id}#{_slug(name)}"
                zones_by_name[_slug(name)] = logical_zone
                db.execute(
                    """INSERT OR IGNORE INTO zones
                       (zone_id, parent_zone_id, zone_kind, name, description,
                        source_path, metadata_json)
                       VALUES (?, ?, 'subzone', ?, '', ?, ?)""",
                    (logical_zone, owner_zone_id, name.replace("_", " ").title(), source_path,
                     json.dumps({
                         "render_z": row.get("render_z"),
                         "auto_wall": row.get("auto_wall"),
                     })),
                )
                geometry_id = f"{frame_id}:outline:{_slug(name)}"
                _insert_geometry_path(db, frame_id, geometry_id, "surface", coords, closed=True)
                db.execute(
                    """INSERT OR IGNORE INTO zone_outlines(zone_id, geometry_id, source_path)
                       VALUES (?, ?, ?)""",
                    (logical_zone, geometry_id, source_path),
                )

            for index, row in enumerate(_markdown_table(content, "Landmarks")):
                name = str(row.get("name", "")).strip()
                point = _parse_vertices(
                    f"({row.get('x', '')},{row.get('y', '')},{row.get('z', origin[2])})",
                    origin[2],
                )
                if not name or not point:
                    continue
                feature_id = f"{frame_id}:landmark:{_slug(name)}"
                db.execute(
                    """INSERT OR IGNORE INTO spatial_features
                       (feature_id, feature_kind, name, source_path)
                       VALUES (?, 'landmark', ?, ?)""",
                    (feature_id, name.replace("_", " ").title(), source_path),
                )
                geometry_id = f"{feature_id}:point"
                _insert_geometry_path(db, frame_id, geometry_id, "point", point[:1], closed=False)
                db.execute(
                    """INSERT OR IGNORE INTO feature_geometries(feature_id, geometry_id)
                       VALUES (?, ?)""",
                    (feature_id, geometry_id),
                )

            for index, row in enumerate(_markdown_table(content, "Impassable")):
                description = str(row.get("description", "")).strip()
                points = _parse_vertices(str(row.get("vertices", "")), origin[2])
                if not description or len(points) < 3:
                    continue
                feature_id = f"{frame_id}:impassable:{index}:{_slug(description)}"
                db.execute(
                    """INSERT OR IGNORE INTO spatial_features
                       (feature_id, feature_kind, name, description, source_path)
                       VALUES (?, 'impassable_area', ?, ?, ?)""",
                    (feature_id, description, description, source_path),
                )
                geometry_id = f"{feature_id}:surface"
                _insert_geometry_path(db, frame_id, geometry_id, "surface", points, closed=True)
                db.execute(
                    """INSERT OR IGNORE INTO feature_geometries(feature_id, geometry_id)
                       VALUES (?, ?)""",
                    (feature_id, geometry_id),
                )

            for row in _markdown_table(content, "Connections"):
                name = str(row.get("name", "")).strip()
                destination = str(row.get("destination", "")).strip().rstrip("/")
                if destination == "":
                    destination = "places"
                if destination not in known_zone_ids:
                    continue
                if not name:
                    continue
                connection_id = f"{frame_id}:connection:{_slug(name)}"
                x, y, z = (_float_or_none(row.get(axis)) for axis in ("x", "y", "z"))
                anchor_id = None
                if x is not None and y is not None:
                    anchor_id = f"{connection_id}:anchor"
                    anchor_point = (x, y, origin[2] if z is None else z)
                    _insert_geometry_path(
                        db, frame_id, anchor_id, "point", [anchor_point], closed=False,
                    )
                db.execute(
                    """INSERT OR IGNORE INTO zone_connections
                       (connection_id, from_zone_id, to_zone_id, connection_kind,
                        name, anchor_geometry_id, source_path)
                       VALUES (?, ?, ?, 'path', ?, ?, ?)""",
                    (connection_id, owner_zone_id, destination, name, anchor_id, source_path),
                )

            named_zones = dict(zones_by_name)
            for zone_name in _place_zone_sections(place_docs[place_path]):
                named_zones.setdefault(_slug(zone_name), f"{owner_zone_id}#{_slug(zone_name)}")
            for row in _markdown_table(content, "Visibility"):
                from_zone = named_zones.get(_slug(str(row.get("from_zone", ""))))
                to_zone = named_zones.get(_slug(str(row.get("to_zone", ""))))
                max_range = _float_or_none(row.get("max_range_ft"))
                if from_zone and to_zone and max_range is not None:
                    db.execute(
                        """INSERT OR IGNORE INTO zone_visibility
                           (from_zone_id, to_zone_id, max_range, source_path)
                           VALUES (?, ?, ?, ?)""",
                        (from_zone, to_zone, max_range, source_path),
                    )

    @staticmethod
    def _create_schema(db: sqlite3.Connection) -> None:
        # executescript() would commit the bootstrap lock before running DDL.
        schema = """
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

            CREATE TABLE IF NOT EXISTS item_catalog_entries (
                catalog TEXT NOT NULL,
                type_id TEXT NOT NULL,
                name TEXT NOT NULL,
                properties_json TEXT NOT NULL,
                PRIMARY KEY (catalog, type_id)
            );

            CREATE TABLE IF NOT EXISTS authored_records (
                source_key TEXT NOT NULL,
                record_kind TEXT NOT NULL,
                data_json TEXT NOT NULL,
                PRIMARY KEY (source_key, record_kind)
            );

            CREATE TABLE IF NOT EXISTS authored_item_definitions (
                source_key TEXT NOT NULL,
                item_id TEXT NOT NULL,
                definition TEXT NOT NULL,
                PRIMARY KEY (source_key, item_id)
            );

            CREATE TABLE IF NOT EXISTS authored_item_placements (
                geometry_key TEXT NOT NULL,
                item_id TEXT NOT NULL,
                x REAL NOT NULL,
                y REAL NOT NULL,
                z REAL NOT NULL,
                label TEXT NOT NULL,
                type_reference TEXT NOT NULL,
                PRIMARY KEY (geometry_key, item_id)
            );

            CREATE TABLE IF NOT EXISTS item_instances (
                item_id TEXT PRIMARY KEY,
                place_id TEXT NOT NULL,
                zone TEXT,
                holder_id TEXT,
                x REAL,
                y REAL,
                z REAL,
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS item_instances_place_idx ON item_instances(place_id);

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

            CREATE TABLE IF NOT EXISTS session_turns (
                checkpoint_dir TEXT NOT NULL,
                turn INTEGER NOT NULL,
                place_id TEXT NOT NULL,
                turn_data TEXT NOT NULL,
                saved_at TEXT NOT NULL,
                PRIMARY KEY (checkpoint_dir, turn)
            );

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

            CREATE TABLE IF NOT EXISTS creature_types (
                creature_type_id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            );

            CREATE TABLE IF NOT EXISTS species (
                species_id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                creature_type_id TEXT REFERENCES creature_types(creature_type_id),
                source_path TEXT REFERENCES authored_documents(path)
            );

            CREATE TABLE IF NOT EXISTS species_abilities (
                species_id TEXT NOT NULL REFERENCES species(species_id) ON DELETE CASCADE,
                ability_id TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                parameters_json TEXT NOT NULL DEFAULT '{}',
                source_path TEXT REFERENCES authored_documents(path),
                PRIMARY KEY (species_id, ability_id)
            );

            CREATE TABLE IF NOT EXISTS identity_profiles (
                identity_id TEXT PRIMARY KEY,
                source_path TEXT NOT NULL UNIQUE REFERENCES authored_documents(path),
                parsed_json TEXT NOT NULL DEFAULT '{}',
                source_text TEXT NOT NULL,
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS soul_profiles (
                soul_id TEXT PRIMARY KEY,
                source_path TEXT NOT NULL UNIQUE REFERENCES authored_documents(path),
                instructions TEXT NOT NULL,
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS character_templates (
                template_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                species_id TEXT REFERENCES species(species_id),
                creature_type_id TEXT REFERENCES creature_types(creature_type_id),
                source_path TEXT NOT NULL UNIQUE REFERENCES authored_documents(path),
                profile_json TEXT NOT NULL DEFAULT '{}',
                identity_id TEXT REFERENCES identity_profiles(identity_id),
                soul_id TEXT REFERENCES soul_profiles(soul_id)
            );

            CREATE TABLE IF NOT EXISTS characters (
                character_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                species_id TEXT REFERENCES species(species_id),
                template_id TEXT REFERENCES character_templates(template_id),
                identity_id TEXT REFERENCES identity_profiles(identity_id),
                soul_id TEXT REFERENCES soul_profiles(soul_id),
                source_path TEXT NOT NULL UNIQUE,
                profile_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS character_classes (
                class_id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                class_kind TEXT NOT NULL DEFAULT 'adventuring',
                definition_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS character_class_memberships (
                character_id TEXT NOT NULL REFERENCES characters(character_id) ON DELETE CASCADE,
                class_id TEXT NOT NULL REFERENCES character_classes(class_id),
                level INTEGER,
                specialization TEXT NOT NULL DEFAULT '',
                rank TEXT NOT NULL DEFAULT '',
                is_concealed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (character_id, class_id)
            );

            CREATE TABLE IF NOT EXISTS zones (
                zone_id TEXT PRIMARY KEY,
                parent_zone_id TEXT REFERENCES zones(zone_id),
                zone_kind TEXT NOT NULL DEFAULT 'place',
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                source_path TEXT REFERENCES authored_documents(path),
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS zones_parent_idx ON zones(parent_zone_id);

            CREATE TABLE IF NOT EXISTS zone_facts (
                fact_id TEXT PRIMARY KEY,
                zone_id TEXT NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE,
                fact_text TEXT NOT NULL,
                visibility TEXT NOT NULL DEFAULT 'shared',
                source_path TEXT REFERENCES authored_documents(path),
                source_order INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS zone_facts_zone_idx
                ON zone_facts(zone_id, source_order);

            CREATE TABLE IF NOT EXISTS spatial_frames (
                frame_id TEXT PRIMARY KEY,
                owner_zone_id TEXT NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE,
                origin_x REAL NOT NULL DEFAULT 0,
                origin_y REAL NOT NULL DEFAULT 0,
                origin_z REAL NOT NULL DEFAULT 0,
                width REAL,
                height REAL,
                units TEXT NOT NULL DEFAULT 'feet',
                transform_json TEXT NOT NULL DEFAULT '{}',
                source_path TEXT REFERENCES authored_documents(path)
            );

            CREATE TABLE IF NOT EXISTS spatial_geometries (
                geometry_id TEXT PRIMARY KEY,
                frame_id TEXT NOT NULL REFERENCES spatial_frames(frame_id) ON DELETE CASCADE,
                geometry_kind TEXT NOT NULL CHECK (
                    geometry_kind IN ('polyhedron', 'surface', 'polyline', 'point')
                ),
                is_closed INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS zone_volumes (
                zone_id TEXT NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE,
                geometry_id TEXT NOT NULL UNIQUE REFERENCES spatial_geometries(geometry_id),
                PRIMARY KEY (zone_id, geometry_id)
            );

            CREATE TABLE IF NOT EXISTS zone_outlines (
                zone_id TEXT NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE,
                geometry_id TEXT NOT NULL UNIQUE REFERENCES spatial_geometries(geometry_id),
                source_path TEXT NOT NULL REFERENCES authored_documents(path),
                PRIMARY KEY (zone_id, geometry_id)
            );

            CREATE TRIGGER IF NOT EXISTS zone_volumes_require_closed_polyhedron
            BEFORE INSERT ON zone_volumes
            WHEN NOT EXISTS (
                SELECT 1 FROM spatial_geometries
                WHERE geometry_id = NEW.geometry_id
                  AND geometry_kind = 'polyhedron' AND is_closed = 1
            )
            BEGIN
                SELECT RAISE(ABORT, 'zone volumes require a closed polyhedron');
            END;

            CREATE TRIGGER IF NOT EXISTS zone_outlines_require_surface
            BEFORE INSERT ON zone_outlines
            WHEN NOT EXISTS (
                SELECT 1 FROM spatial_geometries
                WHERE geometry_id = NEW.geometry_id AND geometry_kind = 'surface'
            )
            BEGIN
                SELECT RAISE(ABORT, 'zone outlines require a surface geometry');
            END;

            CREATE TABLE IF NOT EXISTS geometry_vertices (
                geometry_id TEXT NOT NULL REFERENCES spatial_geometries(geometry_id) ON DELETE CASCADE,
                vertex_id INTEGER NOT NULL,
                x REAL NOT NULL,
                y REAL NOT NULL,
                z REAL NOT NULL,
                PRIMARY KEY (geometry_id, vertex_id)
            );

            CREATE TABLE IF NOT EXISTS geometry_faces (
                geometry_id TEXT NOT NULL REFERENCES spatial_geometries(geometry_id) ON DELETE CASCADE,
                face_id INTEGER NOT NULL,
                PRIMARY KEY (geometry_id, face_id)
            );

            CREATE TABLE IF NOT EXISTS geometry_face_vertices (
                geometry_id TEXT NOT NULL,
                face_id INTEGER NOT NULL,
                ordinal INTEGER NOT NULL,
                vertex_id INTEGER NOT NULL,
                PRIMARY KEY (geometry_id, face_id, ordinal),
                FOREIGN KEY (geometry_id, face_id)
                    REFERENCES geometry_faces(geometry_id, face_id) ON DELETE CASCADE,
                FOREIGN KEY (geometry_id, vertex_id)
                    REFERENCES geometry_vertices(geometry_id, vertex_id)
            );

            CREATE TABLE IF NOT EXISTS geometry_face_rules (
                geometry_id TEXT NOT NULL,
                face_id INTEGER NOT NULL,
                blocks_movement INTEGER NOT NULL DEFAULT 0,
                blocks_sight INTEGER NOT NULL DEFAULT 0,
                portal_id TEXT,
                effect_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (geometry_id, face_id),
                FOREIGN KEY (geometry_id, face_id)
                    REFERENCES geometry_faces(geometry_id, face_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS geometry_paths (
                geometry_id TEXT NOT NULL REFERENCES spatial_geometries(geometry_id) ON DELETE CASCADE,
                path_id INTEGER NOT NULL,
                is_closed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (geometry_id, path_id)
            );

            CREATE TABLE IF NOT EXISTS geometry_path_vertices (
                geometry_id TEXT NOT NULL,
                path_id INTEGER NOT NULL,
                ordinal INTEGER NOT NULL,
                vertex_id INTEGER NOT NULL,
                PRIMARY KEY (geometry_id, path_id, ordinal),
                FOREIGN KEY (geometry_id, path_id)
                    REFERENCES geometry_paths(geometry_id, path_id) ON DELETE CASCADE,
                FOREIGN KEY (geometry_id, vertex_id)
                    REFERENCES geometry_vertices(geometry_id, vertex_id)
            );

            CREATE TABLE IF NOT EXISTS zone_connections (
                connection_id TEXT PRIMARY KEY,
                from_zone_id TEXT NOT NULL REFERENCES zones(zone_id),
                to_zone_id TEXT NOT NULL REFERENCES zones(zone_id),
                connection_kind TEXT NOT NULL DEFAULT 'path',
                name TEXT NOT NULL DEFAULT '',
                bidirectional INTEGER NOT NULL DEFAULT 1,
                anchor_geometry_id TEXT REFERENCES spatial_geometries(geometry_id),
                conditions_json TEXT NOT NULL DEFAULT '{}',
                source_path TEXT REFERENCES authored_documents(path)
            );
            CREATE INDEX IF NOT EXISTS zone_connections_from_idx
                ON zone_connections(from_zone_id);
            CREATE INDEX IF NOT EXISTS zone_connections_to_idx
                ON zone_connections(to_zone_id);

            CREATE TABLE IF NOT EXISTS zone_visibility (
                from_zone_id TEXT NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE,
                to_zone_id TEXT NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE,
                max_range REAL NOT NULL,
                source_path TEXT REFERENCES authored_documents(path),
                PRIMARY KEY (from_zone_id, to_zone_id)
            );

            CREATE TABLE IF NOT EXISTS spatial_features (
                feature_id TEXT PRIMARY KEY,
                feature_kind TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                properties_json TEXT NOT NULL DEFAULT '{}',
                source_path TEXT REFERENCES authored_documents(path)
            );

            CREATE TABLE IF NOT EXISTS feature_geometries (
                feature_id TEXT NOT NULL REFERENCES spatial_features(feature_id) ON DELETE CASCADE,
                geometry_id TEXT NOT NULL UNIQUE REFERENCES spatial_geometries(geometry_id),
                segment_order INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (feature_id, geometry_id)
            );

            CREATE TABLE IF NOT EXISTS character_state (
                character_id TEXT PRIMARY KEY REFERENCES characters(character_id) ON DELETE CASCADE,
                zone_id TEXT REFERENCES zones(zone_id),
                x REAL,
                y REAL,
                z REAL,
                state_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS character_state_zone_idx
                ON character_state(zone_id);
            """
        statement = ""
        for line in schema.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ""
        if statement.strip():
            raise RuntimeError("Incomplete world schema statement")
        db.execute(
            "INSERT OR REPLACE INTO world_meta(key, value) VALUES (?, ?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )

    def _check_schema(self, db: sqlite3.Connection) -> None:
        try:
            row = db.execute(
                "SELECT value FROM world_meta WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                f"World DB at {self.path} is missing its schema; move it aside "
                "or select another DRIFTMOOR_WORLD_DB."
            ) from exc
        if row is None or int(row["value"]) not in {1, SCHEMA_VERSION}:
            found = row["value"] if row else "none"
            raise RuntimeError(
                f"World DB schema {found} cannot be migrated to expected "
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
            if entity_type == "item":
                row = db.execute(
                    "SELECT state_json FROM item_instances WHERE item_id = ?", (entity_id,),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT state_json FROM world_state WHERE entity_type = ? AND entity_id = ?",
                    (entity_type, entity_id),
                ).fetchone()
        return json.loads(row["state_json"]) if row else None

    def state_rows(self, place_id: str, entity_type: str | None = None) -> list[dict]:
        with self.connect() as db:
            rows = []
            if entity_type in (None, "item"):
                rows.extend(db.execute(
                    """SELECT 'item' AS entity_type, item_id AS entity_id, place_id, state_json
                       FROM item_instances WHERE place_id = ?""",
                    (place_id,),
                ))
            if entity_type != "item":
                query = """SELECT entity_type, entity_id, place_id, state_json
                           FROM world_state WHERE place_id = ?"""
                args = (place_id,)
                if entity_type is not None:
                    query += " AND entity_type = ?"
                    args += (entity_type,)
                rows.extend(db.execute(query, args))
        return [
            {
                "entity_type": row["entity_type"],
                "entity_id": row["entity_id"],
                "place_id": row["place_id"],
                "state": json.loads(row["state_json"]),
            }
            for row in rows
        ]

    def states_in_place(self, place_id: str, entity_type: str | None = None) -> dict[str, dict]:
        return {row["entity_id"]: row["state"] for row in self.state_rows(place_id, entity_type)}

    def items_moved_from(self, place_id: str, authored_ids: Iterable[str]) -> set[str]:
        candidates = set(authored_ids)
        if not candidates:
            return set()
        with self.connect() as db:
            rows = db.execute(
                """SELECT item_id FROM item_instances
                   WHERE place_id != ? AND item_id NOT IN (
                       SELECT item_id FROM authored_item_placements
                       GROUP BY item_id HAVING COUNT(*) > 1
                   )""",
                (place_id,),
            )
            return {row["item_id"] for row in rows if row["item_id"] in candidates}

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

    def checkpoint_records(self, checkpoint_dir: Path) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT turn_data FROM session_turns WHERE checkpoint_dir = ? ORDER BY turn",
                (str(checkpoint_dir.resolve()),),
            ).fetchall()
        return [json.loads(row["turn_data"]) for row in rows]

    def checkpoint_directories(self) -> list[Path]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT checkpoint_dir FROM session_turns GROUP BY checkpoint_dir "
                "ORDER BY MAX(saved_at) DESC, checkpoint_dir DESC"
            ).fetchall()
        return [Path(row["checkpoint_dir"]) for row in rows]

    def save_states(self, updates: list[dict], *, checkpoint=None) -> None:
        """Atomically save world changes, events and the completed turn."""
        now = _utc_now()
        with self.connect() as db:
            if checkpoint is not None:
                directory, record = checkpoint
                db.execute(
                    """INSERT INTO session_turns (checkpoint_dir, turn, place_id, turn_data, saved_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(checkpoint_dir, turn) DO UPDATE SET place_id = excluded.place_id,
                           turn_data = excluded.turn_data, saved_at = excluded.saved_at""",
                    (str(directory.resolve()), record["turn"], record["scene_place_path"],
                     json.dumps(record, default=str), now),
                )
            for update in updates:
                entity_type = str(update["entity_type"])
                entity_id = str(update["entity_id"])
                place_id = str(update.get("place_id", ""))
                state = update.get("state") or {}
                payload = json.dumps(
                    state, ensure_ascii=False, sort_keys=True, default=str,
                )
                if entity_type == "item":
                    old = db.execute(
                        "SELECT place_id, state_json FROM item_instances WHERE item_id = ?",
                        (entity_id,),
                    ).fetchone()
                else:
                    old = db.execute(
                        "SELECT place_id, state_json FROM world_state WHERE entity_type = ? AND entity_id = ?",
                        (entity_type, entity_id),
                    ).fetchone()
                if old and old["place_id"] == place_id and old["state_json"] == payload:
                    continue
                if entity_type == "item":
                    db.execute(
                        """INSERT INTO item_instances
                           (item_id, place_id, zone, holder_id, x, y, z, state_json, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(item_id) DO UPDATE SET place_id = excluded.place_id,
                               zone = excluded.zone, holder_id = excluded.holder_id, x = excluded.x,
                               y = excluded.y, z = excluded.z, state_json = excluded.state_json,
                               updated_at = excluded.updated_at""",
                        (entity_id, place_id, state.get("zone"), state.get("holder"),
                         state.get("x"), state.get("y"), state.get("z"), payload, now),
                    )
                else:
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


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")
    return slug or "unspecified"


def _species_name(value: object) -> str:
    """Normalize an authored species/race field to its species label."""
    name = str(value or "").strip().split(",", 1)[0].strip()
    if _creature_type_name(name):
        return ""
    return name


def _creature_type_name(value: object) -> str:
    label = str(value or "").strip()
    match = re.match(
        r"^(?:(?:tiny|small|medium|large|huge|gargantuan)\s+)?"
        r"(aberration|beast|celestial|construct|dragon|elemental|fey|fiend|"
        r"giant|humanoid|monstrosity|ooze|plant|undead)\b",
        label,
        re.IGNORECASE,
    )
    return match.group(1).title() if match else ""


def _default_creature_type(species_name: str) -> str:
    if _slug(species_name) in {
        "human", "elf", "wood_elf", "half_elf", "dwarf", "halfling",
        "gnome", "dragonborn", "tiefling", "orc", "drow", "goblin",
    }:
        return "Humanoid"
    return ""


def _ensure_creature_type(db: sqlite3.Connection, name: str) -> str:
    type_id = _slug(name)
    if type_id:
        db.execute(
            "INSERT OR IGNORE INTO creature_types(creature_type_id, name) VALUES (?, ?)",
            (type_id, name.strip().title()),
        )
    return type_id


def _ensure_species(
    db: sqlite3.Connection,
    name: str,
    creature_type: str = "",
    source_path: str | None = None,
) -> str:
    clean_name = str(name or "").strip()
    species_id = _slug(clean_name)
    if not clean_name:
        return ""
    creature_type_id = _ensure_creature_type(db, creature_type) if creature_type else None
    db.execute(
        """INSERT INTO species(species_id, name, creature_type_id, source_path)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(species_id) DO UPDATE SET
             creature_type_id=COALESCE(species.creature_type_id, excluded.creature_type_id),
             source_path=COALESCE(species.source_path, excluded.source_path)""",
        (species_id, clean_name, creature_type_id, source_path),
    )
    return species_id


def _document_title(text: str, *, fallback: str) -> str:
    match = re.search(r"^#\s+PLACE\.md\s*[—–-]\s*(.+)$", text, re.MULTILINE)
    return match.group(1).strip() if match else fallback.replace("_", " ").title()


def _markdown_section(text: str, heading: str) -> str:
    match = re.search(
        rf"^##\s+{re.escape(heading)}[^\n]*\n(.*?)(?=^##\s|\Z)",
        text,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    return match.group(1).strip() if match else ""


def _markdown_bullets(text: str) -> list[str]:
    return [
        match.group(1).strip()
        for line in text.splitlines()
        if (match := re.match(r"^\s*[-*]\s+(.+?)\s*$", line))
    ]


def _place_zone_sections(text: str) -> dict[str, str]:
    """Return named logical zones and their authored prose descriptions."""
    section = _markdown_section(text, "Zones")
    headings = list(re.finditer(r"^###\s+(.+?)\s*$", section, re.MULTILINE))
    result: dict[str, str] = {}
    for index, match in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(section)
        result[match.group(1).strip()] = section[match.end():end].strip()
    return result


def _geometry_scene_metadata(text: str) -> dict[str, str]:
    section = _markdown_section(text, "Scene")
    values: dict[str, str] = {}
    for line in section.splitlines():
        match = re.match(r"\s*[-*]\s+\*\*(.+?):\*\*\s*(.*?)\s*$", line)
        if match:
            values[_slug(match.group(1))] = match.group(2).strip()
    return values


def _markdown_table(text: str, heading: str) -> list[dict[str, str]]:
    section = _markdown_section(text, heading)
    lines = [line.strip() for line in section.splitlines() if line.strip().startswith("|")]
    if len(lines) < 2:
        return []
    headers = [cell.strip().lower() for cell in lines[0].strip("|").split("|")]
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if cells and all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in cells):
            continue
        if len(cells) != len(headers):
            continue
        rows.append(dict(zip(headers, cells)))
    return rows


def _float_or_none(value: object) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_vertices(value: str, default_z: float = 0.0) -> list[tuple[float, float, float]]:
    """Read a variable-length list of (x,y) or (x,y,z) tuples."""
    points: list[tuple[float, float, float]] = []
    for match in re.finditer(r"\(([^()]*)\)", str(value)):
        parts = [part.strip() for part in match.group(1).split(",")]
        if len(parts) not in {2, 3}:
            continue
        try:
            x, y = float(parts[0]), float(parts[1])
            z = float(parts[2]) if len(parts) == 3 else default_z
        except ValueError:
            continue
        points.append((x, y, z))
    return points


def _insert_geometry_path(
    db: sqlite3.Connection,
    frame_id: str,
    geometry_id: str,
    geometry_kind: str,
    points: list[tuple[float, float, float]],
    *,
    closed: bool,
) -> None:
    db.execute(
        """INSERT OR IGNORE INTO spatial_geometries
           (geometry_id, frame_id, geometry_kind, is_closed) VALUES (?, ?, ?, ?)""",
        (geometry_id, frame_id, geometry_kind, int(closed)),
    )
    db.execute(
        "INSERT OR IGNORE INTO geometry_paths(geometry_id, path_id, is_closed) VALUES (?, 0, ?)",
        (geometry_id, int(closed)),
    )
    for vertex_id, (x, y, z) in enumerate(points):
        db.execute(
            """INSERT OR IGNORE INTO geometry_vertices
               (geometry_id, vertex_id, x, y, z) VALUES (?, ?, ?, ?, ?)""",
            (geometry_id, vertex_id, x, y, z),
        )
        db.execute(
            """INSERT OR IGNORE INTO geometry_path_vertices
               (geometry_id, path_id, ordinal, vertex_id) VALUES (?, 0, ?, ?)""",
            (geometry_id, vertex_id, vertex_id),
        )


def _resident_character_sections(text: str) -> dict[str, dict[str, str]]:
    section = _markdown_section(text, "Resident NPCs and Creatures")
    if not section:
        return {}
    headings = list(re.finditer(r"^###\s+(\S+)\s*$", section, re.MULTILINE))
    result: dict[str, dict[str, str]] = {}
    for index, match in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(section)
        body = section[match.end():end]
        values: dict[str, str] = {}
        for line in body.splitlines():
            field = re.match(r"\s*[-*]\s+\*\*(.+?):\*\*\s*(.*?)\s*$", line)
            if field:
                values[_slug(field.group(1)).replace("_", "_")] = field.group(2).strip()
        result[match.group(1)] = values
    return result


def _parse_position(value: str) -> tuple[float, float, float] | None:
    parts = [part.strip() for part in str(value or "").split(",")]
    if len(parts) not in {2, 3}:
        return None
    try:
        coords = [float(part) for part in parts]
    except ValueError:
        return None
    if len(coords) == 2:
        coords.append(0.0)
    return coords[0], coords[1], coords[2]


def _import_character_classes(
    db: sqlite3.Connection,
    character_id: str,
    source_path: str,
    identity_text: str,
) -> None:
    match = re.search(
        r"^\s*[-*]\s+\*\*Class:\*\*\s*(.+)$",
        identity_text,
        re.MULTILINE | re.IGNORECASE,
    )
    if match:
        raw = match.group(1).strip()
        level_match = re.search(r"\bLevel\s+(\d+)\b", raw, re.IGNORECASE)
        level = int(level_match.group(1)) if level_match else None
        class_text = raw[:level_match.start()].strip(" ,") if level_match else raw
        entries = re.split(r"\s*(?:,|/|\band\b)\s*", class_text, flags=re.IGNORECASE)
        for entry in entries:
            entry = entry.strip()
            if not entry:
                continue
            specialization = ""
            specialized = re.match(r"^(.+?)\s*\((.+)\)$", entry)
            if specialized:
                entry, specialization = specialized.group(1).strip(), specialized.group(2).strip()
            _add_character_class(
                db, character_id, entry, class_kind="adventuring",
                level=level, specialization=specialization,
            )

    # NPC occupational roles are class memberships too. Keep the first
    # authored role phrase before a location/context suffix after a comma.
    # The full wording remains available in profile_json for later refinement.
    if "/npcs/" in source_path:
        role_match = re.search(
            r"^\s*[-*]\s+\*\*Role:\*\*\s*(.+)$",
            identity_text, re.MULTILINE | re.IGNORECASE,
        )
        if role_match:
            primary_role = role_match.group(1).split(",", 1)[0].split(";", 1)[0]
            for role in re.split(r"\s+and\s+", primary_role, flags=re.IGNORECASE):
                role = role.strip()
                if role:
                    _add_character_class(
                        db, character_id, role, class_kind="occupation",
                    )


def _add_character_class(
    db: sqlite3.Connection,
    character_id: str,
    name: str,
    *,
    class_kind: str,
    level: int | None = None,
    specialization: str = "",
) -> None:
    class_id = _slug(name)
    db.execute(
        """INSERT OR IGNORE INTO character_classes
           (class_id, name, class_kind, definition_json)
           VALUES (?, ?, ?, '{}')""",
        (class_id, name, class_kind),
    )
    db.execute(
        """INSERT OR IGNORE INTO character_class_memberships
           (character_id, class_id, level, specialization)
           VALUES (?, ?, ?, ?)""",
        (character_id, class_id, level, specialization),
    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_active_database: WorldDatabase | None = None


def open_resume_world_database() -> WorldDatabase:
    """Open an imported save, failing before any source import or reset."""
    database = WorldDatabase(_world_db_path())
    if not database.exists():
        raise RuntimeError(f"--resume requires an existing world database: {database.path}")
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        database._check_schema(db)
        ready = db.execute(
            "SELECT 1 FROM world_meta WHERE key = 'bootstrapped_at'",
        ).fetchone()
    if not ready:
        raise RuntimeError(f"--resume requires a completed world import: {database.path}")
    return ensure_world_database()


def ensure_world_database() -> WorldDatabase:
    """Open the selected campaign DB, importing authored Markdown if new."""
    global _active_database
    path = _world_db_path()
    if _active_database is None or _active_database.path != path:
        database = WorldDatabase(path)
        created = database.bootstrap_if_needed()
        _active_database = database
        if created:
            print(
                f"Created world database: {path} "
                f"({_authored_document_count(_active_database)} authored documents)"
            )
    return _active_database


def reset_world_database() -> WorldDatabase:
    """Rebuild the selected campaign DB from authored documents.

    Use this for a fresh simulation. Resumed sessions should call
    :func:`ensure_world_database` and keep their persisted mutable world state.
    """
    global _active_database
    path = _world_db_path()
    _active_database = None
    # SQLite sidecars belong to the same database image. A fresh run replaces
    # all authored snapshots, structured records, and mutable world state.
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    path.unlink(missing_ok=True)
    return ensure_world_database()


def _authored_document_count(database: WorldDatabase) -> int:
    with database.connect() as db:
        row = db.execute(
            "SELECT value FROM world_meta WHERE key = 'authored_document_count'"
        ).fetchone()
    return int(row["value"]) if row else 0


def read_authored_record(path: str | Path, kind: str) -> dict | list | None:
    """Return a parsed authored record, if the path belongs to the world import."""
    source = _repo_relative(path)
    if source is None:
        return None
    with ensure_world_database().connect() as db:
        row = db.execute(
            "SELECT data_json FROM authored_records WHERE source_key = ? AND record_kind = ?",
            (source, kind),
        ).fetchone()
    return json.loads(row["data_json"]) if row else None


def read_item_definitions(path: str | Path) -> dict | None:
    """Load parsed item rows for a world source, or defer to a custom loader."""
    source = _repo_relative(path)
    if not source or not source.startswith("scenario/places/"):
        return None
    if not (source.endswith("/CONTENTS.md") or "/zones/" in source):
        return None
    database = ensure_world_database()
    if not database.has_document(source):
        return None
    with database.connect() as db:
        rows = db.execute(
            """SELECT item_id, definition FROM authored_item_definitions
               WHERE source_key = ? ORDER BY rowid""",
            (source,),
        ).fetchall()
    return {
        row["item_id"]: _restore_item_definition(json.loads(row["definition"]))
        for row in rows
    }


def read_item_placements(path: str | Path) -> dict[str, dict] | None:
    """Read imported placements, with None reserved for standalone fixtures."""
    key = _repo_relative(path)
    if not key or not key.startswith("scenario/") or not key.endswith("/GEOMETRY.md"):
        return None
    database = ensure_world_database()
    if not database.has_document(path):
        raise FileNotFoundError(f"Geometry {key!r} is not present in {database.path}.")
    with database.connect() as db:
        rows = db.execute(
            """SELECT item_id, x, y, z, label, type_reference AS thing
               FROM authored_item_placements WHERE geometry_key = ? ORDER BY rowid""",
            (key,),
        ).fetchall()
    return {row["item_id"]: {key: row[key] for key in ("x", "y", "z", "label", "thing")} for row in rows}


def read_item_catalog(path: str | Path) -> list[dict[str, str]] | None:
    """Read imported catalog entries by source key. None means a custom catalog."""
    kind = _ITEM_CATALOGS.get(_repo_relative(path))
    if kind is None:
        return None
    with ensure_world_database().connect() as db:
        rows = db.execute(
            "SELECT type_id, name, properties_json FROM item_catalog_entries "
            "WHERE catalog = ? ORDER BY rowid", (kind,),
        ).fetchall()
    return [
        {"id": row["type_id"], "name": row["name"], **json.loads(row["properties_json"])}
        for row in rows
    ]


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
    if items:
        for item_id in database.items_moved_from(place_id, items):
            del items[item_id]
    rows = database.state_rows(place_id)
    # Restore item definitions and weapon payloads before character loadouts,
    # since a dropped kit weapon is reconstructed as an in-world Thing.
    rows.sort(key=lambda row: 0 if row["entity_type"] == "item" else 1)
    for row in rows:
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
            definition = state.get("definition") or {}
            if getattr(item, "furniture_profile", "") and "affordances" in definition:
                from models.thing import SUPPORTS_ITEMS

                saved = set(definition["affordances"])
                if "surface_height_ft" not in definition and SUPPORTS_ITEMS in item.affordances:
                    saved.add(SUPPORTS_ITEMS)
                item.affordances = saved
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
            # Position is world/place state and can belong to a transient
            # player actor who is not listed in this place's resident cast.
            # Restore that position even when the actor's CharacterSession
            # will be grafted into the scene later by the session runner.
            if cs is not None:
                char = cs.character
                condition = getattr(cs, "condition", None)
                if condition is not None:
                    if isinstance(state.get("condition_extensions"), dict):
                        condition.extensions = dict(state["condition_extensions"])
                    if isinstance(state.get("need_damage_minutes"), dict):
                        condition.need_damage_minutes = dict(state["need_damage_minutes"])
                if state.get("inventory") is not None:
                    char.inventory = list(state["inventory"])
                if state.get("current_hp") is not None:
                    char.current_hp = int(state["current_hp"])
                if state.get("wielded") is not None:
                    cs.wielded = list(state["wielded"])
                if state.get("held_items") is not None:
                    cs.held_items = list(state["held_items"])
                if state.get("weapons") is not None:
                    weapon_by_id = {
                        str(weapon.id): weapon
                        for weapon in (getattr(cs, "weapons", None) or [])
                    }
                    weapon_by_id.update({
                        str(getattr(item, "id", item_id)): item.weapon
                        for item_id, item in (items or {}).items()
                        if getattr(item, "weapon", None) is not None
                    })
                    cs.weapons = [
                        weapon_by_id[weapon_id]
                        for weapon_id in state["weapons"]
                        if weapon_id in weapon_by_id
                    ]
                if "pack_ids" in state:
                    pack_by_id = {
                        str(getattr(thing, "id", "")): thing
                        for thing in (getattr(cs, "pack", None) or [])
                        if getattr(thing, "id", None)
                    }
                    pack_by_id.update({
                        str(getattr(item, "id", item_id)): item
                        for item_id, item in (items or {}).items()
                        if getattr(item, "id", None)
                    })
                    cs.pack = [
                        pack_by_id[thing_id]
                        for thing_id in state["pack_ids"]
                        if thing_id in pack_by_id
                    ]
                if "armor_id" in state:
                    armor_id = state["armor_id"]
                    if armor_id is None:
                        cs.armor = None
                    elif str(getattr(getattr(cs, "armor", None), "id", "")) != str(armor_id):
                        cs.armor = next(
                            (
                                getattr(item, "armor", None)
                                for item in (items or {}).values()
                                if str(getattr(item, "id", "")) == str(armor_id)
                                and getattr(item, "armor", None) is not None
                            ),
                            getattr(cs, "armor", None),
                        )
            if state.get("x") is not None and state.get("y") is not None:
                position = Position(float(state["x"]), float(state["y"]))
                if starting_positions is not None:
                    starting_positions[row["entity_id"]] = position
                if scene_geometry is not None:
                    scene_geometry.starting_positions[row["entity_id"]] = position


def _restore_item_definition(definition: dict):
    """Recreate a runtime-created Thing (for example, a dropped kit item)."""
    from models.thing import CarryState, Effect, Interaction, Thing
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
    if isinstance(values.get("carry"), dict):
        values["carry"] = CarryState(**values["carry"])
    if "discovered_by" in values:
        values["discovered_by"] = set(values["discovered_by"])
    values["affordances"] = set(values.get("affordances") or [])
    if isinstance(weapon_data, dict):
        values["weapon"] = Weapon(**weapon_data)
    if isinstance(armor_data, dict):
        values["armor"] = Armor(**armor_data)
    return Thing(**values)
