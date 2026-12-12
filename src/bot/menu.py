# Menu, settings, 1-tap language switchers (/en, /fi, /cs), and /stats handlers.

from typing import Callable, Tuple
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.train import LANGUAGE_META, format_lang_badge, show_next_card
from core.logger_config import logger
from db.db import get_user, get_user_stats, update_user_settings
from db.models import Language, PromptSide, User

HELP_TEXT = (
    "📚 <b>ForeignCards Bot</b>\n\n"
    "<b>➕ Add Cards (just send text):</b>\n"
    "• <code>term. translation</code>\n"
    "• <code>term. meaning 1, meaning 2 (context)</code>\n"
    "• <code>term. translation. transcription. example</code>\n"
    "• Skip transcription: <code>term. translation.. example</code>\n"
    "• Multi-line paste adds a batch sequentially\n\n"
    "<b>🎯 Training & Navigation:</b>\n"
    "• /train — start single-message review loop\n"
    "• /en /fi /cs — switch deck & train immediately\n"
    "• /find <i>query</i> — search cards by term, translation, or context\n"
    "• /settings — language, prompt side & spoiler mode\n"
    "• /stats — deck counts, retention & speed"
)


def _render_settings(user: User) -> Tuple[str, InlineKeyboardMarkup]:
    # Build settings summary text and inline toggle keyboard.
    side_label = "Term → Translation" if user.prompt_side == PromptSide.TERM else "Translation → Term"
    reveal_label = "1-Tap Spoiler" if user.use_spoiler else "2-Tap Show Answer"
    text = (
        "⚙️ <b>Settings</b>\n\n"
        f"• <b>Deck:</b> {format_lang_badge(user.active_language)}\n"
        f"• <b>Prompt:</b> {side_label}\n"
        f"• <b>Reveal:</b> {reveal_label}"
    )
    lang_row = [
        InlineKeyboardButton(
            f"{'✓ ' if user.active_language == lang else ''}{LANGUAGE_META[lang][0]} {LANGUAGE_META[lang][1]}",
            callback_data=f"st:lg:{lang.value}",
        )
        for lang in (Language.ENGLISH, Language.FINNISH, Language.CZECH)
    ]
    next_side = PromptSide.TRANSLATION if user.prompt_side == PromptSide.TERM else PromptSide.TERM
    next_spoiler = "0" if user.use_spoiler else "1"
    markup = InlineKeyboardMarkup([
        lang_row,
        [InlineKeyboardButton(f"🔄 Flip Prompt ({side_label})", callback_data=f"st:ps:{next_side.value}")],
        [InlineKeyboardButton(f"👁 Mode: {reveal_label}", callback_data=f"st:sp:{next_spoiler}")],
        [InlineKeyboardButton("▶️ Train Now", callback_data="tr:new")],
    ])
    return text, markup


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Handle /start and /help commands.
    if not await check_user_access(update, context): return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")
    logger.info(f"/start received from user {user.user_id}")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("▶️ Train Now", callback_data="tr:new"),
        InlineKeyboardButton("⚙️ Settings", callback_data="st:open"),
    ]])
    await update.message.reply_text(HELP_TEXT, parse_mode="HTML", reply_markup=markup)


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Handle /settings command.
    if not await check_user_access(update, context): return
    user = get_user(update.effective_user.id)
    if not user: raise ValueError(f"Authorized user {update.effective_user.id} missing in database")
    text, markup = _render_settings(user)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def handle_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Stateless callback handler for st:* settings toggles.
    query = update.callback_query
    if not await check_user_access(update, context):
        await query.answer()
        return
    user_id = update.effective_user.id
    parts = query.data.split(":")
    action = parts[1]

    if action == "open":
        user = get_user(user_id)
    elif action == "lg":
        user = update_user_settings(user_id, active_language=Language(parts[2]))
    elif action == "ps":
        user = update_user_settings(user_id, prompt_side=PromptSide(parts[2]))
    elif action == "sp":
        user = update_user_settings(user_id, use_spoiler=(parts[2] == "1"))
    else:
        await query.answer("Unknown setting.", show_alert=True)
        return

    await query.answer()
    text, markup = _render_settings(user)
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except BadRequest as e:
        if "Message is not modified" not in str(e): raise


async def switch_language_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, language: Language, check_user_access: Callable) -> None:
    # Handle /en, /fi, /cs 1-tap deck switcher commands and immediately show next card.
    if not await check_user_access(update, context): return
    user = update_user_settings(update.effective_user.id, active_language=language)
    logger.info(f"User {user.user_id} switched deck to {language.value}")
    await show_next_card(update, user)


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, check_user_access: Callable) -> None:
    # Handle /stats command displaying deck distribution and recent review telemetry.
    if not await check_user_access(update, context): return
    user_id = update.effective_user.id
    stats = get_user_stats(user_id)
    lines = ["📊 <b>Study Stats</b>\n", "<b>Decks:</b>"]
    for lang in (Language.ENGLISH, Language.FINNISH, Language.CZECH):
        b = stats["by_lang"][lang]
        badge = format_lang_badge(lang)
        arch_part = f", {b['archived']} archived" if b["archived"] else ""
        lines.append(f"• {badge}: <b>{b['active']}</b> active ({b['due']} due, {b['mastered']} mastered{arch_part})")

    ret_str = f"{stats['retention_7d']:.1f}%" if stats["retention_7d"] is not None else "—"
    spd_str = f"{stats['avg_speed_s']:.1f}s" if stats["avg_speed_s"] is not None else "—"
    lines.extend([
        "",
        "<b>Reviews:</b>",
        f"• Today: <b>{stats['today_reviews']}</b>",
        f"• Last 7d: <b>{stats['reviews_7d']}</b> (retention: <b>{ret_str}</b>, avg speed: <b>{spd_str}</b>)",
        f"• All-time logged: <b>{stats['total_reviews']}</b>",
    ])
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Train Now", callback_data="tr:new")]])
    await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=markup)
