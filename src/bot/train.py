# Single-message flashcard training loop with stateless callbacks, Show, Remember/Forgot, Skip, Undo, and Archive.

import html
from datetime import datetime, timezone
from typing import Callable, Optional, Tuple
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from core.logger_config import logger
from db.db import (
    apply_review,
    count_due_cards,
    get_card,
    get_study_candidates,
    get_user,
    set_card_archived,
    undo_review,
)
from db.models import Card, Language, PromptSide, ReviewRating, User
from services.scheduler import format_interval, pick_next_card, preview_remember_interval

LANGUAGE_META = {
    Language.ENGLISH: ("🇬🇧", "EN", "English"),
    Language.FINNISH: ("🇫🇮", "FI", "Finnish"),
    Language.CZECH: ("🇨🇿", "CS", "Czech"),
}


def format_lang_badge(language: Language) -> str:
    # Format compact flag + ISO code badge (e.g. '🇨🇿 CS').
    flag, code, _ = LANGUAGE_META[language]
    return f"{flag} {code}"


def _build_header(card: Card, due_count: int, is_ahead: bool) -> str:
    # Build single-line card status header.
    badge = format_lang_badge(card.language)
    if card.is_archived: return f"{badge} • #{card.id} • 📦 Archived"
    status = "✨ Ahead" if is_ahead else f"{due_count} due"
    return f"{badge} • #{card.id} • {status}"


def render_card_front(card: Card, user: User, due_count: int, is_ahead: bool, shown_ts: int, undo_id: int = 0) -> Tuple[str, InlineKeyboardMarkup]:
    # Render front face (2-tap Show Answer, or 1-tap <tg-spoiler> reveal when user.use_spoiler is enabled).
    if user.use_spoiler: return _render_spoiler_card(card, user, due_count, is_ahead, shown_ts, undo_id)
    header = _build_header(card, due_count, is_ahead)
    prompt = card.term if user.prompt_side == PromptSide.TERM else card.translation
    text = f"{header}\n\n<b>{html.escape(prompt)}</b>"
    row1 = [InlineKeyboardButton("👀 Show Answer", callback_data=f"tr:sh:{card.id}:{shown_ts}:{undo_id}")]
    row2 = []
    if undo_id > 0: row2.append(InlineKeyboardButton("↩️ Undo", callback_data=f"tr:un:{undo_id}"))
    row2.append(InlineKeyboardButton("✏️ Edit", callback_data=f"ed:m:{card.id}"))
    if card.is_archived:
        row2.append(InlineKeyboardButton("♻️ Unarchive", callback_data=f"ed:un:{card.id}"))
    else:
        row2.append(InlineKeyboardButton("⏭ Skip", callback_data=f"tr:sk:{card.id}:{undo_id}"))
    return text, InlineKeyboardMarkup([row1, row2])


def _render_spoiler_card(card: Card, user: User, due_count: int, is_ahead: bool, shown_ts: int, undo_id: int = 0) -> Tuple[str, InlineKeyboardMarkup]:
    # Render 1-tap <tg-spoiler> card showing prompt and hidden answer with grading buttons immediately.
    header = _build_header(card, due_count, is_ahead)
    term_esc = html.escape(card.term)
    transl_esc = html.escape(card.translation)
    example_part = f"\n<blockquote><tg-spoiler>{html.escape(card.example)}</tg-spoiler></blockquote>" if card.example else ""
    if user.prompt_side == PromptSide.TERM:
        answer_lines = f"<tg-spoiler>{transl_esc}</tg-spoiler>"
        if card.transcription: answer_lines = f"<tg-spoiler>[{html.escape(card.transcription)}]</tg-spoiler>\n{answer_lines}"
        text = f"{header}\n\n<b>{term_esc}</b>\n\n{answer_lines}{example_part}"
    else:
        term_reveal = f"{term_esc} [{html.escape(card.transcription)}]" if card.transcription else term_esc
        text = f"{header}\n\n<b>{transl_esc}</b>\n\n<tg-spoiler>{term_reveal}</tg-spoiler>{example_part}"
    return text, _build_grade_keyboard(card, shown_ts, undo_id, include_skip=True)


def render_card_back(card: Card, due_count: int, is_ahead: bool, shown_ts: int, undo_id: int = 0) -> Tuple[str, InlineKeyboardMarkup]:
    # Render full revealed flashcard with next interval preview and grading actions.
    header = _build_header(card, due_count, is_ahead)
    term_line = f"<b>{html.escape(card.term)}</b>"
    if card.transcription: term_line += f" <code>[{html.escape(card.transcription)}]</code>"
    body = f"{term_line}\n{html.escape(card.translation)}"
    if card.example: body += f"\n\n<blockquote>{html.escape(card.example)}</blockquote>"
    return f"{header}\n\n{body}", _build_grade_keyboard(card, shown_ts, undo_id, include_skip=False)


def _build_grade_keyboard(card: Card, shown_ts: int, undo_id: int, include_skip: bool) -> InlineKeyboardMarkup:
    # Build grading keyboard with interval preview, optional Undo/Skip, Edit, and Archive/Unarchive.
    next_days = preview_remember_interval(card)
    row1 = [
        InlineKeyboardButton("❌ Forgot", callback_data=f"tr:f:{card.id}:{shown_ts}"),
        InlineKeyboardButton(f"✅ Remember ({format_interval(next_days)})", callback_data=f"tr:r:{card.id}:{shown_ts}"),
    ]
    row2 = []
    if undo_id > 0: row2.append(InlineKeyboardButton("↩️ Undo", callback_data=f"tr:un:{undo_id}"))
    row2.append(InlineKeyboardButton("✏️ Edit", callback_data=f"ed:m:{card.id}"))
    if include_skip and not card.is_archived:
        row2.append(InlineKeyboardButton("⏭ Skip", callback_data=f"tr:sk:{card.id}:{undo_id}"))
    if card.is_archived:
        row2.append(InlineKeyboardButton("♻️ Unarchive", callback_data=f"ed:un:{card.id}"))
    else:
        row2.append(InlineKeyboardButton("📦 Archive", callback_data=f"tr:ar:{card.id}"))
    return InlineKeyboardMarkup([row1, row2])


async def _safe_edit_or_send(update: Update, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
    # Update existing callback message in place or send a new reply when invoked via command.
    query = update.callback_query
    if query and query.message:
        try:
            await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=reply_markup)
            return
        except BadRequest as e:
            if "Message is not modified" in str(e): return
            logger.warning(f"Failed to edit training message, sending new message: {e}")
    if update.effective_message:
        await update.effective_message.reply_text(text=text, parse_mode="HTML", reply_markup=reply_markup)


async def show_next_card(
    update: Update,
    user: User,
    *,
    last_card_id: Optional[int] = None,
    exclude_card_id: Optional[int] = None,
    undo_id: int = 0,
) -> None:
    # Pick and render the next study card for user.active_language in place.
    now = datetime.now(timezone.utc)
    candidates = get_study_candidates(user.user_id, user.active_language, limit=20)
    card, is_ahead = pick_next_card(candidates, now=now, last_card_id=last_card_id, exclude_card_id=exclude_card_id)
    if not card:
        _, _, lang_name = LANGUAGE_META[user.active_language]
        text = (
            f"{format_lang_badge(user.active_language)} deck is empty.\n\n"
            f"Send a message like <code>word. translation</code> to add your first {lang_name} card!"
        )
        await _safe_edit_or_send(update, text)
        return
    due_count = count_due_cards(user.user_id, user.active_language, now=now)
    shown_ts = int(now.timestamp())
    text, markup = render_card_front(card, user, due_count, is_ahead, shown_ts, undo_id=undo_id)
    await _safe_edit_or_send(update, text, reply_markup=markup)


async def show_specific_card(update: Update, user: User, card_id: int, undo_id: int = 0) -> None:
    # Render a specific card by ID in the training message view.
    card = get_card(card_id, user_id=user.user_id)
    if not card:
        await _safe_edit_or_send(update, f"Card #{card_id} not found.")
        return
    now = datetime.now(timezone.utc)
    due_count = count_due_cards(user.user_id, card.language, now=now)
    is_ahead = due_count == 0
    shown_ts = int(now.timestamp())
    text, markup = render_card_front(card, user, due_count, is_ahead, shown_ts, undo_id=undo_id)
    await _safe_edit_or_send(update, text, reply_markup=markup)


async def train_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Handle /train command to start a single-message flashcard training session.
    if not await check_user_access(update, context): return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")
    logger.info(f"Starting /train for user {user.user_id} (lang={user.active_language.value})")
    await show_next_card(update, user)


async def handle_train_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Stateless callback router for tr:* training actions (go, sh, r, f, sk, un, ar, vw).
    query = update.callback_query
    if not await check_user_access(update, context):
        await query.answer()
        return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")

    parts = query.data.split(":")
    action = parts[1]

    if action == "go":
        await query.answer()
        await show_next_card(update, user)
        return

    if action == "sh":
        card_id, shown_ts, undo_id = int(parts[2]), int(parts[3]), int(parts[4])
        card = get_card(card_id, user_id=user.user_id)
        if not card:
            await query.answer("Card not found.", show_alert=True)
            return
        await query.answer()
        now = datetime.now(timezone.utc)
        due_count = count_due_cards(user.user_id, card.language, now=now)
        text, markup = render_card_back(card, due_count, is_ahead=(due_count == 0), shown_ts=shown_ts, undo_id=undo_id)
        await _safe_edit_or_send(update, text, reply_markup=markup)
        return

    if action in ("r", "f"):
        card_id, shown_ts = int(parts[2]), int(parts[3])
        rating = ReviewRating.REMEMBER if action == "r" else ReviewRating.FORGOT
        shown_at = datetime.fromtimestamp(shown_ts, tz=timezone.utc)
        try:
            updated_card, review = apply_review(user.user_id, card_id, rating, user.prompt_side, shown_at)
        except ValueError as e:
            logger.warning(f"Review failed for card #{card_id}: {e}")
            await query.answer("Card no longer exists.", show_alert=True)
            await show_next_card(update, user)
            return
        if updated_card is None or review is None:
            await query.answer("Already graded")
            return
        toast = f"✅ Next in {format_interval(updated_card.interval_days)}" if rating == ReviewRating.REMEMBER else "❌ Relearn in 3m"
        await query.answer(toast)
        await show_next_card(update, user, last_card_id=card_id, exclude_card_id=card_id, undo_id=review.id)
        return

    if action == "sk":
        card_id, undo_id = int(parts[2]), int(parts[3])
        await query.answer("⏭ Skipped")
        await show_next_card(update, user, last_card_id=card_id, exclude_card_id=card_id, undo_id=undo_id)
        return

    if action == "un":
        review_id = int(parts[2])
        restored = undo_review(user.user_id, review_id)
        if not restored:
            await query.answer("Nothing to undo.", show_alert=True)
            return
        await query.answer(f"↩️ Undid #{restored.id}")
        await show_specific_card(update, user, restored.id, undo_id=0)
        return

    if action == "ar":
        card_id = int(parts[2])
        archived = set_card_archived(user.user_id, card_id, archived=True)
        if not archived:
            await query.answer("Card not found.", show_alert=True)
            return
        await query.answer(f"📦 Archived #{card_id}")
        await show_next_card(update, user, last_card_id=card_id, exclude_card_id=card_id)
        return

    if action == "vw":
        card_id = int(parts[2])
        await query.answer()
        await show_specific_card(update, user, card_id)
        return

    await query.answer("Unknown action.", show_alert=True)
