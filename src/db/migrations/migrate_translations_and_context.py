# One-time Neon PostgreSQL migration splitting cards.translation into translations (JSONB) and context (TEXT).

import argparse
import json
import os
import sys
from typing import Any, Dict, List
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

sys.path[0] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.logger_config import logger
from db.db_utils import create_db_engine, get_database_url, mask_db_url

DEFAULT_MANIFEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "translations_manifest.json")


def load_and_validate_manifest(manifest_path: str) -> List[Dict[str, Any]]:
    # Load and strictly validate the pre-audited translations/context migration manifest.
    if not os.path.exists(manifest_path): raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    with open(manifest_path, "r", encoding="utf-8") as f: data = json.load(f)
    if not isinstance(data, dict): raise ValueError("Manifest root must be a JSON object")
    if data.get("schema_version") != 2: raise ValueError(f"Unsupported manifest schema_version: {data.get('schema_version')}")
    cards = data.get("cards")
    if not isinstance(cards, list) or not cards: raise ValueError("Manifest 'cards' must be a non-empty list")
    if data.get("total_cards") != len(cards):
        raise ValueError(f"Manifest total_cards ({data.get('total_cards')}) != len(cards) ({len(cards)})")

    seen_ids = set()
    for idx, entry in enumerate(cards):
        if not isinstance(entry, dict): raise ValueError(f"Manifest entry {idx} must be an object")
        cid = entry.get("id")
        if type(cid) is not int or cid <= 0: raise ValueError(f"Invalid card id at index {idx}: {cid!r}")
        if cid in seen_ids: raise ValueError(f"Duplicate card id {cid} in manifest")
        seen_ids.add(cid)
        orig = entry.get("orig")
        if not isinstance(orig, str) or not orig: raise ValueError(f"Card #{cid} missing non-empty 'orig'")
        translations = entry.get("translations")
        if not isinstance(translations, list) or not translations or any(not isinstance(t, str) or not t.strip() for t in translations):
            raise ValueError(f"Card #{cid} has invalid 'translations': {translations!r}")
        ctx = entry.get("context")
        if ctx is not None and (not isinstance(ctx, str) or not ctx.strip()):
            raise ValueError(f"Card #{cid} has invalid 'context': {ctx!r}")
    return cards


def validate_db_against_manifest(conn: Connection, entries: List[Dict[str, Any]]) -> None:
    # Verify cards schema is pre-migration and every DB row matches manifest IDs and original translation text.
    col_names = {col["name"] for col in inspect(conn).get_columns("cards")}
    if "translation" not in col_names: raise RuntimeError("Column 'cards.translation' not found (already migrated?)")
    if "translations" in col_names: raise RuntimeError("Column 'cards.translations' already exists")

    rows = conn.execute(text("SELECT id, translation FROM cards ORDER BY id ASC")).fetchall()
    db_map = {int(row[0]): row[1] for row in rows}
    manifest_map = {int(e["id"]): e for e in entries}

    if len(db_map) != len(manifest_map):
        missing = sorted(set(manifest_map) - set(db_map))[:10]
        extra = sorted(set(db_map) - set(manifest_map))[:10]
        raise RuntimeError(
            f"Card count mismatch: DB={len(db_map)}, manifest={len(manifest_map)} (missing={missing}, extra={extra})"
        )
    if set(db_map) != set(manifest_map):
        missing = sorted(set(manifest_map) - set(db_map))[:10]
        extra = sorted(set(db_map) - set(manifest_map))[:10]
        raise RuntimeError(f"Card ID set mismatch (missing={missing}, extra={extra})")

    mismatches = []
    for cid, entry in manifest_map.items():
        if db_map[cid] != entry["orig"]:
            mismatches.append((cid, db_map[cid], entry["orig"]))
            if len(mismatches) >= 5: break
    if mismatches:
        raise RuntimeError(f"Original translation drift detected (up to 5 shown): {mismatches}")


def run_migration(engine: Engine, manifest_path: str = DEFAULT_MANIFEST_PATH, *, apply: bool = False) -> Dict[str, int]:
    # Validate manifest against DB inside a single transaction and apply PostgreSQL schema/data cutover when apply=True.
    entries = load_and_validate_manifest(manifest_path)
    expected_total = len(entries)
    expected_context = sum(1 for e in entries if e["context"] is not None)
    expected_multi = sum(1 for e in entries if len(e["translations"]) > 1)
    logger.info(
        f"Loaded manifest ({expected_total} cards, {expected_multi} multi-meaning, {expected_context} with context) from {manifest_path}"
    )

    with engine.begin() as conn:
        validate_db_against_manifest(conn, entries)
        logger.info(f"Pre-migration validation passed: {expected_total} DB rows match manifest exactly")
        if not apply:
            logger.info("Dry-run complete; no schema or data changes applied")
            return {
                "applied": 0,
                "total_cards": expected_total,
                "cards_with_context": expected_context,
                "multi_meaning_cards": expected_multi,
            }

        if conn.dialect.name != "postgresql":
            raise RuntimeError(f"Apply mode requires PostgreSQL dialect, got '{conn.dialect.name}'")

        logger.info("Adding columns cards.translations (JSONB) and cards.context (TEXT)...")
        conn.execute(text("ALTER TABLE cards ADD COLUMN translations JSONB"))
        conn.execute(text("ALTER TABLE cards ADD COLUMN context TEXT"))

        payload = json.dumps(
            [{"id": e["id"], "translations": e["translations"], "context": e["context"]} for e in entries],
            ensure_ascii=False,
        )
        res = conn.execute(
            text(
                "UPDATE cards AS c "
                "SET translations = v.translations, context = v.context "
                "FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS v(id integer, translations jsonb, context text) "
                "WHERE c.id = v.id"
            ),
            {"payload": payload},
        )
        if res.rowcount != expected_total:
            raise RuntimeError(f"Expected {expected_total} updated rows, got {res.rowcount}")

        conn.execute(text("ALTER TABLE cards ALTER COLUMN translations SET NOT NULL"))
        conn.execute(
            text(
                "ALTER TABLE cards ADD CONSTRAINT ck_cards_translations_non_empty "
                "CHECK (jsonb_typeof(translations) = 'array' AND jsonb_array_length(translations) >= 1)"
            )
        )
        conn.execute(text("ALTER TABLE cards DROP COLUMN translation"))

        total_row = conn.execute(text("SELECT COUNT(*) FROM cards")).scalar()
        bad_arrays = conn.execute(
            text(
                "SELECT COUNT(*) FROM cards "
                "WHERE translations IS NULL OR jsonb_typeof(translations) != 'array' OR jsonb_array_length(translations) < 1"
            )
        ).scalar()
        ctx_row = conn.execute(text("SELECT COUNT(*) FROM cards WHERE context IS NOT NULL")).scalar()
        if total_row != expected_total: raise RuntimeError(f"Post-migration count mismatch: {total_row} != {expected_total}")
        if bad_arrays != 0: raise RuntimeError(f"Post-migration invalid/empty translations arrays found: {bad_arrays}")
        if ctx_row != expected_context: raise RuntimeError(f"Post-migration context count mismatch: {ctx_row} != {expected_context}")

        logger.info(
            f"Migration committed: total={total_row}, bad_arrays={bad_arrays}, "
            f"with_context={ctx_row}, multi_meaning={expected_multi}"
        )
        return {
            "applied": 1,
            "total_cards": int(total_row),
            "cards_with_context": int(ctx_row),
            "multi_meaning_cards": expected_multi,
        }


def main() -> None:
    # CLI entrypoint for validating or applying the translations/context Neon migration.
    parser = argparse.ArgumentParser(description="Migrate cards.translation -> cards.translations (JSONB) + cards.context (TEXT).")
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST_PATH, help="Path to translations_manifest.json")
    parser.add_argument("--url", default=None, help="PostgreSQL connection URL (defaults to FOREIGN_CARDS_DB_URL)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Validate DB against manifest without modifying schema or data")
    mode.add_argument("--apply", action="store_true", help="Execute migration in a single PostgreSQL transaction")
    args = parser.parse_args()

    db_url = args.url or get_database_url("FOREIGN_CARDS_DB_URL")
    logger.info(f"Running translations/context migration ({'APPLY' if args.apply else 'DRY-RUN'}) on {mask_db_url(db_url)}")
    engine = create_db_engine(db_url)
    summary = run_migration(engine, manifest_path=args.manifest, apply=args.apply)
    print("\n================ MIGRATION SUMMARY ================")
    for k, v in summary.items():
        print(f"  {k:22}: {v}")
    print("===================================================\n")


if __name__ == "__main__":
    main()
