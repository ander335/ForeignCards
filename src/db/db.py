# Database access layer for Neon Serverless PostgreSQL using SQLAlchemy 2.0 ORM.

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple, Union
from sqlalchemy import and_, case, exists, func, literal, or_, select, union
from sqlalchemy.orm import sessionmaker

from core.logger_config import logger
from db.db_utils import create_db_engine
from db.models import Base, Card, CardReview, Language, PromptSide, ReviewRating, User
from services.card_parser import ParsedCard
from services.scheduler import (
    ACTIVE_RECENCY_DAYS,
    AHEAD_COOLDOWN_MINUTES,
    AHEAD_POOL_SIZE,
    OLD_DECK_CADENCE,
    compute_review_transition,
    ensure_utc,
    pick_next_card,
)

engine = None
Session = None
_user_cache: Dict[int, User] = {}
_deck_review_count_cache: Dict[Tuple[int, Language], int] = {}

EDITABLE_CARD_FIELDS = {"term", "translations", "context", "transcription", "example"}


def clear_caches() -> None:
    # Clear in-memory user and deck review count caches (e.g. on DB re-init).
    _user_cache.clear()
    _deck_review_count_cache.clear()


def _validate_translations_list(values: object) -> List[str]:
    # Validate and trim a non-empty list/tuple of non-empty translation strings.
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("Field 'translations' must be a non-empty list of strings")
    cleaned: List[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("Field 'translations' cannot contain empty items")
        cleaned.append(item.strip())
    return cleaned


def init_db(url: Optional[str] = None) -> None:
    # Initialize SQLAlchemy engine/session factory, reset caches, and verify schema tables and indexes.
    global engine, Session
    clear_caches()
    engine = create_db_engine(url)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    Base.metadata.create_all(engine)
    try:
        for table in Base.metadata.tables.values():
            for index in table.indexes:
                index.create(engine, checkfirst=True)
        logger.info("Database schema and indexes verified")
    except Exception as e:
        logger.warning(f"Index creation check failed: {e}")


@contextmanager
def db_session(commit: bool = False):
    # Provide a managed database session scope with automatic commit/rollback and closure.
    if Session is None: init_db()
    session = Session()
    try:
        yield session
        if commit: session.commit()
    except Exception:
        if commit: session.rollback()
        raise
    finally:
        session.close()


# --- User Operations ---

def get_user(user_id: int) -> Optional[User]:
    # Fetch a user by 64-bit Telegram user ID, served from write-through in-memory cache when warm.
    if user_id in _user_cache: return _user_cache[user_id]
    with db_session() as session:
        user = session.query(User).filter_by(user_id=user_id).first()
    if user is not None: _user_cache[user_id] = user
    return user


def get_user_count() -> int:
    # Return the total number of registered users in the database.
    with db_session() as session:
        return session.query(func.count(User.user_id)).scalar() or 0


def create_user_if_missing(
    user_id: int,
    name: str,
    *,
    is_authorized: bool = False,
    approval_requested: bool = False,
) -> User:
    # Return cached/existing user or create a new user record if not found.
    if user_id in _user_cache: return _user_cache[user_id]
    with db_session(commit=True) as session:
        user = session.query(User).filter_by(user_id=user_id).first()
        if user is None:
            user = User(user_id=user_id, name=name, is_authorized=is_authorized, approval_requested=approval_requested)
            session.add(user)
            session.flush()
            logger.info(f"Created new user {user_id} ({name}), authorized={is_authorized}")
    _user_cache[user_id] = user
    return user


def _update_user_fields(user_id: int, **fields) -> Optional[User]:
    # Update specified fields on an existing user record, refresh cache, and return it.
    with db_session(commit=True) as session:
        user = session.query(User).filter_by(user_id=user_id).first()
        if not user:
            logger.warning(f"User {user_id} not found for update: {list(fields.keys())}")
            return None
        for key, value in fields.items():
            setattr(user, key, value)
        session.flush()
        logger.info(f"Updated user {user_id} fields: {list(fields.keys())}")
    _user_cache[user_id] = user
    return user


def set_user_authorized(user_id: int, authorized: bool) -> None:
    # Set authorization status for a user.
    _update_user_fields(user_id, is_authorized=authorized)


def set_user_approval_requested(user_id: int, requested: bool = True) -> None:
    # Set approval requested status for a user.
    _update_user_fields(user_id, approval_requested=requested)


def update_user_settings(
    user_id: int,
    *,
    active_language: Optional[Language] = None,
    prompt_side: Optional[PromptSide] = None,
    use_spoiler: Optional[bool] = None,
) -> User:
    # Update one or more study settings on the user record and return the updated user.
    fields = {}
    if active_language is not None: fields["active_language"] = active_language
    if prompt_side is not None: fields["prompt_side"] = prompt_side
    if use_spoiler is not None: fields["use_spoiler"] = use_spoiler
    if not fields: raise ValueError("At least one user setting must be specified")
    user = _update_user_fields(user_id, **fields)
    if user is None: raise ValueError(f"User {user_id} not found")
    return user


# --- Card Operations ---

def get_card(card_id: int, user_id: Optional[int] = None) -> Optional[Card]:
    # Fetch a single card by ID, optionally enforcing ownership by user_id.
    with db_session() as session:
        query = session.query(Card).filter_by(id=card_id)
        if user_id is not None: query = query.filter_by(user_id=user_id)
        return query.first()


def find_duplicate_card(user_id: int, language: Language, term: str) -> Optional[Card]:
    # Check for an existing card with matching normalized term in (user_id, language).
    normalized = term.strip().lower()
    with db_session() as session:
        return (
            session.query(Card)
            .filter(
                Card.user_id == user_id,
                Card.language == language,
                func.lower(func.trim(Card.term)) == normalized,
            )
            .order_by(Card.is_archived.asc(), Card.id.desc())
            .first()
        )


def add_cards(user_id: int, language: Language, entries: Sequence[ParsedCard], now: Optional[datetime] = None) -> List[Card]:
    # Insert one or more parsed cards sequentially in a single transaction to preserve consecutive IDs.
    if not entries: raise ValueError("Cannot add empty card batch")
    ts = ensure_utc(now or datetime.now(timezone.utc))
    created: List[Card] = []
    with db_session(commit=True) as session:
        for entry in entries:
            translations = _validate_translations_list(entry.translations)
            ctx = entry.context.strip() if entry.context and entry.context.strip() else None
            card = Card(
                user_id=user_id,
                language=language,
                term=entry.term,
                translations=translations,
                context=ctx,
                transcription=entry.transcription,
                example=entry.example,
                due_at=ts,
                created_at=ts,
            )
            session.add(card)
            session.flush()
            created.append(card)
        logger.info(f"Added {len(created)} {language.value} card(s) for user {user_id} (#{created[0].id}..#{created[-1].id})")
        return created


def delete_cards_by_ids(user_id: int, card_ids: Sequence[int]) -> int:
    # Delete cards belonging to user_id by IDs, invalidate affected review-count caches, and return deleted count.
    if not card_ids: return 0
    affected_langs = set()
    with db_session(commit=True) as session:
        cards = session.query(Card).filter(Card.user_id == user_id, Card.id.in_(list(card_ids))).all()
        for card in cards:
            affected_langs.add(card.language)
            session.delete(card)
        deleted_count = len(cards)
        logger.info(f"Deleted {deleted_count} card(s) for user {user_id}: {list(card_ids)}")
    for lang in affected_langs:
        _deck_review_count_cache.pop((user_id, lang), None)
    return deleted_count


def update_card_field(user_id: int, card_id: int, field: str, value: Union[None, str, Sequence[str]]) -> Optional[Card]:
    # Update a single editable field on a user's card with strict boundary validation.
    if field not in EDITABLE_CARD_FIELDS: raise ValueError(f"Unsupported card field: {field}")
    if field == "translations":
        normalized: Union[None, str, List[str]] = _validate_translations_list(value)
    elif field == "term":
        if not isinstance(value, str) or not value.strip(): raise ValueError("Field 'term' cannot be empty")
        normalized = value.strip()
    else:
        if value is not None and not isinstance(value, str): raise ValueError(f"Field '{field}' must be a string or None")
        normalized = value.strip() if value and value.strip() else None
    with db_session(commit=True) as session:
        card = session.query(Card).filter_by(id=card_id, user_id=user_id).first()
        if not card: return None
        setattr(card, field, normalized)
        session.flush()
        logger.info(f"Updated card #{card_id} field '{field}' for user {user_id}")
        return card


def set_card_archived(user_id: int, card_id: int, archived: bool = True) -> Optional[Card]:
    # Soft-archive or restore a card while preserving its review history.
    with db_session(commit=True) as session:
        card = session.query(Card).filter_by(id=card_id, user_id=user_id).first()
        if not card: return None
        card.is_archived = archived
        session.flush()
        logger.info(f"Set card #{card_id} archived={archived} for user {user_id}")
        return card


def search_cards(user_id: int, query_text: str, language: Optional[Language] = None, limit: int = 10) -> List[Card]:
    # Case-insensitive ILIKE search across term, translations JSON elements, and context for a user.
    pattern = f"%{query_text.strip()}%"
    with db_session() as session:
        dialect = session.get_bind().dialect.name
        array_fn = func.jsonb_array_elements_text if dialect == "postgresql" else func.json_each
        elem = array_fn(Card.translations).table_valued("value").alias("m")
        translation_match = exists(select(literal(1)).select_from(elem).where(elem.c.value.ilike(pattern)))
        query = session.query(Card).filter(
            Card.user_id == user_id,
            or_(Card.term.ilike(pattern), translation_match, Card.context.ilike(pattern)),
        )
        if language is not None: query = query.filter(Card.language == language)
        return query.order_by(Card.is_archived.asc(), Card.id.desc()).limit(limit).all()


# --- Training & Review Operations ---
# AI Agents: Keep docs/scheduler.md updated when changing candidate queries, cadence counts/caches, or review/undo logic.

def _forget_count_subquery():
    # Correlated scalar subquery counting 'forgot' reviews for Card.id.
    return (
        select(func.count(CardReview.id))
        .where(CardReview.card_id == Card.id, CardReview.rating == ReviewRating.FORGOT)
        .correlate(Card)
        .scalar_subquery()
    )


def get_card_with_forget_count(card_id: int, user_id: Optional[int] = None) -> Tuple[Optional[Card], int]:
    # Fetch a single card and its 'forgot' count in one SQL query, optionally enforcing user_id ownership.
    with db_session() as session:
        stmt = select(Card, _forget_count_subquery().label("forget_count")).where(Card.id == card_id)
        if user_id is not None: stmt = stmt.where(Card.user_id == user_id)
        row = session.execute(stmt).first()
        if not row: return None, 0
        return row[0], int(row[1] or 0)


def get_card_forget_count(card_id: int) -> int:
    # Count reviews where this card was shown and graded 'forgot' (streak reset or kept at 0).
    with db_session() as session:
        return int(
            session.query(func.count(CardReview.id))
            .filter(CardReview.card_id == card_id, CardReview.rating == ReviewRating.FORGOT)
            .scalar()
            or 0
        )


def _query_deck_review_count(session, user_id: int, language: Language) -> int:
    # Query total non-skip review count for a user's language deck within an open session.
    return int(
        session.query(func.count(CardReview.id))
        .join(Card, Card.id == CardReview.card_id)
        .filter(Card.user_id == user_id, Card.language == language, CardReview.rating != ReviewRating.SKIP)
        .scalar()
        or 0
    )


def get_deck_review_count(user_id: int, language: Language) -> int:
    # Return cached non-skip review count for a user's language deck, loading from DB once on cold cache.
    key = (user_id, language)
    if key in _deck_review_count_cache: return _deck_review_count_cache[key]
    with db_session() as session:
        count = _query_deck_review_count(session, user_id, language)
    _deck_review_count_cache[key] = count
    return count


def _fetch_candidates_with_forgets_in_session(
    session,
    user_id: int,
    language: Language,
    limit: int = 30,
    now_utc: Optional[datetime] = None,
) -> List[Tuple[Card, int]]:
    # Fetch relearning, recent-active, due, and ahead study candidates with forget counts in one SQL query.
    ts = ensure_utc(now_utc or datetime.now(timezone.utc))
    recent_cutoff = ts - timedelta(days=ACTIVE_RECENCY_DAYS)
    cooldown_cutoff = ts - timedelta(minutes=AHEAD_COOLDOWN_MINUTES)
    staleness = func.coalesce(Card.last_reviewed_at, Card.created_at)
    is_relearning = case((and_(Card.interval_days == 0.0, Card.last_reviewed_at.is_not(None)), 1), else_=0)
    base_cond = (Card.user_id == user_id, Card.language == language, Card.is_archived.is_(False))
    ahead_limit = min(limit, AHEAD_POOL_SIZE + 1)

    relearning_sq = (
        select(Card.id)
        .where(*base_cond, Card.due_at <= ts, Card.interval_days == 0.0, Card.last_reviewed_at.is_not(None))
        .order_by(Card.due_at.asc(), Card.id.asc())
        .limit(5)
        .subquery()
    )
    recent_sq = (
        select(Card.id)
        .where(*base_cond, Card.due_at <= ts, Card.last_reviewed_at.is_not(None), Card.last_reviewed_at >= recent_cutoff, Card.streak <= 1)
        .order_by(Card.due_at.asc(), Card.id.asc())
        .limit(limit)
        .subquery()
    )
    due_sq = (
        select(Card.id)
        .where(*base_cond, Card.due_at <= ts)
        .order_by(staleness.asc(), Card.due_at.asc(), Card.id.asc())
        .limit(limit)
        .subquery()
    )
    stale_ahead_sq = (
        select(Card.id)
        .where(
            *base_cond,
            Card.due_at > ts,
            or_(Card.interval_days > 0.0, Card.last_reviewed_at.is_(None)),
            or_(Card.last_reviewed_at.is_(None), Card.last_reviewed_at < recent_cutoff),
        )
        .order_by(staleness.asc(), Card.due_at.asc(), Card.id.asc())
        .limit(limit)
        .subquery()
    )
    ahead_sq = (
        select(Card.id)
        .where(
            *base_cond,
            Card.due_at > ts,
            or_(Card.interval_days > 0.0, Card.last_reviewed_at.is_(None)),
            or_(Card.last_reviewed_at.is_(None), Card.last_reviewed_at <= cooldown_cutoff),
        )
        .order_by(Card.due_at.asc(), staleness.asc(), Card.id.asc())
        .limit(ahead_limit)
        .subquery()
    )
    ahead_fallback_sq = (
        select(Card.id)
        .where(*base_cond, Card.due_at > ts)
        .order_by(is_relearning.asc(), staleness.asc(), Card.due_at.asc(), Card.id.asc())
        .limit(5)
        .subquery()
    )
    candidate_ids = union(
        select(relearning_sq.c.id),
        select(recent_sq.c.id),
        select(due_sq.c.id),
        select(stale_ahead_sq.c.id),
        select(ahead_sq.c.id),
        select(ahead_fallback_sq.c.id),
    ).subquery()
    rows = session.execute(
        select(Card, _forget_count_subquery().label("forget_count")).where(Card.id.in_(select(candidate_ids.c.id)))
    ).all()
    return [(row[0], int(row[1] or 0)) for row in rows]


def get_study_candidates(
    user_id: int,
    language: Language,
    limit: int = 30,
    now: Optional[datetime] = None,
) -> List[Card]:
    # Fetch active study candidates (relearning, recent low-streak, stalest due, and ahead fallback) in one query.
    with db_session() as session:
        pairs = _fetch_candidates_with_forgets_in_session(session, user_id, language, limit=limit, now_utc=now)
        return [card for card, _ in pairs]


def _pick_next_from_pairs(
    pairs: Sequence[Tuple[Card, int]],
    *,
    now_utc: datetime,
    deck_reviews: int,
    last_card_id: Optional[int] = None,
    exclude_card_id: Optional[int] = None,
) -> Tuple[Optional[Card], int]:
    # Pick the next study card from (card, forget_count) pairs using 3:1 recent/old cadence.
    if not pairs: return None, 0
    prefer_old = (deck_reviews % OLD_DECK_CADENCE) == 0
    candidates = [card for card, _ in pairs]
    forget_map = {card.id: count for card, count in pairs}
    picked = pick_next_card(
        candidates, now=now_utc, last_card_id=last_card_id, exclude_card_id=exclude_card_id, prefer_old=prefer_old
    )
    if not picked: return None, 0
    return picked, forget_map[picked.id]


def fetch_next_card(
    user_id: int,
    language: Language,
    *,
    last_card_id: Optional[int] = None,
    exclude_card_id: Optional[int] = None,
    now: Optional[datetime] = None,
    limit: int = 30,
) -> Tuple[Optional[Card], int]:
    # Pick the next study card and its forget count in a single DB session (1 SQL query when review count is cached).
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    key = (user_id, language)
    queried_count: Optional[int] = None
    with db_session() as session:
        pairs = _fetch_candidates_with_forgets_in_session(session, user_id, language, limit=limit, now_utc=now_utc)
        if not pairs: return None, 0
        if key in _deck_review_count_cache:
            deck_reviews = _deck_review_count_cache[key]
        else:
            queried_count = _query_deck_review_count(session, user_id, language)
            deck_reviews = queried_count
    if queried_count is not None: _deck_review_count_cache[key] = queried_count
    return _pick_next_from_pairs(
        pairs, now_utc=now_utc, deck_reviews=deck_reviews, last_card_id=last_card_id, exclude_card_id=exclude_card_id
    )


def _apply_review_in_session(
    session,
    user_id: int,
    card_id: int,
    rating: ReviewRating,
    prompt_side: PromptSide,
    shown_at: datetime,
    now: Optional[datetime] = None,
    instant: bool = False,
) -> Tuple[Optional[Card], Optional[CardReview]]:
    # Grade a card within an existing DB session, enforcing double-tap guard and logging a CardReview row.
    card = session.query(Card).filter_by(id=card_id, user_id=user_id).first()
    if not card: raise ValueError(f"Card #{card_id} not found for user {user_id}")
    transition = compute_review_transition(card, rating, shown_at, now=now, instant=instant)
    if transition is None:
        logger.info(f"Ignored duplicate review tap on card #{card_id} for user {user_id}")
        return None, None
    card.streak = transition.new_streak
    card.interval_days = transition.new_interval_days
    card.ease_factor = transition.new_ease
    card.due_at = transition.new_due_at
    card.last_reviewed_at = transition.reviewed_at
    review = CardReview(
        card_id=card.id,
        rating=transition.rating,
        prompt_side=prompt_side,
        duration_ms=transition.duration_ms,
        elapsed_days=transition.elapsed_days,
        prev_streak=transition.prev_streak,
        prev_interval_days=transition.prev_interval_days,
        new_interval_days=transition.new_interval_days,
        prev_ease=transition.prev_ease,
        new_ease=transition.new_ease,
        reviewed_at=transition.reviewed_at,
    )
    session.add(review)
    session.flush()
    logger.info(
        f"Reviewed card #{card.id} ({rating.value}, instant={instant}, side={prompt_side.value}, dur={transition.duration_ms}ms): "
        f"streak {transition.prev_streak}->{transition.new_streak}, "
        f"interval {transition.prev_interval_days}->{transition.new_interval_days}d, "
        f"ease {transition.prev_ease}->{transition.new_ease}"
    )
    return card, review


def apply_review(
    user_id: int,
    card_id: int,
    rating: ReviewRating,
    prompt_side: PromptSide,
    shown_at: datetime,
    now: Optional[datetime] = None,
    instant: bool = False,
) -> Tuple[Optional[Card], Optional[CardReview]]:
    # Grade a card atomically, enforcing double-tap guard, updating review-count cache, and logging a CardReview row.
    with db_session(commit=True) as session:
        card, review = _apply_review_in_session(session, user_id, card_id, rating, prompt_side, shown_at, now=now, instant=instant)
    if card is not None and review is not None and review.rating != ReviewRating.SKIP:
        key = (user_id, card.language)
        if key in _deck_review_count_cache: _deck_review_count_cache[key] += 1
    return card, review


def apply_review_and_fetch_next(
    user_id: int,
    language: Language,
    card_id: int,
    rating: ReviewRating,
    prompt_side: PromptSide,
    shown_at: datetime,
    *,
    instant: bool = False,
    now: Optional[datetime] = None,
    limit: int = 30,
) -> Tuple[Optional[Card], Optional[CardReview], Optional[Card], int]:
    # Grade a card and fetch the next study card + forget count in a single DB session and transaction.
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    active_key = (user_id, language)
    queried_count: Optional[int] = None
    pairs: List[Tuple[Card, int]] = []
    deck_reviews = 0
    with db_session(commit=True) as session:
        updated_card, review = _apply_review_in_session(
            session, user_id, card_id, rating, prompt_side, shown_at, now=now_utc, instant=instant
        )
        if updated_card is None or review is None: return None, None, None, 0
        card_lang = updated_card.language
        card_key_was_cached = (user_id, card_lang) in _deck_review_count_cache
        pairs = _fetch_candidates_with_forgets_in_session(session, user_id, language, limit=limit, now_utc=now_utc)
        if pairs:
            if active_key in _deck_review_count_cache:
                delta = 1 if (language == card_lang and review.rating != ReviewRating.SKIP) else 0
                deck_reviews = _deck_review_count_cache[active_key] + delta
            else:
                # Post-flush DB count already includes the just-inserted review row.
                queried_count = _query_deck_review_count(session, user_id, language)
                deck_reviews = queried_count
    if queried_count is not None: _deck_review_count_cache[active_key] = queried_count
    if card_key_was_cached and review.rating != ReviewRating.SKIP:
        _deck_review_count_cache[(user_id, card_lang)] += 1
    next_card, next_forgets = _pick_next_from_pairs(
        pairs, now_utc=now_utc, deck_reviews=deck_reviews, last_card_id=card_id, exclude_card_id=card_id
    )
    return updated_card, review, next_card, next_forgets


def undo_review(user_id: int, review_id: int, now: Optional[datetime] = None) -> Optional[Card]:
    # Revert a specific CardReview row, update review-count cache, and restore the card's prior scheduling state.
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    decrement_key: Optional[Tuple[int, Language]] = None
    with db_session(commit=True) as session:
        review = session.query(CardReview).filter_by(id=review_id).first()
        if not review: return None
        card = session.query(Card).filter_by(id=review.card_id, user_id=user_id).first()
        if not card: return None
        prior_review = (
            session.query(CardReview)
            .filter(CardReview.card_id == card.id, CardReview.id != review.id, CardReview.rating != ReviewRating.SKIP)
            .order_by(CardReview.reviewed_at.desc(), CardReview.id.desc())
            .first()
        )
        card.streak = review.prev_streak
        card.interval_days = review.prev_interval_days
        card.ease_factor = review.prev_ease
        card.last_reviewed_at = prior_review.reviewed_at if prior_review else None
        if prior_review and review.prev_interval_days > 0.0:
            card.due_at = ensure_utc(prior_review.reviewed_at) + timedelta(days=review.prev_interval_days)
        else:
            card.due_at = now_utc
        if review.rating != ReviewRating.SKIP: decrement_key = (user_id, card.language)
        session.delete(review)
        session.flush()
        logger.info(f"Undid review #{review_id} on card #{card.id} for user {user_id}")
    if decrement_key is not None and decrement_key in _deck_review_count_cache:
        _deck_review_count_cache[decrement_key] = max(0, _deck_review_count_cache[decrement_key] - 1)
    return card


# --- Statistics ---

def get_user_stats(user_id: int, now: Optional[datetime] = None) -> Dict[str, object]:
    # Aggregate deck breakdown and recent review performance metrics for a user.
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    start_of_day = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    seven_days_ago = now_utc - timedelta(days=7)
    with db_session() as session:
        cards = session.query(Card).filter_by(user_id=user_id).all()
        by_lang: Dict[Language, Dict[str, int]] = {
            lang: {"active": 0, "due": 0, "mastered": 0, "archived": 0} for lang in Language
        }
        for c in cards:
            bucket = by_lang[c.language]
            if c.is_archived:
                bucket["archived"] += 1
            else:
                bucket["active"] += 1
                if ensure_utc(c.due_at) <= now_utc: bucket["due"] += 1
                if c.interval_days >= 14.0: bucket["mastered"] += 1

        reviews_7d = (
            session.query(CardReview)
            .join(Card, Card.id == CardReview.card_id)
            .filter(
                Card.user_id == user_id,
                CardReview.rating != ReviewRating.SKIP,
                CardReview.reviewed_at >= seven_days_ago,
            )
            .all()
        )
        today_count = sum(1 for r in reviews_7d if ensure_utc(r.reviewed_at) >= start_of_day)
        remember_7d = sum(1 for r in reviews_7d if r.rating == ReviewRating.REMEMBER)
        retention_7d = (remember_7d / len(reviews_7d) * 100.0) if reviews_7d else None
        durations = [r.duration_ms for r in reviews_7d if r.duration_ms is not None]
        avg_speed_s = (sum(durations) / len(durations) / 1000.0) if durations else None
        total_reviews = (
            session.query(func.count(CardReview.id))
            .join(Card, Card.id == CardReview.card_id)
            .filter(Card.user_id == user_id)
            .scalar()
            or 0
        )
        return {
            "by_lang": by_lang,
            "today_reviews": today_count,
            "reviews_7d": len(reviews_7d),
            "retention_7d": retention_7d,
            "avg_speed_s": avg_speed_s,
            "total_reviews": total_reviews,
        }
