# Unit tests for SRS scheduler, anti-cramming guard, ID-locality picker, and DB review/undo round-trip.

from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import text

from db import db as db_module
from db.models import Card, Language, PromptSide, ReviewRating
from services.card_parser import ParsedCard
from services.scheduler import (
    BASE_REMEMBER_INTERVAL_DAYS,
    MAX_INTERVAL_DAYS,
    MIN_EASE_FACTOR,
    MAX_EASE_FACTOR,
    compute_review_transition,
    format_interval,
    pick_next_card,
    preview_remember_interval,
)


def _make_card(
    card_id: int,
    *,
    streak: int = 0,
    interval_days: float = 0.0,
    ease_factor: float = 2.5,
    due_at: datetime = None,
    last_reviewed_at: datetime = None,
    created_at: datetime = None,
) -> Card:
    # Build an in-memory Card instance for pure scheduler tests.
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    return Card(
        id=card_id,
        user_id=1234567890123,
        language=Language.CZECH,
        term=f"term_{card_id}",
        translations=[f"transl_{card_id}"],
        streak=streak,
        interval_days=interval_days,
        ease_factor=ease_factor,
        due_at=due_at or now,
        last_reviewed_at=last_reviewed_at,
        is_archived=False,
        created_at=created_at or now,
    )


def test_remember_progression_and_clamps():
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    card = _make_card(1, due_at=t0)

    tr1 = compute_review_transition(card, ReviewRating.REMEMBER, t0 - timedelta(seconds=4), now=t0)
    assert tr1 is not None
    assert tr1.new_streak == 1
    assert tr1.new_interval_days == BASE_REMEMBER_INTERVAL_DAYS
    assert tr1.new_ease == 2.55
    assert tr1.duration_ms == 4000
    assert tr1.elapsed_days is None

    # On-time review after 3d -> round(3.0 * 2.55, 1) = 7.6d
    card.streak, card.interval_days, card.ease_factor, card.last_reviewed_at = tr1.new_streak, tr1.new_interval_days, tr1.new_ease, tr1.reviewed_at
    t1 = t0 + timedelta(days=3)
    tr2 = compute_review_transition(card, ReviewRating.REMEMBER, t1 - timedelta(seconds=2), now=t1)
    assert tr2 is not None
    assert tr2.new_streak == 2
    assert tr2.new_interval_days == 7.6
    assert tr2.new_ease == 2.60

    # Returning after a 7-day break on streak=1 scales from elapsed_days (round(7.0 * 2.55, 1) = 17.8d).
    t1_late = t0 + timedelta(days=7)
    tr2_late = compute_review_transition(card, ReviewRating.REMEMBER, t1_late - timedelta(seconds=2), now=t1_late)
    assert tr2_late is not None
    assert tr2_late.new_streak == 2
    assert tr2_late.new_interval_days == 17.8

    card.streak, card.interval_days, card.ease_factor, card.last_reviewed_at = tr2.new_streak, tr2.new_interval_days, tr2.new_ease, tr2.reviewed_at
    t2 = t1 + timedelta(days=7.6)
    tr3 = compute_review_transition(card, ReviewRating.REMEMBER, t2 - timedelta(seconds=3), now=t2)
    assert tr3 is not None
    assert tr3.new_streak == 3
    assert tr3.new_interval_days == 19.8
    assert tr3.new_ease == 2.65

    card_max = _make_card(2, streak=10, interval_days=250.0, ease_factor=2.98, last_reviewed_at=t0 - timedelta(days=250))
    tr_max = compute_review_transition(card_max, ReviewRating.REMEMBER, t0 - timedelta(seconds=1), now=t0)
    assert tr_max.new_interval_days == MAX_INTERVAL_DAYS
    assert tr_max.new_ease == MAX_EASE_FACTOR


def test_instant_next_progression_and_post_lapse_guard():
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    # Unseen card graded via instant front 'Next' skips starter step -> 7.5d.
    fresh = _make_card(1, due_at=t0)
    tr_inst = compute_review_transition(fresh, ReviewRating.REMEMBER, t0 - timedelta(seconds=1), now=t0, instant=True)
    assert tr_inst is not None
    assert tr_inst.new_streak == 2
    assert tr_inst.new_interval_days == 7.5
    assert tr_inst.new_ease == 2.58
    assert preview_remember_interval(fresh, now=t0, instant=True) == 7.5

    # Streak=1 card recalled via instant 'Next' after 7-day break gets 1.25x bonus (7.0 * 2.55 * 1.25 = 22.3d).
    seen = _make_card(2, streak=1, interval_days=3.0, ease_factor=2.55, last_reviewed_at=t0 - timedelta(days=7))
    tr_seen = compute_review_transition(seen, ReviewRating.REMEMBER, t0 - timedelta(seconds=1), now=t0, instant=True)
    assert tr_seen is not None and tr_seen.new_streak == 2 and tr_seen.new_interval_days == 22.3

    # Card just forgotten 5 minutes ago (<1d) does NOT jump to streak=2 even with instant=True.
    just_forgot = _make_card(3, streak=0, interval_days=0.0, ease_factor=2.3, last_reviewed_at=t0 - timedelta(minutes=5))
    tr_relearn = compute_review_transition(just_forgot, ReviewRating.REMEMBER, t0 - timedelta(seconds=1), now=t0, instant=True)
    assert tr_relearn is not None and tr_relearn.new_streak == 1 and tr_relearn.new_interval_days == 3.0

    # Card forgotten 14 days ago scales modestly on Remember (14 * 0.5 = 7.0d).
    old_forgot = _make_card(4, streak=0, interval_days=0.0, ease_factor=2.3, last_reviewed_at=t0 - timedelta(days=14))
    tr_old = compute_review_transition(old_forgot, ReviewRating.REMEMBER, t0 - timedelta(seconds=2), now=t0, instant=False)
    assert tr_old is not None and tr_old.new_streak == 1 and tr_old.new_interval_days == 7.0


def test_forgot_resets_streak_and_bubbles_up():
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    card = _make_card(1, streak=4, interval_days=15.0, ease_factor=1.4, last_reviewed_at=t0 - timedelta(days=15))
    tr = compute_review_transition(card, ReviewRating.FORGOT, t0 - timedelta(seconds=6), now=t0)
    assert tr is not None
    assert tr.new_streak == 0
    assert tr.new_interval_days == 0.0
    assert tr.new_ease == MIN_EASE_FACTOR
    assert tr.new_due_at == t0 + timedelta(minutes=3)
    assert tr.duration_ms == 6000


def test_anti_cramming_guard_on_early_review():
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    # Reviewed 2 days into a 10-day interval (< 0.5 * 10d): streak & ease unchanged, interval scales modestly.
    card = _make_card(1, streak=3, interval_days=10.0, ease_factor=2.5, last_reviewed_at=t0 - timedelta(days=2))
    tr = compute_review_transition(card, ReviewRating.REMEMBER, t0 - timedelta(seconds=3), now=t0)
    assert tr is not None
    assert tr.new_streak == 3
    assert tr.new_ease == 2.5
    assert tr.new_interval_days == 13.0
    assert preview_remember_interval(card, now=t0) == 13.0


def test_double_tap_guard_and_30s_duration_filter():
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    card = _make_card(1, last_reviewed_at=t0)
    # Shown at or before last_reviewed_at => duplicate tap ignored.
    assert compute_review_transition(card, ReviewRating.REMEMBER, t0, now=t0 + timedelta(seconds=1)) is None
    assert compute_review_transition(card, ReviewRating.REMEMBER, t0 - timedelta(seconds=5), now=t0 + timedelta(seconds=1)) is None

    # Duration > 30s => recorded as None.
    fresh = _make_card(2)
    tr_idle = compute_review_transition(fresh, ReviewRating.REMEMBER, t0 - timedelta(seconds=31), now=t0)
    assert tr_idle is not None and tr_idle.duration_ms is None
    tr_edge = compute_review_transition(fresh, ReviewRating.REMEMBER, t0 - timedelta(seconds=30), now=t0)
    assert tr_edge is not None and tr_edge.duration_ms == 30_000


def test_unsupported_rating_fails_fast():
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        compute_review_transition(_make_card(1), ReviewRating.SKIP, t0, now=t0)


def test_pick_next_card_relearning_mixed_cadence_locality_and_ahead():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    # Expired relearning card interrupts immediately even when prefer_old=True.
    relearn = _make_card(100, interval_days=0.0, due_at=now - timedelta(minutes=1), last_reviewed_at=now - timedelta(minutes=4))
    stale = _make_card(50, streak=3, interval_days=14.0, due_at=now - timedelta(days=1), last_reviewed_at=now - timedelta(days=45))
    assert pick_next_card([stale, relearn], now=now, last_card_id=10, prefer_old=True).id == 100

    # Mixed 3:1 cadence: prefer_old=False picks most-overdue recent low-streak card; prefer_old=True picks stalest old-deck card.
    recent9 = _make_card(9, streak=1, interval_days=3.0, due_at=now - timedelta(days=4), last_reviewed_at=now - timedelta(days=7))
    recent11 = _make_card(11, streak=1, interval_days=3.0, due_at=now - timedelta(days=2), last_reviewed_at=now - timedelta(days=5))
    assert pick_next_card([recent11, recent9, stale], now=now, last_card_id=10, prefer_old=False).id == 9
    assert pick_next_card([recent11, recent9, stale], now=now, last_card_id=10, prefer_old=True).id == 50

    # Fallback: if recent pool is empty, prefer_old=False falls back to stalest old-deck card.
    assert pick_next_card([stale], now=now, prefer_old=False).id == 50

    # Within the same staleness day in old-deck pool, ID-locality prefers closer ID within 15 (ties prefer c.id > last_card_id).
    c8 = _make_card(8, interval_days=0.0, due_at=now - timedelta(minutes=5))
    c12 = _make_card(12, interval_days=0.0, due_at=now - timedelta(minutes=5))
    c50 = _make_card(50, interval_days=0.0, due_at=now - timedelta(hours=2))
    assert pick_next_card([c50, c8, c12], now=now, last_card_id=10, prefer_old=True).id == 12

    # Continuous loop fallback when nothing is due.
    future1 = _make_card(1, interval_days=5.0, due_at=now + timedelta(days=1))
    future2 = _make_card(2, interval_days=5.0, due_at=now + timedelta(days=2))
    assert pick_next_card([future1, future2], now=now, last_card_id=1, exclude_card_id=1).id == 2


def test_format_interval():
    assert format_interval(0.5) == "<1d"
    assert format_interval(1.0) == "1d"
    assert format_interval(4.5) == "4.5d"
    assert format_interval(30.0) == "30d"


def test_db_apply_review_and_undo_roundtrip():
    db_module.init_db("sqlite:///:memory:")
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    user = db_module.create_user_if_missing(98336105, "Tester", is_authorized=True)
    cards = db_module.add_cards(user.user_id, Language.CZECH, [ParsedCard(term="ahoj", translations=("привет",))], now=t0)
    card = cards[0]

    # Verify canonical lowercase enum values stored in DB (not enum member names).
    with db_module.db_session() as s:
        raw_lang = s.execute(text("SELECT language FROM cards WHERE id = :cid"), {"cid": card.id}).scalar()
        assert raw_lang == "cs"

    updated, review = db_module.apply_review(
        user.user_id, card.id, ReviewRating.REMEMBER, PromptSide.TERM, t0 + timedelta(seconds=1), now=t0 + timedelta(seconds=5)
    )
    assert updated is not None and review is not None
    assert updated.streak == 1 and updated.interval_days == 3.0 and review.duration_ms == 4000

    # Duplicate tap rejected.
    dup_card, dup_review = db_module.apply_review(
        user.user_id, card.id, ReviewRating.REMEMBER, PromptSide.TERM, t0 + timedelta(seconds=1), now=t0 + timedelta(seconds=6)
    )
    assert dup_card is None and dup_review is None

    # Undo restores original state and deletes review row.
    restored = db_module.undo_review(user.user_id, review.id, now=t0 + timedelta(seconds=7))
    assert restored is not None
    assert restored.streak == 0 and restored.interval_days == 0.0 and restored.ease_factor == 2.5
    assert restored.last_reviewed_at is None
    assert db_module.undo_review(user.user_id, review.id) is None


def test_db_forget_count_instant_next_and_staleness_candidates():
    db_module.init_db("sqlite:///:memory:")
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    user = db_module.create_user_if_missing(98336105, "Tester", is_authorized=True)
    c1, c2 = db_module.add_cards(
        user.user_id,
        Language.CZECH,
        [ParsedCard(term="ahoj", translations=("привет",)), ParsedCard(term="díky", translations=("спасибо",))],
        now=t0,
    )

    # First forgot (prev_streak=0 kept at 0), then remember, then forgot again (streak reset 1->0) => count=2.
    assert db_module.get_card_forget_count(c1.id) == 0
    _, rev1 = db_module.apply_review(user.user_id, c1.id, ReviewRating.FORGOT, PromptSide.TERM, t0 + timedelta(seconds=1), now=t0 + timedelta(seconds=3))
    assert db_module.get_card_forget_count(c1.id) == 1
    db_module.apply_review(user.user_id, c1.id, ReviewRating.REMEMBER, PromptSide.TERM, t0 + timedelta(minutes=4), now=t0 + timedelta(minutes=5))
    assert db_module.get_card_forget_count(c1.id) == 1
    _, rev3 = db_module.apply_review(user.user_id, c1.id, ReviewRating.FORGOT, PromptSide.TERM, t0 + timedelta(days=4), now=t0 + timedelta(days=4, seconds=2))
    assert db_module.get_card_forget_count(c1.id) == 2

    # Undo removes the FORGOT review row and decrements the count.
    db_module.undo_review(user.user_id, rev3.id, now=t0 + timedelta(days=4, seconds=10))
    assert db_module.get_card_forget_count(c1.id) == 1

    # Instant Next on c2 jumps to streak=2 (7.5d) -> c2 is old-deck pool; c1 (streak=1, recent) is recent-active pool.
    updated_c2, _ = db_module.apply_review(
        user.user_id, c2.id, ReviewRating.REMEMBER, PromptSide.TERM, t0 + timedelta(days=4), now=t0 + timedelta(days=4, seconds=2), instant=True
    )
    assert updated_c2.streak == 2 and updated_c2.interval_days == 7.5
    assert db_module.get_deck_review_count(user.user_id, Language.CZECH) == 3

    later = t0 + timedelta(days=15)
    candidates = db_module.get_study_candidates(user.user_id, Language.CZECH, limit=10, now=later)
    assert {c.id for c in candidates} == {c1.id, c2.id}
    assert pick_next_card(candidates, now=later, prefer_old=False).id == c1.id
    assert pick_next_card(candidates, now=later, prefer_old=True).id == c2.id
