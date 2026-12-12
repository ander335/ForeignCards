# Unit tests for bot keyboard layouts and pure UI rendering helpers.

from datetime import datetime, timezone

from bot.cards_manage import _render_edit_menu
from bot.menu import _render_settings
from bot.train import render_card_back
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


def _make_user() -> User:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    return User(
        user_id=98336105,
        name="Tester",
        is_authorized=True,
        approval_requested=False,
        active_language=Language.CZECH,
        prompt_side=PromptSide.TRANSLATION,
        use_spoiler=False,
        created_at=now,
    )


def _button_texts(markup):
    return [btn.text for row in markup.inline_keyboard for btn in row]


def _button_callbacks(markup):
    return [btn.callback_data for row in markup.inline_keyboard for btn in row]


def test_grade_keyboard_has_plain_remember_and_no_archive_for_active_card():
    _, markup = render_card_back(_make_card(is_archived=False), due_count=5, is_ahead=False, shown_ts=1700000000, undo_id=10)
    texts = _button_texts(markup)
    assert "✅ Remember" in texts
    assert "❌ Forgot" in texts
    assert all("Archive" not in t for t in texts)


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
