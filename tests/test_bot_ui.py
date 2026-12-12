# Unit tests for bot keyboard layouts and pure UI rendering helpers.

from datetime import datetime, timezone

from bot.cards_manage import _render_edit_menu
from bot.menu import _render_settings
from bot.train import render_card_back, render_card_front
from db.models import Card, Language, PromptSide, User


def _make_card(is_archived: bool = False) -> Card:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    return Card(
        id=42,
        user_id=98336105,
        language=Language.CZECH,
        term="pomsta",
        translation="месть",
        is_archived=is_archived,
        created_at=now,
    )


def _make_user(use_spoiler: bool = False) -> User:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    return User(
        user_id=98336105,
        name="Tester",
        is_authorized=True,
        approval_requested=False,
        active_language=Language.CZECH,
        prompt_side=PromptSide.TRANSLATION,
        use_spoiler=use_spoiler,
        created_at=now,
    )


def _button_texts(markup):
    return [btn.text for row in markup.inline_keyboard for btn in row]


def _button_callbacks(markup):
    return [btn.callback_data for row in markup.inline_keyboard for btn in row]


def _row_texts(markup):
    return [[btn.text for btn in row] for row in markup.inline_keyboard]


def test_header_hides_card_id_and_clarifies_review_count():
    text_many, _ = render_card_front(_make_card(), _make_user(), due_count=22, is_ahead=False, shown_ts=1700000000)
    header_many = text_many.splitlines()[0]
    assert header_many == "🇨🇿 CS • 22 cards to review"
    assert "#42" not in text_many

    text_one, _ = render_card_front(_make_card(), _make_user(), due_count=1, is_ahead=False, shown_ts=1700000000)
    assert text_one.splitlines()[0] == "🇨🇿 CS • 1 card to review"

    text_ahead, _ = render_card_front(_make_card(), _make_user(), due_count=0, is_ahead=True, shown_ts=1700000000)
    assert text_ahead.splitlines()[0] == "🇨🇿 CS • ✨ Studying ahead"

    text_arch, _ = render_card_front(_make_card(is_archived=True), _make_user(), due_count=0, is_ahead=True, shown_ts=1700000000)
    assert text_arch.splitlines()[0] == "🇨🇿 CS • 📦 Archived"


def test_front_keyboard_has_edit_back_next_and_no_skip():
    _, markup = render_card_front(_make_card(), _make_user(), due_count=5, is_ahead=False, shown_ts=1700000000, undo_id=10)
    assert _row_texts(markup) == [["👀 Show Answer"], ["✏️ Edit", "↩️ Back", "✅ Next"]]
    callbacks = _button_callbacks(markup)
    assert "tr:r:42:1700000000" in callbacks
    assert all("sk" not in cb for cb in callbacks)

    _, markup_no_undo = render_card_front(_make_card(), _make_user(), due_count=5, is_ahead=False, shown_ts=1700000000, undo_id=0)
    assert _row_texts(markup_no_undo) == [["👀 Show Answer"], ["✏️ Edit", "✅ Next"]]


def test_grade_keyboard_places_edit_back_above_forgot_remember():
    text, markup = render_card_back(_make_card(is_archived=False), due_count=5, is_ahead=False, shown_ts=1700000000, undo_id=10)
    assert "#42" not in text
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["❌ Forgot", "✅ Remember"]]
    assert all("Archive" not in t for t in _button_texts(markup))


def test_spoiler_keyboard_has_no_skip_and_keeps_same_row_order():
    _, markup = render_card_front(_make_card(), _make_user(use_spoiler=True), due_count=3, is_ahead=False, shown_ts=1700000000, undo_id=7)
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["❌ Forgot", "✅ Remember"]]
    assert all("sk" not in cb for cb in _button_callbacks(markup))


def test_grade_keyboard_shows_unarchive_only_when_archived():
    _, markup = render_card_back(_make_card(is_archived=True), due_count=0, is_ahead=True, shown_ts=1700000000)
    assert "♻️ Unarchive" in _button_texts(markup)


def test_edit_menu_contains_archive_for_active_and_unarchive_for_archived():
    _, active_markup = _render_edit_menu(_make_card(is_archived=False))
    assert "📦 Archive (Hide)" in _button_texts(active_markup)
    assert "tr:ar:42" in _button_callbacks(active_markup)

    _, archived_markup = _render_edit_menu(_make_card(is_archived=True))
    assert "♻️ Unarchive" in _button_texts(archived_markup)
    assert "ed:un:42" in _button_callbacks(archived_markup)


def test_settings_train_button_starts_new_message():
    _, markup = _render_settings(_make_user())
    assert "tr:new" in _button_callbacks(markup)
