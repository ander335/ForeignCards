# Single-message flashcard training loop with stateless callbacks: Show, Next/Remember, Forgot/Don't remember, Back, and Archive.
# AI Agents: Keep docs/scheduler.md updated when changing rating actions, instant Next, Forgot/Don't remember labels, recency/reset headers, or undo/endless-loop behavior.

import asyncio
import html
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Sequence, Tuple
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from core.logger_config import logger
from db.db import (
    apply_review_and_fetch_next,
    fetch_next_card,
    get_card_with_forget_count,
    set_card_archived,
    undo_review,
)
from db.models import Card, Language, PromptSide, ReviewRating, User
from services.scheduler import ensure_utc, format_interval

LANGUAGE_META = {
    Language.ENGLISH: ("🇬🇧", "EN", "English"),
    Language.FINNISH: ("🇫🇮", "FI", "Finnish"),
    Language.CZECH: ("🇨🇿", "CS", "Czech"),
}


def format_lang_badge(language: Language) -> str:
    # Format compact flag + ISO code badge (e.g. '🇨🇿 CS').
    flag, code, _ = LANGUAGE_META[language]
    return f"{flag} {code}"


def format_translations_block(
    translations: Sequence[str],
    context: Optional[str] = None,
    *,
    bold: bool = False,
    spoiler: bool = False,
) -> str:
    # Render 1 meaning inline or 2+ meanings as bullets, with optional italic '(context)' line.
    if not translations: raise ValueError("Card translations cannot be empty")
    def _wrap(text: str, *, apply_bold: bool = False) -> str:
        out = f"<b>{text}</b>" if apply_bold else text
        return f"<tg-spoiler>{out}</tg-spoiler>" if spoiler else out
    items = [_wrap(html.escape(m), apply_bold=bold) for m in translations]
    block = items[0] if len(items) == 1 else "\n".join(f"• {item}" for item in items)
    if context:
        ctx_html = f"<i>({html.escape(context)})</i>"
        block += f"\n{_wrap(ctx_html)}"
    return block


def format_translations_inline(
    translations: Sequence[str],
    context: Optional[str] = None,
    *,
    html_escape: bool = True,
) -> str:
    # Render single-line comma-separated meanings with optional trailing context note.
    if not translations: raise ValueError("Card translations cannot be empty")
    if html_escape:
        joined = ", ".join(html.escape(m) for m in translations)
        return f"{joined} <i>({html.escape(context)})</i>" if context else joined
    joined = ", ".join(translations)
    return f"{joined} ({context})" if context else joined


def _format_last_reviewed(last_reviewed_at: Optional[datetime], shown_ts: int) -> str:
    # Format review recency as 'new' or single-unit '<N><s|m|h|d> ago'.
    if last_reviewed_at is None: return "new"
    shown_at = datetime.fromtimestamp(shown_ts, tz=timezone.utc)
    elapsed_sec = int(max(0.0, (shown_at - ensure_utc(last_reviewed_at)).total_seconds()))
    if elapsed_sec >= 86400: return f"{elapsed_sec // 86400}d ago"
    if elapsed_sec >= 3600: return f"{elapsed_sec // 3600}h ago"
    if elapsed_sec >= 60: return f"{elapsed_sec // 60}m ago"
    return f"{elapsed_sec}s ago"


def _build_header(card: Card, shown_ts: int, reset_count: int = 0) -> str:
    # Build compact card header with language, review recency, fail/0-streak count, and optional archived tag.
    parts = [
        format_lang_badge(card.language),
        _format_last_reviewed(card.last_reviewed_at, shown_ts),
        f"↻ {reset_count}",
    ]
    if card.is_archived: parts.append("📦 Archived")
    return " • ".join(parts)


def _build_utility_row(card: Card, undo_id: int) -> list[InlineKeyboardButton]:
    # Build utility row with Edit on the left, optional Back in the middle, and Unarchive for archived cards.
    row = [InlineKeyboardButton("✏️ Edit", callback_data=f"ed:m:{card.id}")]
    if undo_id > 0: row.append(InlineKeyboardButton("↩️ Back", callback_data=f"tr:un:{undo_id}"))
    if card.is_archived: row.append(InlineKeyboardButton("♻️ Unarchive", callback_data=f"ed:un:{card.id}"))
    return row


def render_card_front(
    card: Card,
    user: User,
    shown_ts: int,
    undo_id: int = 0,
    reset_count: int = 0,
) -> Tuple[str, InlineKeyboardMarkup]:
    # Render front face (2-tap Show Answer / instant Next, or 1-tap <tg-spoiler> reveal when user.use_spoiler is enabled).
    if user.use_spoiler: return _render_spoiler_card(card, user, shown_ts, undo_id, reset_count)
    header = _build_header(card, shown_ts, reset_count)
    prompt_body = (
        f"<b>{html.escape(card.term)}</b>"
        if user.prompt_side == PromptSide.TERM
        else format_translations_block(card.translations, card.context, bold=True)
    )
    text = f"{header}\n\n{prompt_body}"
    top_row = _build_utility_row(card, undo_id)
    bottom_row = [InlineKeyboardButton("👀 Show Answer", callback_data=f"tr:sh:{card.id}:{shown_ts}:{undo_id}")]
    if not card.is_archived: bottom_row.append(InlineKeyboardButton("✅ Next", callback_data=f"tr:n:{card.id}:{shown_ts}"))
    return text, InlineKeyboardMarkup([top_row, bottom_row])


def _render_spoiler_card(
    card: Card,
    user: User,
    shown_ts: int,
    undo_id: int = 0,
    reset_count: int = 0,
) -> Tuple[str, InlineKeyboardMarkup]:
    # Render 1-tap <tg-spoiler> card showing prompt and hidden answer with grading buttons immediately.
    header = _build_header(card, shown_ts, reset_count)
    term_esc = html.escape(card.term)
    example_part = f"\n<blockquote><tg-spoiler>{html.escape(card.example)}</tg-spoiler></blockquote>" if card.example else ""
    if user.prompt_side == PromptSide.TERM:
        answer_lines = format_translations_block(card.translations, card.context, spoiler=True)
        if card.transcription: answer_lines = f"<tg-spoiler>[{html.escape(card.transcription)}]</tg-spoiler>\n{answer_lines}"
        text = f"{header}\n\n<b>{term_esc}</b>\n\n{answer_lines}{example_part}"
    else:
        prompt_block = format_translations_block(card.translations, card.context, bold=True)
        term_reveal = f"{term_esc} [{html.escape(card.transcription)}]" if card.transcription else term_esc
        text = f"{header}\n\n{prompt_block}\n\n<tg-spoiler>{term_reveal}</tg-spoiler>{example_part}"
    return text, _build_grade_keyboard(card, shown_ts, undo_id)


def render_card_back(card: Card, shown_ts: int, undo_id: int = 0, reset_count: int = 0) -> Tuple[str, InlineKeyboardMarkup]:
    # Render full revealed flashcard with grading actions.
    header = _build_header(card, shown_ts, reset_count)
    term_line = f"<b>{html.escape(card.term)}</b>"
    if card.transcription: term_line += f" <code>[{html.escape(card.transcription)}]</code>"
    body = f"{term_line}\n{format_translations_block(card.translations, card.context)}"
    if card.example: body += f"\n\n<blockquote>{html.escape(card.example)}</blockquote>"
    return f"{header}\n\n{body}", _build_grade_keyboard(card, shown_ts, undo_id)


def _negative_grade_label(card: Card, shown_ts: int) -> str:
    # Label negative button 'Don't remember' when card was already reviewed within the last 24 hours.
    if card.last_reviewed_at is not None:
        shown_at = datetime.fromtimestamp(shown_ts, tz=timezone.utc)
        if (shown_at - ensure_utc(card.last_reviewed_at)) < timedelta(days=1):
            return "⚠️ Don't remember"
    return "⚠️ Forgot"


def _build_grade_keyboard(card: Card, shown_ts: int, undo_id: int) -> InlineKeyboardMarkup:
    # Build grading keyboard with Edit/Back on top and Forgot (or Don't remember)/Remember on bottom.
    top_row = _build_utility_row(card, undo_id)
    bottom_row = [
        InlineKeyboardButton(_negative_grade_label(card, shown_ts), callback_data=f"tr:f:{card.id}:{shown_ts}"),
        InlineKeyboardButton("✅ Remember", callback_data=f"tr:r:{card.id}:{shown_ts}"),
    ]
    return InlineKeyboardMarkup([top_row, bottom_row])


async def _safe_answer(query, text: Optional[str] = None, show_alert: bool = False) -> None:
    # Answer a callback query without blocking or failing card rendering if the query expired.
    if not query: return
    try:
        await query.answer(text=text or None, show_alert=show_alert)
    except BadRequest as e:
        logger.debug(f"Callback query answer skipped: {e}")


async def _safe_edit_or_send(update: Update, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, send_new: bool = False) -> None:
    # Update existing callback message in place or send a new reply when invoked via command/new-session trigger.
    query = update.callback_query
    if not send_new and query and query.message:
        try:
            await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=reply_markup)
            return
        except BadRequest as e:
            if "Message is not modified" in str(e): return
            logger.warning(f"Failed to edit training message, sending new message: {e}")
    if update.effective_message:
        await update.effective_message.reply_text(text=text, parse_mode="HTML", reply_markup=reply_markup)


async def _answer_and_render(
    update: Update,
    text: str,
    *,
    toast: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    send_new: bool = False,
) -> None:
    # Execute Telegram callback toast and message edit/send concurrently to eliminate a sequential API RTT.
    if update.callback_query and toast is not None:
        await asyncio.gather(
            _safe_answer(update.callback_query, toast),
            _safe_edit_or_send(update, text, reply_markup=reply_markup, send_new=send_new),
        )
        return
    await _safe_edit_or_send(update, text, reply_markup=reply_markup, send_new=send_new)


def _render_next_card_payload(
    card: Optional[Card],
    reset_count: int,
    user: User,
    now: datetime,
    *,
    undo_id: int = 0,
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    # Render either the empty-deck prompt or the next card front face.
    if not card:
        _, _, lang_name = LANGUAGE_META[user.active_language]
        text = (
            f"{format_lang_badge(user.active_language)} deck is empty.\n\n"
            f"Send a message like <code>word. translation</code> to add your first {lang_name} card!"
        )
        return text, None
    shown_ts = int(now.timestamp())
    return render_card_front(card, user, shown_ts, undo_id=undo_id, reset_count=reset_count)


async def show_next_card(
    update: Update,
    user: User,
    *,
    last_card_id: Optional[int] = None,
    exclude_card_id: Optional[int] = None,
    undo_id: int = 0,
    send_new: bool = False,
    toast: Optional[str] = None,
) -> None:
    # Pick and render the next study card for user.active_language in a single DB query and concurrent Telegram calls.
    now = datetime.now(timezone.utc)
    card, reset_count = fetch_next_card(
        user.user_id,
        user.active_language,
        last_card_id=last_card_id,
        exclude_card_id=exclude_card_id,
        now=now,
        limit=30,
    )
    text, markup = _render_next_card_payload(card, reset_count, user, now, undo_id=undo_id)
    await _answer_and_render(update, text, toast=toast, reply_markup=markup, send_new=send_new)


async def show_specific_card(
    update: Update,
    user: User,
    card_id: int,
    undo_id: int = 0,
    toast: Optional[str] = None,
) -> None:
    # Render a specific card by ID in the training message view using a single DB query.
    card, reset_count = get_card_with_forget_count(card_id, user_id=user.user_id)
    if not card:
        await _answer_and_render(update, f"Card #{card_id} not found.", toast=toast)
        return
    shown_ts = int(datetime.now(timezone.utc).timestamp())
    text, markup = render_card_front(card, user, shown_ts, undo_id=undo_id, reset_count=reset_count)
    await _answer_and_render(update, text, toast=toast, reply_markup=markup)


async def train_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Handle /train command to start a single-message flashcard training session.
    user = await check_user_access(update, context)
    if not user: return
    logger.info(f"Starting /train for user {user.user_id} (lang={user.active_language.value})")
    await show_next_card(update, user)


async def handle_train_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Stateless callback router for tr:* training actions (go, new, sh, n, r, f, un, ar, vw).
    t_start = time.perf_counter()
    query = update.callback_query
    user = await check_user_access(update, context)
    if not user:
        await _safe_answer(query)
        return

    parts = query.data.split(":")
    action = parts[1]

    if action in ("go", "new"):
        await show_next_card(update, user, send_new=(action == "new"), toast="")
        return

    if action == "sh":
        card_id, shown_ts, undo_id = int(parts[2]), int(parts[3]), int(parts[4])
        t_db = time.perf_counter()
        card, reset_count = get_card_with_forget_count(card_id, user_id=user.user_id)
        db_ms = (time.perf_counter() - t_db) * 1000
        if not card:
            await _safe_answer(query, "Card not found.", show_alert=True)
            return
        text, markup = render_card_back(card, shown_ts=shown_ts, undo_id=undo_id, reset_count=reset_count)
        t_tg = time.perf_counter()
        await _answer_and_render(update, text, toast="", reply_markup=markup)
        tg_ms = (time.perf_counter() - t_tg) * 1000
        logger.info(f"Handled tr:sh card #{card_id} (db={db_ms:.1f}ms, tg={tg_ms:.1f}ms, total={(time.perf_counter() - t_start) * 1000:.1f}ms)")
        return

    if action in ("n", "r", "f"):
        card_id, shown_ts = int(parts[2]), int(parts[3])
        instant = action == "n"
        rating = ReviewRating.FORGOT if action == "f" else ReviewRating.REMEMBER
        shown_at = datetime.fromtimestamp(shown_ts, tz=timezone.utc)
        now = datetime.now(timezone.utc)
        t_db = time.perf_counter()
        try:
            updated_card, review, next_card, next_forgets = apply_review_and_fetch_next(
                user.user_id,
                user.active_language,
                card_id,
                rating,
                user.prompt_side,
                shown_at,
                instant=instant,
                now=now,
                limit=30,
            )
        except ValueError as e:
            logger.warning(f"Review failed for card #{card_id}: {e}")
            await show_next_card(update, user, toast="Card no longer exists.")
            return
        db_ms = (time.perf_counter() - t_db) * 1000
        if updated_card is None or review is None:
            await _safe_answer(query, "Already graded")
            return
        toast = f"✅ Next in {format_interval(updated_card.interval_days)}" if rating == ReviewRating.REMEMBER else "⚠️ Relearn in 3m"
        text, markup = _render_next_card_payload(next_card, next_forgets, user, now, undo_id=review.id)
        t_tg = time.perf_counter()
        await _answer_and_render(update, text, toast=toast, reply_markup=markup)
        tg_ms = (time.perf_counter() - t_tg) * 1000
        next_id = next_card.id if next_card else None
        logger.info(
            f"Handled tr:{action} card #{card_id} -> #{next_id} "
            f"(db={db_ms:.1f}ms, tg={tg_ms:.1f}ms, total={(time.perf_counter() - t_start) * 1000:.1f}ms)"
        )
        return

    if action == "un":
        review_id = int(parts[2])
        restored = undo_review(user.user_id, review_id)
        if not restored:
            await _safe_answer(query, "Nothing to undo.", show_alert=True)
            return
        await show_specific_card(update, user, restored.id, undo_id=0, toast="↩️ Back")
        return

    if action == "ar":
        card_id = int(parts[2])
        archived = set_card_archived(user.user_id, card_id, archived=True)
        if not archived:
            await _safe_answer(query, "Card not found.", show_alert=True)
            return
        await show_next_card(
            update, user, last_card_id=card_id, exclude_card_id=card_id, toast=f"📦 Archived #{card_id} (hidden from study)"
        )
        return

    if action == "vw":
        card_id = int(parts[2])
        await show_specific_card(update, user, card_id, toast="")
        return

    await _safe_answer(query, "Unknown action.", show_alert=True)
