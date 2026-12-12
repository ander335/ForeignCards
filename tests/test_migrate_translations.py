# Unit tests for Neon translations/context migration manifest validation, dry-run, and apply behavior.

import json
import pytest
from sqlalchemy import create_engine, text

from db.migrations.migrate_translations_and_context import (
    DEFAULT_MANIFEST_PATH,
    load_and_validate_manifest,
    run_migration,
    validate_db_against_manifest,
)


def _write_manifest(tmp_path, cards, *, total_cards=None, schema_version=2):
    path = tmp_path / "manifest.json"
    payload = {
        "schema_version": schema_version,
        "total_cards": len(cards) if total_cards is None else total_cards,
        "cards": cards,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _make_pre_migration_sqlite(rows):
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE cards (id INTEGER PRIMARY KEY, term TEXT NOT NULL, translation TEXT NOT NULL)"))
        for cid, term, transl in rows:
            conn.execute(
                text("INSERT INTO cards (id, term, translation) VALUES (:id, :term, :transl)"),
                {"id": cid, "term": term, "transl": transl},
            )
    return engine


def test_real_production_manifest_is_valid():
    entries = load_and_validate_manifest(DEFAULT_MANIFEST_PATH)
    assert len(entries) == 4095
    assert sum(1 for e in entries if e["context"] is not None) == 99


def test_manifest_validation_fails_fast_on_invalid_inputs(tmp_path):
    bad_count = _write_manifest(tmp_path, [{"id": 1, "orig": "a", "translations": ["a"], "context": None}], total_cards=2)
    with pytest.raises(ValueError, match="total_cards"):
        load_and_validate_manifest(bad_count)

    dup_ids = _write_manifest(
        tmp_path,
        [
            {"id": 1, "orig": "a", "translations": ["a"], "context": None},
            {"id": 1, "orig": "b", "translations": ["b"], "context": None},
        ],
    )
    with pytest.raises(ValueError, match="Duplicate card id"):
        load_and_validate_manifest(dup_ids)

    empty_transl = _write_manifest(tmp_path, [{"id": 1, "orig": "a", "translations": [], "context": None}])
    with pytest.raises(ValueError, match="invalid 'translations'"):
        load_and_validate_manifest(empty_transl)


def test_dry_run_validates_and_fails_fast_on_drift_or_missing_card(tmp_path):
    manifest_path = _write_manifest(
        tmp_path,
        [
            {"id": 1, "orig": "миска, чашка", "translations": ["миска", "чашка"], "context": None},
            {"id": 2, "orig": "у, возле (послелог)", "translations": ["у", "возле"], "context": "послелог"},
        ],
    )
    ok_engine = _make_pre_migration_sqlite([(1, "bowl", "миска, чашка"), (2, "vieressä", "у, возле (послелог)")])
    summary = run_migration(ok_engine, manifest_path=manifest_path, apply=False)
    assert summary == {"applied": 0, "total_cards": 2, "cards_with_context": 1, "multi_meaning_cards": 2}

    # Missing card fails fast.
    missing_engine = _make_pre_migration_sqlite([(1, "bowl", "миска, чашка")])
    with pytest.raises(RuntimeError, match="Card count mismatch"):
        run_migration(missing_engine, manifest_path=manifest_path, apply=False)

    # Orig text drift fails fast.
    drift_engine = _make_pre_migration_sqlite([(1, "bowl", "миска"), (2, "vieressä", "у, возле (послелог)")])
    with pytest.raises(RuntimeError, match="Original translation drift"):
        run_migration(drift_engine, manifest_path=manifest_path, apply=False)

    # Already migrated schema fails fast.
    migrated_engine = create_engine("sqlite:///:memory:")
    with migrated_engine.begin() as conn:
        conn.execute(text("CREATE TABLE cards (id INTEGER PRIMARY KEY, translations TEXT NOT NULL, context TEXT)"))
        with pytest.raises(RuntimeError, match="already migrated"):
            validate_db_against_manifest(conn, load_and_validate_manifest(manifest_path))


def test_apply_executes_single_postgres_transaction_and_verifies_counts(tmp_path, monkeypatch):
    manifest_path = _write_manifest(
        tmp_path,
        [
            {"id": 1, "orig": "миска, чашка", "translations": ["миска", "чашка"], "context": None},
            {"id": 2, "orig": "у (послелог)", "translations": ["у"], "context": "послелог"},
        ],
    )
    executed_sql = []

    class _FakeResult:
        def __init__(self, *, rows=None, scalar_val=None, rowcount=0):
            self._rows = rows or []
            self._scalar = scalar_val
            self.rowcount = rowcount

        def fetchall(self):
            return self._rows

        def scalar(self):
            return self._scalar

    class _FakeDialect:
        name = "postgresql"

    class _FakeConn:
        dialect = _FakeDialect()

        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed_sql.append((sql, params))
            if "SELECT id, translation FROM cards" in sql:
                return _FakeResult(rows=[(1, "миска, чашка"), (2, "у (послелог)")])
            if "UPDATE cards AS c" in sql:
                return _FakeResult(rowcount=2)
            if "SELECT COUNT(*) FROM cards WHERE context IS NOT NULL" in sql:
                return _FakeResult(scalar_val=1)
            if "jsonb_typeof(translations) !=" in sql:
                return _FakeResult(scalar_val=0)
            if "SELECT COUNT(*) FROM cards" in sql:
                return _FakeResult(scalar_val=2)
            return _FakeResult()

    class _FakeBeginCtx:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            return self._conn

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

    class _FakeEngine:
        def begin(self):
            return _FakeBeginCtx(_FakeConn())

    class _FakeInspector:
        @staticmethod
        def get_columns(table_name):
            assert table_name == "cards"
            return [{"name": "id"}, {"name": "translation"}]

    monkeypatch.setattr("db.migrations.migrate_translations_and_context.inspect", lambda conn: _FakeInspector())

    summary = run_migration(_FakeEngine(), manifest_path=manifest_path, apply=True)
    assert summary == {"applied": 1, "total_cards": 2, "cards_with_context": 1, "multi_meaning_cards": 1}

    sql_joined = "\n".join(sql for sql, _ in executed_sql)
    assert "ALTER TABLE cards ADD COLUMN translations JSONB" in sql_joined
    assert "ALTER TABLE cards ADD COLUMN context TEXT" in sql_joined
    assert "jsonb_to_recordset" in sql_joined
    assert "ALTER TABLE cards ALTER COLUMN translations SET NOT NULL" in sql_joined
    assert "ck_cards_translations_non_empty" in sql_joined
    assert "ALTER TABLE cards DROP COLUMN translation" in sql_joined
