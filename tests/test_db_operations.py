# Unit tests for DB card CRUD, JSON array search, validation, and SQL backup literal formatting.

import pytest

from db import db as db_module
from db.backup_db import format_sql_literal
from db.models import Language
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
