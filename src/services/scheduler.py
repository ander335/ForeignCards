# Pure SRS interval math, anti-cramming guard, ID-locality picker, and <=30s duration filter.

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence, Tuple
from db.models import Card, ReviewRating

MAX_ACTIVE_DURATION_MS = 30_000
FORGOT_RELEARN_MINUTES = 3
MIN_EASE_FACTOR = 1.3
MAX_EASE_FACTOR = 3.0
MAX_INTERVAL_DAYS = 365.0
LOCALITY_RADIUS = 15
AHEAD_POOL_SIZE = 10


@dataclass(frozen=True)
class ReviewTransition:
    rating: ReviewRating
    duration_ms: Optional[int]
    elapsed_days: Optional[float]
    prev_streak: int
    new_streak: int
    prev_interval_days: float
    new_interval_days: float
    prev_ease: float
    new_ease: float
    new_due_at: datetime
    reviewed_at: datetime


def ensure_utc(dt: datetime) -> datetime:
    # Normalize naive datetimes (e.g. from SQLite) to UTC-aware datetimes.
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _compute_remember(prev_streak: int, prev_interval: float, prev_ease: float, elapsed_days: Optional[float]) -> Tuple[int, float, float]:
    # Compute (new_streak, new_interval_days, new_ease) for a 'remember' rating with anti-cramming guard.
    if prev_interval > 0.0 and elapsed_days is not None and elapsed_days < 0.5 * prev_interval:
        scaled = prev_interval * (1.0 + (prev_ease - 1.0) * (elapsed_days / prev_interval))
        return prev_streak, min(MAX_INTERVAL_DAYS, round(scaled, 1)), prev_ease
    new_streak = prev_streak + 1
    if new_streak == 1:
        new_interval = 1.0
    elif new_streak == 2:
        new_interval = 3.0
    else:
        effective_base = max(prev_interval, elapsed_days) if elapsed_days is not None else prev_interval
        new_interval = min(MAX_INTERVAL_DAYS, round(max(3.0, effective_base) * prev_ease, 1))
    new_ease = min(MAX_EASE_FACTOR, round(prev_ease + 0.05, 2))
    return new_streak, new_interval, new_ease


def compute_review_transition(card: Card, rating: ReviewRating, shown_at: datetime, now: Optional[datetime] = None) -> Optional[ReviewTransition]:
    # Compute SRS transition for a graded review; returns None on duplicate button tap.
    if rating not in (ReviewRating.REMEMBER, ReviewRating.FORGOT): raise ValueError(f"Unsupported review rating: {rating}")
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    shown_utc = ensure_utc(shown_at)
    if card.last_reviewed_at is not None and ensure_utc(card.last_reviewed_at) >= shown_utc: return None
    elapsed_days = max(0.0, (now_utc - ensure_utc(card.last_reviewed_at)).total_seconds() / 86400.0) if card.last_reviewed_at is not None else None
    raw_ms = int((now_utc - shown_utc).total_seconds() * 1000)
    duration_ms = raw_ms if 0 <= raw_ms <= MAX_ACTIVE_DURATION_MS else None
    prev_streak, prev_interval, prev_ease = card.streak, card.interval_days, card.ease_factor
    if rating == ReviewRating.FORGOT:
        new_streak = 0
        new_interval = 0.0
        new_ease = max(MIN_EASE_FACTOR, round(prev_ease - 0.20, 2))
        new_due_at = now_utc + timedelta(minutes=FORGOT_RELEARN_MINUTES)
    else:
        new_streak, new_interval, new_ease = _compute_remember(prev_streak, prev_interval, prev_ease, elapsed_days)
        new_due_at = now_utc + timedelta(days=new_interval)
    return ReviewTransition(
        rating=rating,
        duration_ms=duration_ms,
        elapsed_days=elapsed_days,
        prev_streak=prev_streak,
        new_streak=new_streak,
        prev_interval_days=prev_interval,
        new_interval_days=new_interval,
        prev_ease=prev_ease,
        new_ease=new_ease,
        new_due_at=new_due_at,
        reviewed_at=now_utc,
    )


def preview_remember_interval(card: Card, now: Optional[datetime] = None) -> float:
    # Preview the next interval in days if the card is graded 'remember' right now.
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    elapsed_days = max(0.0, (now_utc - ensure_utc(card.last_reviewed_at)).total_seconds() / 86400.0) if card.last_reviewed_at is not None else None
    _, new_interval, _ = _compute_remember(card.streak, card.interval_days, card.ease_factor, elapsed_days)
    return new_interval


def format_interval(days: float) -> str:
    # Format interval days concisely for inline button labels (e.g., '1d', '4.5d', '30d').
    if days < 1.0: return "<1d"
    rounded = round(days, 1)
    return f"{int(rounded)}d" if rounded == int(rounded) else f"{rounded:.1f}d"


def pick_next_card(
    candidates: Sequence[Card],
    now: Optional[datetime] = None,
    last_card_id: Optional[int] = None,
    exclude_card_id: Optional[int] = None,
) -> Tuple[Optional[Card], bool]:
    # Pick next study card prioritizing expired relearning cards, then ID-locality within due/ahead pool.
    if not candidates: return None, False
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    filtered = [c for c in candidates if c.id != exclude_card_id] if exclude_card_id is not None else list(candidates)
    if not filtered: filtered = list(candidates)
    due_pool = [c for c in filtered if ensure_utc(c.due_at) <= now_utc]
    if due_pool:
        is_ahead = False
        relearning = [c for c in due_pool if c.interval_days == 0.0 and c.last_reviewed_at is not None]
        if relearning: return relearning[0], False
        pool = due_pool
    else:
        is_ahead = True
        pool = filtered[:AHEAD_POOL_SIZE]
    if last_card_id is not None:
        neighbors = [c for c in pool if 0 < abs(c.id - last_card_id) <= LOCALITY_RADIUS]
        if neighbors:
            chosen = min(neighbors, key=lambda c: (abs(c.id - last_card_id), 0 if c.id > last_card_id else 1, c.id))
            return chosen, is_ahead
    return pool[0], is_ahead
