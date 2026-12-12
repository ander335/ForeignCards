# One-time importer migrating legacy Android ForeignCards SQLite database to Neon PostgreSQL.

import argparse
import enum
import os
import random
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine

sys.path[0] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.logger_config import logger
from db.db_utils import create_db_engine, get_database_url, mask_db_url
from db.models import Base, Card, CardReview, Language, PromptSide, ReviewRating, User
from services.card_parser import parse_translations_and_context
from services.scheduler import MAX_EASE_FACTOR, MIN_EASE_FACTOR, ensure_utc

MAX_VALID_DURATION_S = 30.0
BATCH_SIZE = 1000


class LegacyGroupKind(enum.Enum):
    UNKNOWN = -1
    RED = 0
    YELLOW = 1
    YELLOW_REVISE = 2
    GREEN = 3
    BLUE = 4


LEGACY_LANGUAGE_MAP: Dict[int, Language] = {
    0: Language.ENGLISH,
    1: Language.FINNISH,
    2: Language.CZECH,
}

LEGACY_TRAIN_MODE_MAP: Dict[int, PromptSide] = {
    0: PromptSide.TERM,
    1: PromptSide.TRANSLATION,
}


def get_legacy_group_kind(group_id: Optional[int]) -> LegacyGroupKind:
    # Map legacy integer GroupId to GroupKind matching GroupManager.kt thresholds.
    if group_id is None or group_id < 0: return LegacyGroupKind.UNKNOWN
    if group_id < 1: return LegacyGroupKind.RED
    if group_id < 2: return LegacyGroupKind.YELLOW
    if group_id < 4: return LegacyGroupKind.YELLOW_REVISE
    if group_id < 20: return LegacyGroupKind.GREEN
    return LegacyGroupKind.BLUE


def classify_legacy_view(moving_group_id: Optional[int], prior_kind: LegacyGroupKind) -> ReviewRating:
    # Classify a legacy Views row into remember, forgot, or skip using prior tier to disambiguate GroupId=1.
    if moving_group_id is None or moving_group_id == -1: return ReviewRating.SKIP
    if moving_group_id == 0 or moving_group_id in (2, 3): return ReviewRating.FORGOT
    if moving_group_id >= 4: return ReviewRating.REMEMBER
    if moving_group_id == 1:
        return ReviewRating.FORGOT if prior_kind == LegacyGroupKind.YELLOW_REVISE else ReviewRating.REMEMBER
    raise ValueError(f"Unexpected MovingGroupId: {moving_group_id}")


def parse_legacy_timestamp(raw: str) -> datetime:
    # Parse legacy SQLite Views.Time string into a UTC-aware datetime.
    if not raw or not str(raw).strip(): raise ValueError("Empty legacy timestamp")
    text_val = str(raw).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text_val, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return ensure_utc(datetime.fromisoformat(text_val))


def _normalize_optional_text(val: Optional[str]) -> Optional[str]:
    # Convert empty or whitespace-only legacy strings to None.
    if val is None: return None
    cleaned = str(val).strip()
    return cleaned if cleaned else None


def compute_initial_card_schedule(group_id: Optional[int], card_id: int, now: datetime) -> Tuple[int, float, datetime]:
    # Compute initial (streak, interval_days, staggered due_at) from final legacy Cards.GroupId tier.
    kind = get_legacy_group_kind(group_id)
    rng = random.Random(card_id)
    if kind in (LegacyGroupKind.RED, LegacyGroupKind.UNKNOWN):
        return 0, 0.0, now
    if kind == LegacyGroupKind.YELLOW_REVISE:
        offset_hours = rng.uniform(0.0, 12.0)
        return 1, 1.0, now + timedelta(hours=offset_hours)
    if kind == LegacyGroupKind.YELLOW:
        offset_days = rng.uniform(0.0, 2.0)
        return 1, 2.0, now + timedelta(days=offset_days)
    if kind == LegacyGroupKind.GREEN:
        offset_days = rng.uniform(3.0, 14.0)
        return 3, round(offset_days, 1), now + timedelta(days=offset_days)
    offset_days = rng.uniform(15.0, 60.0)
    return 5, round(offset_days, 1), now + timedelta(days=offset_days)


def replay_card_views(card_id: int, raw_views: List[Tuple[float, str, Optional[int]]]) -> Tuple[List[dict], float, Optional[datetime], Optional[datetime]]:
    # Replay a card's chronological Views rows, skipping >30s anomalies while tracking GroupKind transitions.
    curr_kind = LegacyGroupKind.UNKNOWN
    streak = 0
    interval_days = 0.0
    ease = 2.5
    last_graded_at: Optional[datetime] = None
    first_view_at: Optional[datetime] = None
    review_rows: List[dict] = []

    for duration, raw_time, moving_group_id in raw_views:
        reviewed_at = parse_legacy_timestamp(raw_time)
        if first_view_at is None: first_view_at = reviewed_at
        if duration is None or duration < 0.0 or duration > MAX_VALID_DURATION_S:
            if moving_group_id is not None and moving_group_id >= 0:
                curr_kind = get_legacy_group_kind(moving_group_id)
            continue

        rating = classify_legacy_view(moving_group_id, curr_kind)
        duration_ms = int(round(duration * 1000))
        elapsed_days = max(0.0, (reviewed_at - last_graded_at).total_seconds() / 86400.0) if last_graded_at is not None else None
        prev_streak, prev_interval, prev_ease = streak, interval_days, ease

        if rating == ReviewRating.FORGOT:
            streak = 0
            interval_days = 0.0
            ease = max(MIN_EASE_FACTOR, round(prev_ease - 0.20, 2))
            last_graded_at = reviewed_at
        elif rating == ReviewRating.REMEMBER:
            streak = prev_streak + 1
            if streak == 1:
                interval_days = 1.0
            elif streak == 2:
                interval_days = 3.0
            else:
                base = max(3.0, prev_interval, elapsed_days or 0.0)
                interval_days = min(365.0, round(base * prev_ease, 1))
            ease = min(MAX_EASE_FACTOR, round(prev_ease + 0.05, 2))
            last_graded_at = reviewed_at

        review_rows.append({
            "card_id": card_id,
            "rating": rating,
            "prompt_side": None,
            "duration_ms": duration_ms,
            "elapsed_days": elapsed_days,
            "prev_streak": prev_streak,
            "prev_interval_days": prev_interval,
            "new_interval_days": interval_days,
            "prev_ease": prev_ease,
            "new_ease": ease,
            "reviewed_at": reviewed_at,
        })
        if moving_group_id is not None and moving_group_id >= 0:
            curr_kind = get_legacy_group_kind(moving_group_id)

    return review_rows, ease, last_graded_at, first_view_at


def _insert_in_batches(conn, table, rows: List[dict]) -> None:
    # Bulk-insert rows in fixed-size chunks to keep network payloads bounded.
    for i in range(0, len(rows), BATCH_SIZE):
        conn.execute(table.insert(), rows[i : i + BATCH_SIZE])


def import_legacy_sqlite(
    sqlite_path: str,
    target_engine: Engine,
    admin_user_id: int,
    admin_name: str = "Admin",
    now: Optional[datetime] = None,
    force: bool = False,
) -> Dict[str, int]:
    # Migrate legacy Android SQLite Cards, Settings, and Views into the target SQLAlchemy database.
    if not os.path.exists(sqlite_path): raise FileNotFoundError(f"SQLite file not found: {sqlite_path}")
    now_utc = ensure_utc(now or datetime.now(timezone.utc))

    Base.metadata.create_all(target_engine)
    with target_engine.connect() as conn:
        existing_cards = conn.execute(select(func.count()).select_from(Card)).scalar() or 0
        if existing_cards > 0 and not force:
            raise RuntimeError(f"Target database already contains {existing_cards} cards; pass --force to replace")

    src_conn = sqlite3.connect(sqlite_path)
    try:
        cur = src_conn.cursor()
        settings_row = cur.execute("SELECT CurrentLanguage, TrainMode FROM Settings LIMIT 1").fetchone()
        if not settings_row: raise ValueError("Legacy SQLite Settings table is empty")
        raw_lang, raw_mode = settings_row
        if raw_lang not in LEGACY_LANGUAGE_MAP: raise ValueError(f"Unknown legacy CurrentLanguage: {raw_lang}")
        if raw_mode not in LEGACY_TRAIN_MODE_MAP: raise ValueError(f"Unknown legacy TrainMode: {raw_mode}")
        active_language = LEGACY_LANGUAGE_MAP[raw_lang]
        prompt_side = LEGACY_TRAIN_MODE_MAP[raw_mode]

        raw_cards = cur.execute(
            "SELECT Id, Word, Transl, Transc, GroupId, Example, Language FROM Cards ORDER BY Id ASC"
        ).fetchall()
        valid_card_ids = {row[0] for row in raw_cards}

        raw_views_all = cur.execute(
            "SELECT CardId, Duration, Time, MovingGroupId FROM Views ORDER BY Time ASC, rowid ASC"
        ).fetchall()
    finally:
        src_conn.close()

    views_by_card: Dict[int, List[Tuple[float, str, Optional[int]]]] = {}
    orphan_views = 0
    skipped_over_30s = 0
    for card_id, duration, raw_time, moving_group_id in raw_views_all:
        if card_id not in valid_card_ids:
            orphan_views += 1
            continue
        if duration is None or duration < 0.0 or duration > MAX_VALID_DURATION_S:
            skipped_over_30s += 1
        views_by_card.setdefault(card_id, []).append((duration, raw_time, moving_group_id))

    card_rows: List[dict] = []
    all_review_rows: List[dict] = []
    for card_id, word, transl, transc, group_id, example, raw_card_lang in raw_cards:
        if raw_card_lang not in LEGACY_LANGUAGE_MAP:
            raise ValueError(f"Card #{card_id} has unknown legacy Language: {raw_card_lang}")
        term = str(word).strip()
        raw_transl = str(transl).strip()
        if not term or not raw_transl: raise ValueError(f"Card #{card_id} has empty Word or Transl")
        translations, context = parse_translations_and_context(raw_transl)

        card_views = views_by_card.get(card_id, [])
        reviews, final_ease, last_graded_at, first_view_at = replay_card_views(card_id, card_views)
        all_review_rows.extend(reviews)

        init_streak, init_interval, due_at = compute_initial_card_schedule(group_id, card_id, now_utc)
        card_rows.append({
            "id": card_id,
            "user_id": admin_user_id,
            "language": LEGACY_LANGUAGE_MAP[raw_card_lang],
            "term": term,
            "translations": list(translations),
            "context": context,
            "transcription": _normalize_optional_text(transc),
            "example": _normalize_optional_text(example),
            "streak": init_streak,
            "interval_days": init_interval,
            "ease_factor": final_ease,
            "due_at": due_at,
            "last_reviewed_at": last_graded_at,
            "is_archived": False,
            "created_at": first_view_at if first_view_at and first_view_at < now_utc else now_utc,
        })

    all_review_rows.sort(key=lambda r: (r["reviewed_at"], r["card_id"]))

    with target_engine.begin() as conn:
        if force:
            conn.execute(CardReview.__table__.delete())
            conn.execute(Card.__table__.delete())

        existing_user = conn.execute(select(User.user_id).where(User.user_id == admin_user_id)).first()
        if existing_user:
            conn.execute(
                User.__table__.update()
                .where(User.user_id == admin_user_id)
                .values(
                    is_authorized=True,
                    approval_requested=False,
                    active_language=active_language,
                    prompt_side=prompt_side,
                )
            )
        else:
            conn.execute(
                User.__table__.insert().values(
                    user_id=admin_user_id,
                    name=admin_name,
                    is_authorized=True,
                    approval_requested=False,
                    active_language=active_language,
                    prompt_side=prompt_side,
                    use_spoiler=False,
                    created_at=now_utc,
                )
            )

        _insert_in_batches(conn, Card.__table__, card_rows)
        _insert_in_batches(conn, CardReview.__table__, all_review_rows)

        if target_engine.dialect.name == "postgresql":
            conn.execute(text("SELECT setval(pg_get_serial_sequence('cards', 'id'), COALESCE((SELECT MAX(id) FROM cards), 1), true)"))
            conn.execute(text("SELECT setval(pg_get_serial_sequence('card_reviews', 'id'), COALESCE((SELECT MAX(id) FROM card_reviews), 1), true)"))

    stats = {
        "cards_imported": len(card_rows),
        "reviews_imported": len(all_review_rows),
        "orphan_views_skipped": orphan_views,
        "anomalous_views_skipped": skipped_over_30s,
    }
    logger.info(
        f"Legacy SQLite import complete: {stats['cards_imported']} cards, "
        f"{stats['reviews_imported']} reviews, {stats['orphan_views_skipped']} orphan views skipped, "
        f"{stats['anomalous_views_skipped']} >30s views skipped"
    )
    return stats


def main() -> None:
    # CLI entrypoint to run one-time Android SQLite -> Neon PostgreSQL migration.
    parser = argparse.ArgumentParser(description="Import legacy Android ForeignCards SQLite DB into Neon PostgreSQL.")
    parser.add_argument("--sqlite", required=True, help="Path to legacy Android SQLite .db file")
    parser.add_argument("--url", default=None, help="Target PostgreSQL URL (defaults to FOREIGN_CARDS_DB_URL)")
    parser.add_argument("--admin-id", type=int, default=None, help="Telegram admin user ID (defaults to TELEGRAM_ADMIN_ID)")
    parser.add_argument("--admin-name", default="Admin", help="Admin display name for users table")
    parser.add_argument("--force", action="store_true", help="Clear existing cards/card_reviews before importing")
    args = parser.parse_args()

    admin_id = args.admin_id
    if admin_id is None:
        raw_admin = os.environ.get("TELEGRAM_ADMIN_ID")
        if not raw_admin or not raw_admin.isdigit():
            raise ValueError("Provide --admin-id or set TELEGRAM_ADMIN_ID environment variable")
        admin_id = int(raw_admin)

    db_url = args.url or get_database_url("FOREIGN_CARDS_DB_URL")
    logger.info(f"Migrating {args.sqlite} -> {mask_db_url(db_url)} for admin_id={admin_id}")
    engine = create_db_engine(db_url)
    stats = import_legacy_sqlite(args.sqlite, engine, admin_user_id=admin_id, admin_name=args.admin_name, force=args.force)
    print("\n================ LEGACY IMPORT SUMMARY ================")
    for k, v in stats.items():
        print(f"  {k:26}: {v}")
    print("=======================================================\n")


if __name__ == "__main__":
    main()
