# Unit tests for bot keyboard layouts and pure UI rendering helpers.

from datetime import datetime, timedelta, timezone

from bot.cards_manage import _render_edit_menu
from bot.menu import _render_settings
from bot.train import render_card_back, render_card_front
from db.models import Card, Language, PromptSide, User


def _make_card(is_archived: bool = False, last_reviewed_at: datetime = None) -> Card:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    return Card(
        id=42,
        user_id=98336105,
        language=Language.CZECH,
        term="pomsta",
        translation="месть",
        is_archived=is_archived,
        last_reviewed_at=last_reviewed_at,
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


def test_header_hides_card_id_and_omits_bucket_status():
    text_active, _ = render_card_front(_make_card(), _make_user(), shown_ts=1700000000)
    header_active = text_active.splitlines()[0]
    assert header_active == "🇨🇿 CS"
    assert "#42" not in text_active
    assert "to review" not in text_active
    assert "Studying ahead" not in text_active

    text_arch, _ = render_card_front(_make_card(is_archived=True), _make_user(), shown_ts=1700000000)
    assert text_arch.splitlines()[0] == "🇨🇿 CS • 📦 Archived"


def test_front_keyboard_places_edit_back_on_top_and_show_answer_left_on_bottom():
    _, markup = render_card_front(_make_card(), _make_user(), shown_ts=1700000000, undo_id=10)
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["👀 Show Answer", "✅ Next"]]
    callbacks = _button_callbacks(markup)
    assert "tr:r:42:1700000000" in callbacks
    assert all("sk" not in cb for cb in callbacks)

    _, markup_no_undo = render_card_front(_make_card(), _make_user(), shown_ts=1700000000, undo_id=0)
    assert _row_texts(markup_no_undo) == [["✏️ Edit"], ["👀 Show Answer", "✅ Next"]]

    _, markup_arch = render_card_front(_make_card(is_archived=True), _make_user(), shown_ts=1700000000, undo_id=0)
    assert _row_texts(markup_arch) == [["✏️ Edit", "♻️ Unarchive"], ["👀 Show Answer"]]


def test_grade_keyboard_uses_warning_icon_and_contextual_forgot_label():
    shown_ts = 1700000000
    shown_dt = datetime.fromtimestamp(shown_ts, tz=timezone.utc)

    # Never reviewed -> ⚠️ Forgot
    text, markup = render_card_back(_make_card(is_archived=False), shown_ts=shown_ts, undo_id=10)
    assert "#42" not in text
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["⚠️ Forgot", "✅ Remember"]]
    assert all("Archive" not in t for t in _button_texts(markup))

    # Reviewed >= 24h ago -> ⚠️ Forgot
    _, markup_24h = render_card_back(_make_card(last_reviewed_at=shown_dt - timedelta(days=1)), shown_ts=shown_ts, undo_id=10)
    assert _row_texts(markup_24h) == [["✏️ Edit", "↩️ Back"], ["⚠️ Forgot", "✅ Remember"]]

    # Reviewed < 24h ago (e.g. 5 minutes ago) -> ⚠️ Don't remember
    _, markup_recent = render_card_back(_make_card(last_reviewed_at=shown_dt - timedelta(minutes=5)), shown_ts=shown_ts, undo_id=10)
    assert _row_texts(markup_recent) == [["✏️ Edit", "↩️ Back"], ["⚠️ Don't remember", "✅ Remember"]]


def test_spoiler_keyboard_has_no_skip_and_keeps_same_row_order():
    shown_ts = 1700000000
    shown_dt = datetime.fromtimestamp(shown_ts, tz=timezone.utc)
    _, markup = render_card_front(_make_card(), _make_user(use_spoiler=True), shown_ts=shown_ts, undo_id=7)
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["⚠️ Forgot", "✅ Remember"]]
    assert all("sk" not in cb for cb in _button_callbacks(markup))

    _, markup_recent = render_card_front(
        _make_card(last_reviewed_at=shown_dt - timedelta(hours=2)),
        _make_user(use_spoiler=True),
        shown_ts=shown_ts,
        undo_id=7,
    )
    assert _row_texts(markup_recent) == [["✏️ Edit", "↩️ Back"], ["⚠️ Don't remember", "✅ Remember"]]


def test_grade_keyboard_shows_unarchive_only_when_archived():
    _, markup = render_card_back(_make_card(is_archived=True), shown_ts=1700000000)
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
