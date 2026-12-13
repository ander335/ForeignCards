# Unit tests for bot keyboard layouts and pure UI rendering helpers.

from datetime import datetime, timedelta, timezone
import pytest

from bot.cards_manage import _render_edit_menu
from bot.menu import _render_settings
from bot.train import (
    _format_last_reviewed,
    format_translations_block,
    format_translations_inline,
    render_card_back,
    render_card_front,
)
from db.models import Card, Language, PromptSide, User


def _make_card(
    is_archived: bool = False,
    last_reviewed_at: datetime = None,
    *,
    translations=None,
    context: str = None,
    transcription: str = None,
    example: str = None,
) -> Card:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    return Card(
        id=42,
        user_id=98336105,
        language=Language.CZECH,
        term="pomsta",
        translations=translations or ["месть"],
        context=context,
        transcription=transcription,
        example=example,
        is_archived=is_archived,
        last_reviewed_at=last_reviewed_at,
        created_at=now,
    )


def _make_user(use_spoiler: bool = False, prompt_side: PromptSide = PromptSide.TRANSLATION) -> User:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    return User(
        user_id=98336105,
        name="Tester",
        is_authorized=True,
        approval_requested=False,
        active_language=Language.CZECH,
        prompt_side=prompt_side,
        use_spoiler=use_spoiler,
        created_at=now,
    )


def _button_texts(markup):
    return [btn.text for row in markup.inline_keyboard for btn in row]


def _button_callbacks(markup):
    return [btn.callback_data for row in markup.inline_keyboard for btn in row]


def _row_texts(markup):
    return [[btn.text for btn in row] for row in markup.inline_keyboard]


def test_format_translations_helpers_and_escaping():
    assert format_translations_block(["месть"]) == "месть"
    assert format_translations_block(["месть"], bold=True) == "<b>месть</b>"
    assert format_translations_block(["месть"], spoiler=True) == "<tg-spoiler>месть</tg-spoiler>"
    assert format_translations_block(["миска", "чашка"]) == "• миска\n• чашка"
    assert format_translations_block(["у", "возле"], "послелог", bold=True) == "• <b>у</b>\n• <b>возле</b>\n<i>(послелог)</i>"
    assert (
        format_translations_block(["у", "возле"], "послелог", spoiler=True)
        == "• <tg-spoiler>у</tg-spoiler>\n• <tg-spoiler>возле</tg-spoiler>\n<tg-spoiler><i>(послелог)</i></tg-spoiler>"
    )
    assert format_translations_block(["a<b", "c&d"], "x>y") == "• a&lt;b\n• c&amp;d\n<i>(x&gt;y)</i>"
    assert format_translations_inline(["a<b", "c"], "x>y") == "a&lt;b, c <i>(x&gt;y)</i>"
    assert format_translations_inline(["a<b", "c"], "x>y", html_escape=False) == "a<b, c (x>y)"
    with pytest.raises(ValueError):
        format_translations_block([])


def test_translations_and_context_visibility_across_faces():
    card = _make_card(translations=["у", "возле"], context="послелог", transcription="tr", example="Ex")
    ms = 1700000000000

    # Term front (2-tap): context is hidden until reveal.
    term_front, _ = render_card_front(card, _make_user(use_spoiler=False, prompt_side=PromptSide.TERM), shown_ms=ms)
    assert "<b>pomsta</b>" in term_front
    assert "послелог" not in term_front

    # Translation front (2-tap): shows bulleted bold meanings + italic context.
    tr_front, _ = render_card_front(card, _make_user(use_spoiler=False, prompt_side=PromptSide.TRANSLATION), shown_ms=ms)
    assert "• <b>у</b>\n• <b>возле</b>\n<i>(послелог)</i>" in tr_front

    # Back face: shows bulleted meanings + italic context.
    back_text, _ = render_card_back(card, shown_ms=ms)
    assert "• у\n• возле\n<i>(послелог)</i>" in back_text

    # Spoiler Term side: transcription + spoiler bulleted meanings + spoiler context.
    sp_term, _ = render_card_front(card, _make_user(use_spoiler=True, prompt_side=PromptSide.TERM), shown_ms=ms)
    assert "<tg-spoiler>[tr]</tg-spoiler>\n• <tg-spoiler>у</tg-spoiler>\n• <tg-spoiler>возле</tg-spoiler>\n<tg-spoiler><i>(послелог)</i></tg-spoiler>" in sp_term

    # Spoiler Translation side: visible bulleted bold meanings + italic context, hidden term.
    sp_tr, _ = render_card_front(card, _make_user(use_spoiler=True, prompt_side=PromptSide.TRANSLATION), shown_ms=ms)
    assert "• <b>у</b>\n• <b>возле</b>\n<i>(послелог)</i>" in sp_tr
    assert "<tg-spoiler>pomsta [tr]</tg-spoiler>" in sp_tr


def test_header_displays_review_age_forget_count_and_omits_card_id():
    shown_ms = 1700000000000
    shown_dt = datetime.fromtimestamp(shown_ms / 1000, tz=timezone.utc)

    text_new, _ = render_card_front(_make_card(), _make_user(), shown_ms=shown_ms, reset_count=0)
    assert text_new.splitlines()[0] == "🇨🇿 CS • new • ↻ 0"
    assert "#42" not in text_new
    assert "to review" not in text_new
    assert "Studying ahead" not in text_new

    text_recent, _ = render_card_front(_make_card(last_reviewed_at=shown_dt - timedelta(hours=5)), _make_user(), shown_ms=shown_ms, reset_count=1)
    assert text_recent.splitlines()[0] == "🇨🇿 CS • 5h ago • ↻ 1"

    text_1d, _ = render_card_front(_make_card(last_reviewed_at=shown_dt - timedelta(days=1)), _make_user(), shown_ms=shown_ms, reset_count=0)
    assert text_1d.splitlines()[0] == "🇨🇿 CS • 1d ago • ↻ 0"

    text_500d, _ = render_card_back(_make_card(last_reviewed_at=shown_dt - timedelta(days=500)), shown_ms=shown_ms, reset_count=3)
    assert text_500d.splitlines()[0] == "🇨🇿 CS • 500d ago • ↻ 3"

    text_arch, _ = render_card_front(
        _make_card(is_archived=True, last_reviewed_at=shown_dt - timedelta(days=3)),
        _make_user(),
        shown_ms=shown_ms,
        reset_count=2,
    )
    assert text_arch.splitlines()[0] == "🇨🇿 CS • 3d ago • ↻ 2 • 📦 Archived"


@pytest.mark.parametrize(
    "delta, expected",
    [
        (timedelta(seconds=-10), "0s ago"),
        (timedelta(seconds=0), "0s ago"),
        (timedelta(seconds=1), "1s ago"),
        (timedelta(seconds=5), "5s ago"),
        (timedelta(seconds=59), "59s ago"),
        (timedelta(seconds=60), "1m ago"),
        (timedelta(minutes=2, seconds=45), "2m ago"),
        (timedelta(minutes=59, seconds=59), "59m ago"),
        (timedelta(hours=1), "1h ago"),
        (timedelta(hours=4, minutes=30), "4h ago"),
        (timedelta(hours=16, minutes=59), "16h ago"),
        (timedelta(hours=23, minutes=59, seconds=59), "23h ago"),
        (timedelta(days=1), "1d ago"),
        (timedelta(days=1, hours=23), "1d ago"),
        (timedelta(days=14, hours=5), "14d ago"),
    ],
)
def test_format_last_reviewed_units_and_boundaries(delta, expected):
    shown_ms = 1700000000000
    shown_dt = datetime.fromtimestamp(shown_ms / 1000, tz=timezone.utc)
    assert _format_last_reviewed(shown_dt - delta, shown_ms) == expected
    # Naive UTC timestamp produces the same output.
    naive_dt = (shown_dt - delta).replace(tzinfo=None)
    assert _format_last_reviewed(naive_dt, shown_ms) == expected
    assert _format_last_reviewed(None, shown_ms) == "new"


def test_front_keyboard_places_edit_back_on_top_and_show_answer_left_on_bottom():
    shown_ms = 1797141304693
    _, markup = render_card_front(_make_card(), _make_user(), shown_ms=shown_ms, undo_id=999999)
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["👀 Show Answer", "✅ Next"]]
    callbacks = _button_callbacks(markup)
    assert f"tr:n:42:{shown_ms}" in callbacks
    assert f"tr:sh:42:{shown_ms}:999999" in callbacks
    assert all(len(cb.encode("utf-8")) <= 64 for cb in callbacks)
    assert all("sk" not in cb for cb in callbacks)

    _, markup_no_undo = render_card_front(_make_card(), _make_user(), shown_ms=shown_ms, undo_id=0)
    assert _row_texts(markup_no_undo) == [["✏️ Edit"], ["👀 Show Answer", "✅ Next"]]

    _, markup_arch = render_card_front(_make_card(is_archived=True), _make_user(), shown_ms=shown_ms, undo_id=0)
    assert _row_texts(markup_arch) == [["✏️ Edit", "♻️ Unarchive"], ["👀 Show Answer"]]


def test_grade_keyboard_uses_warning_icon_and_contextual_forgot_label():
    shown_ms = 1700000000000
    shown_dt = datetime.fromtimestamp(shown_ms / 1000, tz=timezone.utc)

    text, markup = render_card_back(_make_card(is_archived=False), shown_ms=shown_ms, undo_id=10)
    assert "#42" not in text
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["⚠️ Forgot", "✅ Remember"]]
    assert all("Archive" not in t for t in _button_texts(markup))

    _, markup_24h = render_card_back(_make_card(last_reviewed_at=shown_dt - timedelta(days=1)), shown_ms=shown_ms, undo_id=10)
    assert _row_texts(markup_24h) == [["✏️ Edit", "↩️ Back"], ["⚠️ Forgot", "✅ Remember"]]

    _, markup_recent = render_card_back(_make_card(last_reviewed_at=shown_dt - timedelta(minutes=5)), shown_ms=shown_ms, undo_id=10)
    assert _row_texts(markup_recent) == [["✏️ Edit", "↩️ Back"], ["⚠️ Don't remember", "✅ Remember"]]


def test_spoiler_keyboard_has_no_skip_and_keeps_same_row_order():
    shown_ms = 1700000000000
    shown_dt = datetime.fromtimestamp(shown_ms / 1000, tz=timezone.utc)
    _, markup = render_card_front(_make_card(), _make_user(use_spoiler=True), shown_ms=shown_ms, undo_id=7)
    assert _row_texts(markup) == [["✏️ Edit", "↩️ Back"], ["⚠️ Forgot", "✅ Remember"]]
    assert all("sk" not in cb for cb in _button_callbacks(markup))

    _, markup_recent = render_card_front(
        _make_card(last_reviewed_at=shown_dt - timedelta(hours=2)),
        _make_user(use_spoiler=True),
        shown_ms=shown_ms,
        undo_id=7,
    )
    assert _row_texts(markup_recent) == [["✏️ Edit", "↩️ Back"], ["⚠️ Don't remember", "✅ Remember"]]


def test_grade_keyboard_shows_unarchive_only_when_archived():
    _, markup = render_card_back(_make_card(is_archived=True), shown_ms=1700000000000)
    assert "♻️ Unarchive" in _button_texts(markup)


def test_edit_menu_displays_translations_context_and_buttons():
    text_single, active_markup = _render_edit_menu(_make_card(is_archived=False))
    assert "<b>Translations:</b> месть" in text_single
    assert "<b>Context:</b> <i>none</i>" in text_single
    assert "Translations" in _button_texts(active_markup)
    assert "Context" in _button_texts(active_markup)
    assert "ed:f:42:translations" in _button_callbacks(active_markup)
    assert "ed:f:42:context" in _button_callbacks(active_markup)
    assert "📦 Archive (Hide)" in _button_texts(active_markup)
    assert "tr:ar:42" in _button_callbacks(active_markup)

    text_multi, archived_markup = _render_edit_menu(
        _make_card(is_archived=True, translations=["у", "возле"], context="послелог")
    )
    assert "<b>Translations:</b>\n• у\n• возле" in text_multi
    assert "<b>Context:</b> послелог" in text_multi
    assert "♻️ Unarchive" in _button_texts(archived_markup)
    assert "ed:un:42" in _button_callbacks(archived_markup)


def test_settings_train_button_starts_new_message():
    _, markup = _render_settings(_make_user())
    assert "tr:new" in _button_callbacks(markup)
