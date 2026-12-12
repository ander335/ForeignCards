# Unit tests for DB card CRUD, JSON array search, validation, and SQL backup literal formatting.

from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import QueuePool

from db import db as db_module
from db import db_utils
from db.backup_db import format_sql_literal
from db.models import Language, PromptSide, ReviewRating
from services.card_parser import ParsedCard


def test_add_cards_and_validation():
    db_module.init_db("sqlite:///:memory:")
    user = db_module.create_user_if_missing(98336105, "Tester", is_authorized=True)

    c1, c2 = db_module.add_cards(
        user.user_id,
        Language.FINNISH,
        [
            ParsedCard(term="vieressä", translations=("у", "возле"), context="послелог"),
            ParsedCard(term="talo", translations=("дом",)),
        ],
    )
    assert c1.translations == ["у", "возле"]
    assert c1.context == "послелог"
    assert c2.translations == ["дом"]
    assert c2.context is None

    for bad in [(), ("",), ("ok", "  ")]:
        with pytest.raises(ValueError):
            db_module.add_cards(user.user_id, Language.FINNISH, [ParsedCard(term="x", translations=bad)])


def test_update_card_field_translations_and_context():
    db_module.init_db("sqlite:///:memory:")
    user = db_module.create_user_if_missing(98336105, "Tester", is_authorized=True)
    card = db_module.add_cards(user.user_id, Language.ENGLISH, [ParsedCard(term="bowl", translations=("миска",))])[0]

    updated = db_module.update_card_field(user.user_id, card.id, "translations", [" миска ", "чашка"])
    assert updated is not None and updated.translations == ["миска", "чашка"]

    updated_ctx = db_module.update_card_field(user.user_id, card.id, "context", "  посуда  ")
    assert updated_ctx is not None and updated_ctx.context == "посуда"

    cleared_ctx = db_module.update_card_field(user.user_id, card.id, "context", "   ")
    assert cleared_ctx is not None and cleared_ctx.context is None

    for bad_val in [None, "", [], ["valid", "  "], "string_not_list"]:
        with pytest.raises(ValueError):
            db_module.update_card_field(user.user_id, card.id, "translations", bad_val)


def test_search_cards_matches_term_meanings_and_context():
    db_module.init_db("sqlite:///:memory:")
    user = db_module.create_user_if_missing(98336105, "Tester", is_authorized=True)
    c1, c2 = db_module.add_cards(
        user.user_id,
        Language.FINNISH,
        [
            ParsedCard(term="vieressä", translations=("у", "возле"), context="послелог"),
            ParsedCard(term="kuppi", translations=("чашка", "кружка")),
        ],
    )

    assert [c.id for c in db_module.search_cards(user.user_id, "VIER")] == [c1.id]
    assert [c.id for c in db_module.search_cards(user.user_id, "возле")] == [c1.id]
    assert [c.id for c in db_module.search_cards(user.user_id, "послелог")] == [c1.id]
    assert [c.id for c in db_module.search_cards(user.user_id, "круж")] == [c2.id]
    assert db_module.search_cards(user.user_id, "nonexistent") == []


def test_format_sql_literal_jsonb_lists_and_escaping():
    assert format_sql_literal(["миска", "чашка"]) == "'[\"миска\", \"чашка\"]'::jsonb"
    assert format_sql_literal(["it's", "a'b"]) == "'[\"it''s\", \"a''b\"]'::jsonb"
    assert format_sql_literal({"k": "v's"}) == "'{\"k\": \"v''s\"}'::jsonb"
    assert format_sql_literal(None) == "NULL"


def _count_queries(engine):
    # Attach a temporary SQLAlchemy cursor listener returning a mutable [count] list.
    counter = [0]
    def _before_exec(*_args):
        counter[0] += 1
    event.listen(engine, "before_cursor_execute", _before_exec)
    return counter


def test_user_cache_hit_and_write_through_invalidation():
    db_module.init_db("sqlite:///:memory:")
    user = db_module.create_user_if_missing(98336105, "Tester", is_authorized=True)
    counter = _count_queries(db_module.engine)

    # Warm cache serves both get_user and create_user_if_missing with zero DB queries.
    assert db_module.get_user(user.user_id).name == "Tester"
    assert db_module.create_user_if_missing(user.user_id, "Tester", is_authorized=True).user_id == user.user_id
    assert counter[0] == 0

    # Settings and auth updates write through to cache immediately.
    updated = db_module.update_user_settings(user.user_id, active_language=Language.CZECH, use_spoiler=True)
    assert updated.active_language == Language.CZECH and updated.use_spoiler is True
    counter[0] = 0
    cached = db_module.get_user(user.user_id)
    assert cached.active_language == Language.CZECH and cached.use_spoiler is True
    assert counter[0] == 0


def test_consolidated_review_fetch_next_and_review_count_cache():
    db_module.init_db("sqlite:///:memory:")
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    user = db_module.create_user_if_missing(98336105, "Tester", is_authorized=True)
    c1, c2, c3 = db_module.add_cards(
        user.user_id,
        Language.CZECH,
        [
            ParsedCard(term="a", translations=("1",)),
            ParsedCard(term="b", translations=("2",)),
            ParsedCard(term="c", translations=("3",)),
        ],
        now=t0,
    )

    # Cold-cache apply_review_and_fetch_next must not double-count the just-inserted review.
    updated, rev1, next_card, next_forgets = db_module.apply_review_and_fetch_next(
        user.user_id, Language.CZECH, c1.id, ReviewRating.FORGOT, PromptSide.TERM, t0 + timedelta(seconds=1), now=t0 + timedelta(seconds=3)
    )
    assert updated is not None and rev1 is not None and next_card is not None
    assert next_card.id != c1.id and next_forgets == 0
    assert db_module._deck_review_count_cache[(user.user_id, Language.CZECH)] == 1

    # Duplicate tap guard short-circuits cleanly and does not increment cache.
    dup_u, dup_r, dup_n, dup_f = db_module.apply_review_and_fetch_next(
        user.user_id, Language.CZECH, c1.id, ReviewRating.REMEMBER, PromptSide.TERM, t0 + timedelta(seconds=1), now=t0 + timedelta(seconds=4)
    )
    assert (dup_u, dup_r, dup_n, dup_f) == (None, None, None, 0)
    assert db_module._deck_review_count_cache[(user.user_id, Language.CZECH)] == 1

    # Warm-cache fetch_next_card runs a single SQL query; get_card_with_forget_count runs a single SQL query.
    counter = _count_queries(db_module.engine)
    fetched, forgets = db_module.get_card_with_forget_count(c1.id, user_id=user.user_id)
    assert fetched is not None and fetched.id == c1.id and forgets == 1
    assert counter[0] == 1

    counter[0] = 0
    picked, picked_forgets = db_module.fetch_next_card(user.user_id, Language.CZECH, exclude_card_id=c1.id, now=t0 + timedelta(seconds=5))
    assert picked is not None and picked.id in (c2.id, c3.id) and picked_forgets == 0
    assert counter[0] == 1

    # Warm-cache apply_review_and_fetch_next increments cache to 2; undo decrements back to 1; delete invalidates cache.
    _, rev2, _, _ = db_module.apply_review_and_fetch_next(
        user.user_id, Language.CZECH, c2.id, ReviewRating.REMEMBER, PromptSide.TERM, t0 + timedelta(seconds=5), now=t0 + timedelta(seconds=7)
    )
    assert db_module._deck_review_count_cache[(user.user_id, Language.CZECH)] == 2
    assert db_module.undo_review(user.user_id, rev2.id, now=t0 + timedelta(seconds=8)) is not None
    assert db_module._deck_review_count_cache[(user.user_id, Language.CZECH)] == 1
    db_module.delete_cards_by_ids(user.user_id, [c1.id])
    assert (user.user_id, Language.CZECH) not in db_module._deck_review_count_cache
    assert db_module.get_deck_review_count(user.user_id, Language.CZECH) == 0


def test_attach_idle_ping_skips_warm_and_reconnects_stale(tmp_path, monkeypatch):
    db_file = tmp_path / "pool_test.sqlite"
    engine = create_engine(f"sqlite:///{db_file}", poolclass=QueuePool, pool_size=1)
    db_utils.attach_idle_ping(engine, idle_seconds=30.0)

    now_box = [1000.0]
    monkeypatch.setattr(db_utils.time, "monotonic", lambda: now_box[0])
    ping_calls = [0]
    fail_next = [False]
    orig_do_ping = engine.dialect.do_ping

    def _spy_ping(conn):
        ping_calls[0] += 1
        if fail_next[0]:
            fail_next[0] = False
            raise RuntimeError("simulated Neon disconnect")
        return orig_do_ping(conn)

    monkeypatch.setattr(engine.dialect, "do_ping", _spy_ping)

    # First checkout (fresh connection) and quick reuse (<30s) perform zero pings.
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
    now_box[0] += 5.0
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
    assert ping_calls[0] == 0

    # After 35s idle, checkout pings once and reuses healthy connection.
    now_box[0] += 35.0
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
    assert ping_calls[0] == 1

    # After another 35s idle with broken connection, ping fails and SQLAlchemy reconnects cleanly.
    now_box[0] += 35.0
    fail_next[0] = True
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
    assert ping_calls[0] == 2
    engine.dispose()
