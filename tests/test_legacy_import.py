# Unit tests for legacy Android SQLite -> SQLAlchemy importer.

import sqlite3
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import create_engine, select

from db.models import Card, CardReview, Language, PromptSide, ReviewRating, User
from db.migrations.import_legacy_sqlite import (
    LegacyGroupKind,
    classify_legacy_view,
    import_legacy_sqlite,
)


def _create_synthetic_legacy_db(path: str) -> None:
    # Build a synthetic Android cards.db covering edge cases (orphans, >30s, GroupId=1 ambiguity, NULL MovingGroupId).
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE Settings (GroupIdForAdding INTEGER, GroupIdForTraining INTEGER, GroupIdForMoving1 INTEGER, "
        "GroupIdForMoving2 INTEGER, CurrentLanguage INTEGER, TrainMode INTEGER, GreenReceiveGroupId INTEGER)"
    )
    cur.execute("INSERT INTO Settings VALUES (0, 7, 500, 100, 2, 1, 9)")
    cur.execute(
        "CREATE TABLE Cards (Id INTEGER PRIMARY KEY, Word TEXT NOT NULL, Transl TEXT NOT NULL, "
        "Transc TEXT, GroupId INTEGER, Example TEXT, Language INTEGER)"
    )
    cur.executemany(
        "INSERT INTO Cards VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (10, "dog", "собака", "дог", 0, "", 0),
            (25, "talo", "дом, здание (сущ.)", "", 2, None, 1),
            (42, "ahoj", "привет", "агой", 1, "Ahoj všichni!", 2),
            (77, "strom", "дерево", "", 8, "", 2),
            (99, "svět", "мир", "", 20, "", 2),
        ],
    )
    cur.execute(
        "CREATE TABLE Views (CardId INTEGER NOT NULL, Duration REAL NOT NULL, Time TEXT NOT NULL, MovingGroupId INTEGER)"
    )
    cur.executemany(
        "INSERT INTO Views VALUES (?, ?, ?, ?)",
        [
            # Orphan card (CardId 999 not in Cards) -> skipped.
            (999, 3.0, "2024-01-01 10:00:00", 1),
            # Card 10: Red(0) -> Yellow(1) => remember; then NULL MovingGroupId => skip.
            (10, 4.2, "2024-01-01 10:00:00", 0),
            (10, 2.5, "2024-01-01 10:05:00", 1),
            (10, 1.5, "2024-01-01 10:06:00", None),
            # Card 42: YellowRevise(2) with Duration=45s (skipped from DB, STILL updates curr_kind!) -> Yellow(1) => forgot!
            (42, 45.0, "2024-02-01 09:00:00", 2),
            (42, 3.25, "2024-02-01 09:10:00", 1),
            # Card 42: Yellow(1) -> Green(6) => remember.
            (42, 2.0, "2024-02-02 09:00:00", 6),
        ],
    )
    conn.commit()
    conn.close()


def test_classify_legacy_view_disambiguates_group_1():
    assert classify_legacy_view(1, LegacyGroupKind.RED) == ReviewRating.REMEMBER
    assert classify_legacy_view(1, LegacyGroupKind.UNKNOWN) == ReviewRating.REMEMBER
    assert classify_legacy_view(1, LegacyGroupKind.YELLOW_REVISE) == ReviewRating.FORGOT
    assert classify_legacy_view(0, LegacyGroupKind.YELLOW) == ReviewRating.FORGOT
    assert classify_legacy_view(2, LegacyGroupKind.GREEN) == ReviewRating.FORGOT
    assert classify_legacy_view(4, LegacyGroupKind.YELLOW) == ReviewRating.REMEMBER
    assert classify_legacy_view(20, LegacyGroupKind.GREEN) == ReviewRating.REMEMBER
    assert classify_legacy_view(None, LegacyGroupKind.GREEN) == ReviewRating.SKIP
    assert classify_legacy_view(-1, LegacyGroupKind.GREEN) == ReviewRating.SKIP


def test_import_legacy_sqlite_end_to_end(tmp_path):
    sqlite_path = str(tmp_path / "legacy.db")
    _create_synthetic_legacy_db(sqlite_path)
    target_engine = create_engine("sqlite:///:memory:")
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

    stats = import_legacy_sqlite(sqlite_path, target_engine, admin_user_id=98336105, admin_name="Andrew", now=now)
    assert stats == {
        "cards_imported": 5,
        "reviews_imported": 5,
        "orphan_views_skipped": 1,
        "anomalous_views_skipped": 1,
    }

    with target_engine.connect() as conn:
        user = conn.execute(select(User)).mappings().one()
        assert user["user_id"] == 98336105
        assert user["is_authorized"] is True
        assert user["active_language"] == Language.CZECH
        assert user["prompt_side"] == PromptSide.TRANSLATION

        cards = {c["id"]: c for c in conn.execute(select(Card)).mappings().all()}
        assert set(cards.keys()) == {10, 25, 42, 77, 99}
        assert cards[10]["translations"] == ["собака"]
        assert cards[10]["context"] is None
        assert cards[10]["transcription"] == "дог"
        assert cards[10]["example"] is None
        assert cards[25]["translations"] == ["дом", "здание"]
        assert cards[25]["context"] == "сущ."
        assert cards[25]["transcription"] is None
        assert cards[42]["example"] == "Ahoj všichni!"

        # Verify staggered due_at ranges by final legacy GroupId tier.
        now_naive = now.replace(tzinfo=None)
        assert cards[10]["due_at"] == now_naive
        assert now_naive <= cards[25]["due_at"] <= now_naive + timedelta(hours=12)
        assert now_naive <= cards[42]["due_at"] <= now_naive + timedelta(days=2)
        assert now_naive + timedelta(days=3) <= cards[77]["due_at"] <= now_naive + timedelta(days=14)
        assert now_naive + timedelta(days=15) <= cards[99]["due_at"] <= now_naive + timedelta(days=60)

        # Verify Card 10 and Card 42 review classifications & durations.
        r10 = conn.execute(select(CardReview).where(CardReview.card_id == 10).order_by(CardReview.reviewed_at)).mappings().all()
        assert [(r["rating"], r["duration_ms"]) for r in r10] == [
            (ReviewRating.FORGOT, 4200),
            (ReviewRating.REMEMBER, 2500),
            (ReviewRating.SKIP, 1500),
        ]

        r42 = conn.execute(select(CardReview).where(CardReview.card_id == 42).order_by(CardReview.reviewed_at)).mappings().all()
        assert [(r["rating"], r["duration_ms"]) for r in r42] == [
            (ReviewRating.FORGOT, 3250),
            (ReviewRating.REMEMBER, 2000),
        ]

    # Guard against accidental re-import without force=True.
    with pytest.raises(RuntimeError, match="already contains 5 cards"):
        import_legacy_sqlite(sqlite_path, target_engine, admin_user_id=98336105, now=now)
