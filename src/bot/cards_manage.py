# Card entry ('.'-delimited single/batch), duplicate detection, 1-field ForceReply edit, delete, and /find search.

import html
import re
from datetime import datetime, timezone
from typing import Callable, List, Optional, Tuple, Union
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.train import (
    LANGUAGE_META,
    format_lang_badge,
    format_translations_block,
    format_translations_inline,
    render_card_front,
    show_specific_card,
)
from core.logger_config import logger
from core.security_utils import InputValidator
from db.db import (
    add_cards,
    delete_cards_by_ids,
    find_duplicate_card,
    get_card,
    get_card_forget_count,
    get_user,
    search_cards,
    set_card_archived,
    update_card_field,
)
from db.models import Card, Language, User
from services.card_parser import (
    MAX_CONTEXT_LEN,
    MAX_EXAMPLE_LEN,
    MAX_TERM_LEN,
    MAX_TRANSCRIPTION_LEN,
    MAX_TRANSLATION_LEN,
    CardParseError,
    has_card_delimiter,
    parse_card_line,
    parse_card_lines,
    parse_translations,
)

_EDIT_PROMPT_RE = re.compile(r"Edit (term|translations|context|transcription|example) for card #(\d+)(?: \[m:(\d+)\])?")
_FIELD_MAX_LEN = {
    "term": MAX_TERM_LEN,
    "translations": MAX_TRANSLATION_LEN,
    "context": MAX_CONTEXT_LEN,
    "transcription": MAX_TRANSCRIPTION_LEN,
    "example": MAX_EXAMPLE_LEN,
}


def _render_edit_menu(card: Card) -> Tuple[str, InlineKeyboardMarkup]:
    # Render 1-field Edit selector menu with current card values and hard-delete option.
    if len(card.translations) == 1:
        transl_line = f"<b>Translations:</b> {html.escape(card.translations[0])}"
    else:
        transl_line = f"<b>Translations:</b>\n{format_translations_block(card.translations)}"
    ctx = html.escape(card.context) if card.context else "<i>none</i>"
    transc = html.escape(card.transcription) if card.transcription else "<i>none</i>"
    example = html.escape(card.example) if card.example else "<i>none</i>"
    text = (
        f"✏️ <b>Edit Card #{card.id}</b> ({format_lang_badge(card.language)})\n\n"
        f"<b>Term:</b> {html.escape(card.term)}\n"
        f"{transl_line}\n"
        f"<b>Context:</b> {ctx}\n"
        f"<b>Transcription:</b> {transc}\n"
        f"<b>Example:</b> {example}"
    )
    archive_btn = (
        InlineKeyboardButton("♻️ Unarchive", callback_data=f"ed:un:{card.id}")
        if card.is_archived
        else InlineKeyboardButton("📦 Archive (Hide)", callback_data=f"tr:ar:{card.id}")
    )
    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Term", callback_data=f"ed:f:{card.id}:term"),
            InlineKeyboardButton("Translations", callback_data=f"ed:f:{card.id}:translations"),
        ],
        [
            InlineKeyboardButton("Context", callback_data=f"ed:f:{card.id}:context"),
            InlineKeyboardButton("Transcription", callback_data=f"ed:f:{card.id}:transcription"),
        ],
        [
            InlineKeyboardButton("Example", callback_data=f"ed:f:{card.id}:example"),
            archive_btn,
        ],
        [
            InlineKeyboardButton("🗑 Delete", callback_data=f"ed:dc:{card.id}"),
            InlineKeyboardButton("⬅️ Back", callback_data=f"tr:vw:{card.id}"),
        ],
    ])
    return text, markup


async def _try_delete_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> None:
    # Best-effort delete of temporary ForceReply prompt/reply messages.
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as e:
        logger.debug(f"Could not delete temporary message {message_id}: {e}")


async def _handle_edit_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User, match: re.Match) -> None:
    # Apply stateless ForceReply field edit, clean up temp messages, and refresh card in place.
    field, card_id_str, origin_msg_str = match.group(1), match.group(2), match.group(3)
    card_id = int(card_id_str)
    origin_msg_id = int(origin_msg_str) if origin_msg_str else None
    raw_value = update.message.text or ""
    new_value: Union[None, str, List[str]]
    if field == "translations":
        try:
            new_value = list(parse_translations(raw_value))
        except CardParseError as e:
            await update.message.reply_text(f"❌ {html.escape(str(e))}. Tap Edit to try again.")
            return
    else:
        cleaned = InputValidator.sanitize_text(raw_value, max_length=_FIELD_MAX_LEN[field])
        if field in ("context", "transcription", "example") and cleaned.lower() in ("-", "clear", "none"):
            new_value = None
        elif field == "term" and not cleaned:
            await update.message.reply_text("❌ Term cannot be empty. Tap Edit to try again.")
            return
        else:
            new_value = cleaned if cleaned else None

    updated = update_card_field(user.user_id, card_id, field, new_value)
    chat_id = update.effective_chat.id
    await _try_delete_message(context, chat_id, update.message.reply_to_message.message_id)
    await _try_delete_message(context, chat_id, update.message.message_id)

    if not updated:
        await context.bot.send_message(chat_id=chat_id, text=f"Card #{card_id} not found.")
        return

    shown_ts = int(datetime.now(timezone.utc).timestamp())
    reset_count = get_card_forget_count(updated.id)
    card_text, card_markup = render_card_front(updated, user, shown_ts=shown_ts, reset_count=reset_count)
    if origin_msg_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=origin_msg_id, text=card_text, parse_mode="HTML", reply_markup=card_markup
            )
            return
        except BadRequest as e:
            logger.debug(f"Could not refresh origin card message {origin_msg_id}: {e}")
    await context.bot.send_message(chat_id=chat_id, text=card_text, parse_mode="HTML", reply_markup=card_markup)


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Handle plain-text messages: either a ForceReply field edit or '.'-delimited card/batch entry.
    if not await check_user_access(update, context): return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")

    reply_to = update.message.reply_to_message
    if reply_to and reply_to.from_user and reply_to.from_user.is_bot and reply_to.text:
        edit_match = _EDIT_PROMPT_RE.search(reply_to.text)
        if edit_match:
            await _handle_edit_reply(update, context, user, edit_match)
            return

    raw_text = update.message.text or ""
    if not has_card_delimiter(raw_text):
        logger.debug(f"Ignoring non-card plain text from user {user.user_id}")
        return

    try:
        parsed_cards = parse_card_lines(raw_text)
    except CardParseError as e:
        logger.info(f"Card parse failed for user {user.user_id}: {e}")
        dismiss_markup = InlineKeyboardMarkup([[InlineKeyboardButton("✖️ Dismiss", callback_data="cm:dx")]])
        await update.message.reply_text(
            f"❌ {html.escape(str(e))}\n\n"
            "Format: <code>term. meaning 1, meaning 2 (context)</code> or <code>term. translation. transcription. example</code>",
            parse_mode="HTML",
            reply_markup=dismiss_markup,
        )
        return

    lang = user.active_language
    flag, _, lang_name = LANGUAGE_META[lang]

    if len(parsed_cards) == 1:
        entry = parsed_cards[0]
        dup = find_duplicate_card(user.user_id, lang, entry.term)
        if dup:
            archived_tag = " (📦 Archived)" if dup.is_archived else ""
            dup_text = (
                f"⚠️ Duplicate in {flag} {lang_name} (#{dup.id}{archived_tag}):\n"
                f"<b>{html.escape(dup.term)}</b> — {format_translations_inline(dup.translations, dup.context)}"
            )
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("➕ Add Anyway", callback_data=f"cm:da:{lang.value}"),
                InlineKeyboardButton("✏️ Edit Existing", callback_data=f"ed:m:{dup.id}"),
                InlineKeyboardButton("✖️ Cancel", callback_data="cm:cx"),
            ]])
            await update.message.reply_text(dup_text, parse_mode="HTML", reply_markup=markup, reply_to_message_id=update.message.message_id)
            return

        created = add_cards(user.user_id, lang, parsed_cards)
        card = created[0]
        reply = (
            f"✅ Added {flag} {lang_name} card #{card.id}:\n"
            f"<b>{html.escape(card.term)}</b> — {format_translations_inline(card.translations, card.context)}"
        )
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("▶️ Train Now", callback_data="tr:new"),
            InlineKeyboardButton("✏️ Edit", callback_data=f"ed:m:{card.id}"),
            InlineKeyboardButton("↩️ Undo", callback_data=f"cm:ub:{card.id}:{card.id}"),
        ]])
        await update.message.reply_text(reply, parse_mode="HTML", reply_markup=markup)
        return

    created = add_cards(user.user_id, lang, parsed_cards)
    first_id, last_id = created[0].id, created[-1].id
    reply = f"✅ Added {len(created)} {lang_name} cards (#{first_id}–#{last_id})"
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("▶️ Train Now", callback_data="tr:new"),
        InlineKeyboardButton("↩️ Undo Batch", callback_data=f"cm:ub:{first_id}:{last_id}"),
    ]])
    await update.message.reply_text(reply, parse_mode="HTML", reply_markup=markup)


async def handle_card_manage_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Stateless callback handler for cm:* (duplicate add-anyway, cancel, undo batch).
    query = update.callback_query
    if not await check_user_access(update, context):
        await query.answer()
        return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")

    parts = query.data.split(":")
    action = parts[1]

    if action == "cx":
        await query.answer("Cancelled")
        await query.edit_message_text("✖️ Cancelled.")
        return

    if action == "dx":
        await query.answer()
        if query.message:
            await _try_delete_message(context, query.message.chat_id, query.message.message_id)
        return

    if action == "da":
        lang = Language(parts[2])
        orig_msg = query.message.reply_to_message if query.message else None
        if not orig_msg or not orig_msg.text:
            await query.answer("Original message unavailable.", show_alert=True)
            return
        try:
            entry = parse_card_line(orig_msg.text)
        except CardParseError as e:
            await query.answer(str(e), show_alert=True)
            return
        card = add_cards(user.user_id, lang, [entry])[0]
        flag, _, lang_name = LANGUAGE_META[lang]
        await query.answer(f"Added #{card.id}")
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("▶️ Train Now", callback_data="tr:new"),
            InlineKeyboardButton("✏️ Edit", callback_data=f"ed:m:{card.id}"),
            InlineKeyboardButton("↩️ Undo", callback_data=f"cm:ub:{card.id}:{card.id}"),
        ]])
        await query.edit_message_text(
            f"✅ Added {flag} {lang_name} card #{card.id}:\n"
            f"<b>{html.escape(card.term)}</b> — {format_translations_inline(card.translations, card.context)}",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if action == "ub":
        first_id, last_id = int(parts[2]), int(parts[3])
        if last_id < first_id or (last_id - first_id) > 500:
            await query.answer("Invalid batch range.", show_alert=True)
            return
        deleted = delete_cards_by_ids(user.user_id, list(range(first_id, last_id + 1)))
        await query.answer(f"Undid {deleted} card(s)")
        await query.edit_message_text(f"↩️ Removed {deleted} added card(s).")
        return

    await query.answer("Unknown action.", show_alert=True)


async def handle_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Stateless callback handler for ed:* (edit menu, ForceReply field prompt, delete confirm/execute, unarchive).
    query = update.callback_query
    if not await check_user_access(update, context):
        await query.answer()
        return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")

    parts = query.data.split(":")
    action = parts[1]
    card_id = int(parts[2])

    if action == "m":
        card = get_card(card_id, user_id=user.user_id)
        if not card:
            await query.answer("Card not found.", show_alert=True)
            return
        await query.answer()
        text, markup = _render_edit_menu(card)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "f":
        field = parts[3]
        if field not in _FIELD_MAX_LEN:
            await query.answer("Unknown field.", show_alert=True)
            return
        card = get_card(card_id, user_id=user.user_id)
        if not card:
            await query.answer("Card not found.", show_alert=True)
            return
        await query.answer()
        if field == "translations":
            current_line = f"\nCurrent: <code>{html.escape(', '.join(card.translations))}</code>"
            hint = " (comma-separated meanings)"
            placeholder = "meaning 1, meaning 2"
        else:
            current_val = getattr(card, field)
            current_line = f"\nCurrent: <code>{html.escape(current_val)}</code>" if current_val else "\nCurrent: <i>empty</i>"
            hint = " (send <code>-</code> to clear)" if field in ("context", "transcription", "example") else ""
            placeholder = f"New {field}..."
        origin_tag = f" [m:{query.message.message_id}]" if query.message else ""
        prompt_text = f"✏️ Edit {field} for card #{card.id}{origin_tag}{current_line}\n\nReply with new value{hint}:"
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=prompt_text,
            parse_mode="HTML",
            reply_markup=ForceReply(selective=True, input_field_placeholder=placeholder),
        )
        return

    if action == "dc":
        card = get_card(card_id, user_id=user.user_id)
        if not card:
            await query.answer("Card not found.", show_alert=True)
            return
        await query.answer()
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("⚠️ Confirm Delete", callback_data=f"ed:dd:{card.id}"),
            InlineKeyboardButton("⬅️ Cancel", callback_data=f"ed:m:{card.id}"),
        ]])
        await query.edit_message_text(
            f"🗑 Permanently delete card #{card.id} (<b>{html.escape(card.term)}</b>) and its review history?",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if action == "dd":
        deleted = delete_cards_by_ids(user.user_id, [card_id])
        await query.answer("🗑 Deleted" if deleted else "Already deleted")
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Next Card", callback_data="tr:go")]])
        await query.edit_message_text(f"🗑 Deleted card #{card_id}.", reply_markup=markup)
        return

    if action == "un":
        restored = set_card_archived(user.user_id, card_id, archived=False)
        if not restored:
            await query.answer("Card not found.", show_alert=True)
            return
        await query.answer(f"♻️ Unarchived #{card_id}")
        await show_specific_card(update, user, card_id)
        return

    await query.answer("Unknown action.", show_alert=True)


async def find_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Handle /find <query> command using case-insensitive ILIKE search across term, translations, and context.
    if not await check_user_access(update, context): return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")
    query_text = " ".join(context.args).strip() if context.args else ""
    if not query_text:
        await update.message.reply_text("Usage: <code>/find query</code>", parse_mode="HTML")
        return

    matches = search_cards(user.user_id, query_text, limit=10)
    if not matches:
        await update.message.reply_text(f"🔍 No cards found matching <code>{html.escape(query_text)}</code>.", parse_mode="HTML")
        return

    lines = [f"🔍 Matches for <code>{html.escape(query_text)}</code> ({len(matches)}):"]
    buttons = []
    for c in matches:
        flag, _, _ = LANGUAGE_META[c.language]
        arch = " 📦" if c.is_archived else ""
        lines.append(f"• {flag} #{c.id}{arch} <b>{html.escape(c.term)}</b> — {format_translations_inline(c.translations, c.context)}")
        transl_plain = format_translations_inline(c.translations, c.context, html_escape=False)
        label = f"{flag} #{c.id} {c.term[:22]} — {transl_plain[:22]}"
        buttons.append([
            InlineKeyboardButton(label, callback_data=f"tr:vw:{c.id}"),
            InlineKeyboardButton("✏️", callback_data=f"ed:m:{c.id}"),
        ])
    await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))
