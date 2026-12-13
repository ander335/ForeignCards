# Pure SRS interval math, anti-cramming guard, ID-locality picker, and <=30s duration filter.
# AI Agents: Read and update docs/scheduler.md whenever changing SRS math, constants, or card selection rules.

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence, Tuple
from core.logger_config import logger
from db.models import Card, ReviewRating

MAX_ACTIVE_DURATION_MS = 30_000
FORGOT_RELEARN_MINUTES = 3
MIN_EASE_FACTOR = 1.3
MAX_EASE_FACTOR = 3.0
MAX_INTERVAL_DAYS = 365.0
BASE_REMEMBER_INTERVAL_DAYS = 3.0
MIN_EARLY_INTERVAL_BUMP_DAYS = 0.1
INSTANT_RECALL_MULTIPLIER = 1.25
ACTIVE_RECENCY_DAYS = 30
OLD_DECK_CADENCE = 4
LOCALITY_RADIUS = 15
AHEAD_POOL_SIZE = 10
AHEAD_COOLDOWN_MINUTES = 60
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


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


def _to_epoch_ms(dt: datetime) -> int:
    # Convert UTC datetime to exact floored integer milliseconds since Unix epoch.
    delta = ensure_utc(dt) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000 + (delta.microseconds // 1000)


def compute_shown_ms(now: datetime, card: Optional[Card] = None) -> int:
    # Compute exact millisecond render timestamp strictly greater than card.last_reviewed_at to prevent self-deadlock.
    now_ms = _to_epoch_ms(now)
    if card is not None and card.last_reviewed_at is not None:
        last_ms = _to_epoch_ms(card.last_reviewed_at)
        if now_ms <= last_ms:
            bumped_ms = last_ms + 1
            logger.debug(f"Bumped shown_ms for card #{card.id} from {now_ms} to {bumped_ms} (last_reviewed_ms={last_ms})")
            return bumped_ms
    return now_ms


def shown_ms_to_datetime(shown_ms: int) -> datetime:
    # Convert integer millisecond epoch timestamp back to an exact UTC-aware datetime.
    return _EPOCH + timedelta(milliseconds=shown_ms)


def _compute_remember(
    prev_streak: int,
    prev_interval: float,
    prev_ease: float,
    elapsed_days: Optional[float],
    instant: bool = False,
) -> Tuple[int, float, float]:
    # Compute (new_streak, new_interval_days, new_ease) for 'remember' / instant 'next' with anti-cramming guard.
    if prev_interval > 0.0 and elapsed_days is not None and elapsed_days < 0.5 * prev_interval:
        scaled = prev_interval * (1.0 + (prev_ease - 1.0) * (elapsed_days / prev_interval))
        bumped = max(round(prev_interval + MIN_EARLY_INTERVAL_BUMP_DAYS, 2), round(scaled, 2))
        return prev_streak, min(MAX_INTERVAL_DAYS, bumped), prev_ease
    if instant and prev_streak == 0 and (elapsed_days is None or elapsed_days >= 1.0):
        # Instant recall on front without reveal skips starter step when not just forgotten.
        effective_base = max(BASE_REMEMBER_INTERVAL_DAYS, elapsed_days) if elapsed_days is not None else BASE_REMEMBER_INTERVAL_DAYS
        new_interval = min(MAX_INTERVAL_DAYS, round(effective_base * prev_ease, 1))
        return 2, new_interval, min(MAX_EASE_FACTOR, round(prev_ease + 0.08, 2))
    new_streak = prev_streak + 1
    if new_streak == 1:
        scaled_lapse = round(elapsed_days * 0.5, 1) if elapsed_days is not None else BASE_REMEMBER_INTERVAL_DAYS
        new_interval = min(MAX_INTERVAL_DAYS, max(BASE_REMEMBER_INTERVAL_DAYS, scaled_lapse))
    else:
        effective_base = max(prev_interval, elapsed_days) if elapsed_days is not None else prev_interval
        mult = prev_ease * (INSTANT_RECALL_MULTIPLIER if instant else 1.0)
        new_interval = min(MAX_INTERVAL_DAYS, round(max(BASE_REMEMBER_INTERVAL_DAYS, effective_base) * mult, 1))
    new_ease = min(MAX_EASE_FACTOR, round(prev_ease + (0.08 if instant else 0.05), 2))
    return new_streak, new_interval, new_ease


def compute_review_transition(
    card: Card,
    rating: ReviewRating,
    shown_at: datetime,
    now: Optional[datetime] = None,
    instant: bool = False,
) -> Optional[ReviewTransition]:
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
        new_streak, new_interval, new_ease = _compute_remember(prev_streak, prev_interval, prev_ease, elapsed_days, instant=instant)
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


def preview_remember_interval(card: Card, now: Optional[datetime] = None, instant: bool = False) -> float:
    # Preview the next interval in days if the card is graded 'remember' right now.
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    elapsed_days = max(0.0, (now_utc - ensure_utc(card.last_reviewed_at)).total_seconds() / 86400.0) if card.last_reviewed_at is not None else None
    _, new_interval, _ = _compute_remember(card.streak, card.interval_days, card.ease_factor, elapsed_days, instant=instant)
    return new_interval


def format_interval(days: float) -> str:
    # Format interval days concisely for inline button labels (e.g., '1d', '4.5d', '30d').
    if days < 1.0: return "<1d"
    rounded = round(days, 1)
    return f"{int(rounded)}d" if rounded == int(rounded) else f"{rounded:.1f}d"


def _staleness_ts(card: Card) -> datetime:
    # Return last review timestamp (or creation timestamp for never-reviewed cards).
    return ensure_utc(card.last_reviewed_at if card.last_reviewed_at is not None else card.created_at)


def _is_recent_active(card: Card, now_utc: datetime) -> bool:
    # Return True if card was reviewed within ACTIVE_RECENCY_DAYS and still has low streak (<= 1).
    if card.last_reviewed_at is None or card.streak > 1: return False
    return ensure_utc(card.last_reviewed_at) >= (now_utc - timedelta(days=ACTIVE_RECENCY_DAYS))


def _is_stale_old(card: Card, now_utc: datetime) -> bool:
    # Return True if card was never reviewed or last reviewed more than ACTIVE_RECENCY_DAYS ago.
    if card.last_reviewed_at is None: return True
    return ensure_utc(card.last_reviewed_at) < (now_utc - timedelta(days=ACTIVE_RECENCY_DAYS))


def _pick_with_locality(pool: Sequence[Card], last_card_id: Optional[int]) -> Card:
    # Prefer an ID-neighbor within LOCALITY_RADIUS if present, otherwise return pool[0].
    if last_card_id is not None:
        neighbors = [c for c in pool if 0 < abs(c.id - last_card_id) <= LOCALITY_RADIUS]
        if neighbors:
            return min(neighbors, key=lambda c: (abs(c.id - last_card_id), 0 if c.id > last_card_id else 1, c.id))
    return pool[0]


def _pick_stalest_old(cards: Sequence[Card], last_card_id: Optional[int]) -> Card:
    # Pick from the stalest UTC calendar date in cards, applying ID-locality within LOCALITY_RADIUS.
    stalest_date = min(_staleness_ts(c).date() for c in cards)
    pool = sorted(
        [c for c in cards if _staleness_ts(c).date() == stalest_date],
        key=lambda c: (_staleness_ts(c), ensure_utc(c.due_at), c.id),
    )
    return _pick_with_locality(pool, last_card_id)


def pick_next_card(
    candidates: Sequence[Card],
    now: Optional[datetime] = None,
    last_card_id: Optional[int] = None,
    exclude_card_id: Optional[int] = None,
    prefer_old: bool = False,
) -> Optional[Card]:
    # Pick next study card: expired relearning first, 3:1 recent/old when due, and >30d-stale old cards before studying ahead.
    if not candidates: return None
    now_utc = ensure_utc(now or datetime.now(timezone.utc))
    filtered = [c for c in candidates if c.id != exclude_card_id] if exclude_card_id is not None else list(candidates)
    if not filtered: filtered = list(candidates)
    due_pool = [c for c in filtered if ensure_utc(c.due_at) <= now_utc]
    non_relearning = [c for c in filtered if not (c.interval_days == 0.0 and c.last_reviewed_at is not None)]
    stale_old = [c for c in non_relearning if _is_stale_old(c, now_utc)]
    if due_pool:
        relearning = [c for c in due_pool if c.interval_days == 0.0 and c.last_reviewed_at is not None]
        if relearning: return min(relearning, key=lambda c: (ensure_utc(c.due_at), c.id))
        recent_pool = [c for c in due_pool if _is_recent_active(c, now_utc)]
        old_pool = [c for c in due_pool if not _is_recent_active(c, now_utc)]
        if (prefer_old and old_pool) or not recent_pool: return _pick_stalest_old(old_pool, last_card_id)
        if prefer_old and stale_old:
            logger.debug(f"Cadence 3:1 fallback selected stale old card over {len(recent_pool)} recent due card(s)")
            return _pick_stalest_old(stale_old, last_card_id)
        return min(recent_pool, key=lambda c: (ensure_utc(c.due_at), _staleness_ts(c), c.id))
    if stale_old:
        picked = _pick_stalest_old(stale_old, last_card_id)
        logger.debug(f"Ahead mode prioritized >{ACTIVE_RECENCY_DAYS}d-stale/unseen card #{picked.id} from {len(stale_old)} old candidate(s)")
        return picked
    ahead_candidates = non_relearning if non_relearning else filtered
    cooldown_cutoff = now_utc - timedelta(minutes=AHEAD_COOLDOWN_MINUTES)
    cooled_down = [
        c for c in ahead_candidates if c.last_reviewed_at is None or ensure_utc(c.last_reviewed_at) <= cooldown_cutoff
    ]
    if cooled_down:
        ahead_pool = sorted(cooled_down, key=lambda c: (ensure_utc(c.due_at), _staleness_ts(c), c.id))[:AHEAD_POOL_SIZE]
        return _pick_with_locality(ahead_pool, last_card_id)
    picked = min(ahead_candidates, key=lambda c: (_staleness_ts(c), ensure_utc(c.due_at), c.id))
    logger.debug(f"Ahead-mode cooldown fallback picked stalest card #{picked.id} from {len(ahead_candidates)} candidate(s)")
    return picked
