# Main Telegram bot entrypoint: signals, admin auth gate, handler routing, and Cloud Run webhook/polling startup.

import os
import signal
import sys
from typing import Optional
import requests

sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot.cards_manage import find_cmd, handle_card_manage_callback, handle_edit_callback, handle_text_message
from bot.menu import handle_settings_callback, settings_cmd, start_cmd, stats_cmd, switch_language_cmd
from bot.train import handle_train_callback, train_cmd
from core.auth_data import BOT_TOKEN, TELEGRAM_ADMIN_ID
from core.logger_config import logger
from core.security_utils import MAX_USERS, InputValidator, SecurityException, rate_limiter
from db.db import (
    create_user_if_missing,
    get_user,
    get_user_count,
    init_db,
    set_user_approval_requested,
    set_user_authorized,
)
from db.models import Language, User

USE_WEBHOOK = os.getenv("USE_WEBHOOK", "false").lower() == "true"
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")
PORT = int(os.getenv("PORT", "8080"))


async def _reply_access_notice(update: Update, text: str) -> None:
    # Deliver an access/rate-limit notice cleanly for both message and callback updates.
    if update.callback_query:
        await update.callback_query.answer(text, show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(text)


async def _send_admin_approval_request(context: ContextTypes.DEFAULT_TYPE, user, user_id: int, is_resend: bool = False) -> None:
    # Send an inline Approve/Reject notification to TELEGRAM_ADMIN_ID for an unauthorized user.
    try:
        buttons = [[
            InlineKeyboardButton("✅ Approve", callback_data=f"auth_approve_{user_id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"auth_reject_{user_id}"),
        ]]
        header = "🔐 Access request (re-sent):" if is_resend else "🔐 New access request:"
        footer = "" if is_resend else "\n\nApprove this user to allow them to use ForeignCards Bot."
        admin_msg = (
            f"{header}\n"
            f"User: {InputValidator.sanitize_text(user.full_name)} (ID: {user_id})\n"
            f"Username: @{user.username or 'N/A'}{footer}"
        )
        await context.bot.send_message(chat_id=TELEGRAM_ADMIN_ID, text=admin_msg, reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as e:
        logger.error(f"Failed to send approval request: {e}", exc_info=True)


async def check_user_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[User]:
    # DB-backed (cached) access control with 120 req/min sliding-window rate limiter; returns authorized User or None.
    user = update.effective_user
    if not user: return None
    try:
        user_id = InputValidator.validate_user_id(user.id)
    except SecurityException:
        logger.error(f"Invalid user ID from Telegram: {user.id}")
        await _reply_access_notice(update, "Authentication error. Please try again.")
        return None

    if not rate_limiter.is_allowed(user_id):
        remaining = rate_limiter.get_remaining_time(user_id)
        logger.warning(f"Rate limit exceeded for user {user.full_name} (ID: {user_id})")
        await _reply_access_notice(update, f"Too many requests. Please wait {remaining}s.")
        return None

    if user_id == TELEGRAM_ADMIN_ID:
        return create_user_if_missing(user_id, user.full_name, is_authorized=True, approval_requested=False)

    db_user = get_user(user_id)
    if db_user and db_user.is_authorized: return db_user

    if not db_user:
        if get_user_count() >= MAX_USERS:
            logger.warning(f"Max users limit ({MAX_USERS}) reached, rejecting new user {user_id}")
            await _reply_access_notice(update, "Sorry, the bot has reached its user limit.")
            return None
        logger.warning(f"Unauthorized access attempt from {user.full_name} (ID: {user_id}) - requesting approval")
        create_user_if_missing(user_id, user.full_name, is_authorized=False, approval_requested=True)
        await _send_admin_approval_request(context, user, user_id, is_resend=False)
        await _reply_access_notice(update, "Your access request has been sent to the admin. You'll be notified once approved.")
        return None

    if not db_user.approval_requested:
        set_user_approval_requested(user_id, True)
        await _send_admin_approval_request(context, user, user_id, is_resend=True)
    await _reply_access_notice(update, "Your access is pending admin approval. Please wait.")
    return None


async def handle_user_auth_decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Admin-only handler to approve or reject pending user access requests.
    query = update.callback_query
    await query.answer()
    if update.effective_user.id != TELEGRAM_ADMIN_ID:
        logger.warning(f"Non-admin user attempted auth action: {update.effective_user.id}")
        await query.edit_message_text("Only the admin can manage access requests.")
        return

    parts = query.data.split("_")
    if len(parts) != 3:
        await query.edit_message_text("Invalid action.")
        return
    _, action, target_id_str = parts
    target_user_id = int(target_id_str)
    target_user = get_user(target_user_id)
    target_name = target_user.name if target_user else str(target_user_id)

    if action == "approve":
        set_user_authorized(target_user_id, True)
        set_user_approval_requested(target_user_id, False)
        await query.edit_message_text(f"✅ Approved access for {target_name} (ID: {target_user_id}).")
        try:
            await context.bot.send_message(chat_id=target_user_id, text="✅ Your access to ForeignCards Bot has been approved. Send /start to begin.")
        except Exception as e:
            logger.warning(f"Failed to notify approved user {target_user_id}: {e}")
    elif action == "reject":
        set_user_authorized(target_user_id, False)
        set_user_approval_requested(target_user_id, False)
        await query.edit_message_text(f"❌ Rejected access for {target_name} (ID: {target_user_id}).")
        try:
            await context.bot.send_message(chat_id=target_user_id, text="❌ Your access request was rejected by the admin.")
        except Exception as e:
            logger.warning(f"Failed to notify rejected user {target_user_id}: {e}")
    else:
        await query.edit_message_text("Unknown action.")


def get_cloud_run_service_url() -> str:
    # Discover Cloud Run HTTPS URL via GCE metadata service, K_SERVICE, or WEBHOOK_URL env var.
    headers = {"Metadata-Flavor": "Google"}
    try:
        zone_resp = requests.get("http://metadata.google.internal/computeMetadata/v1/instance/zone", headers=headers, timeout=5)
        num_resp = requests.get("http://metadata.google.internal/computeMetadata/v1/project/numeric-project-id", headers=headers, timeout=5)
        if zone_resp.status_code == 200 and num_resp.status_code == 200:
            region = zone_resp.text.strip().split("/")[-1].rsplit("-", 1)[0]
            service_name = os.getenv("K_SERVICE", "foreign-cards-bot")
            url = f"https://{service_name}-{num_resp.text.strip()}.{region}.run.app"
            logger.info(f"Constructed Cloud Run service URL: {url}")
            return url
    except Exception as e:
        logger.debug(f"Could not resolve Cloud Run URL from metadata: {e}")

    k_service = os.getenv("K_SERVICE")
    if k_service:
        url = f"https://{k_service}-638029577033.europe-west3.run.app"
        logger.info(f"Using Cloud Run URL from K_SERVICE: {url}")
        return url

    if WEBHOOK_URL:
        url = WEBHOOK_URL.replace("http://", "https://", 1) if WEBHOOK_URL.startswith("http://") else WEBHOOK_URL
        logger.info(f"Using webhook URL from WEBHOOK_URL env: {url}")
        return url

    raise RuntimeError("Unable to determine Cloud Run webhook URL (metadata, K_SERVICE, and WEBHOOK_URL all unavailable)")


async def _post_init(app: Application) -> None:
    # Register Telegram command menu entries once on startup.
    try:
        await app.bot.set_my_commands([
            BotCommand("train", "Start flashcard training loop"),
            BotCommand("en", "Switch to English & train"),
            BotCommand("fi", "Switch to Finnish & train"),
            BotCommand("cs", "Switch to Czech & train"),
            BotCommand("find", "Search cards by term, translation, or context"),
            BotCommand("settings", "Deck, prompt side & spoiler mode"),
            BotCommand("stats", "Deck breakdown & review stats"),
            BotCommand("help", "How to add and study cards"),
        ])
    except Exception as e:
        logger.warning(f"Failed to register Telegram bot commands: {e}")


def graceful_shutdown_handler(signum, frame) -> None:
    # Log shutdown signal and exit cleanly.
    logger.info(f"Received signal {signum}. Shutting down gracefully...")
    sys.exit(0)


def main() -> None:
    # Initialize database schema, register handlers, and launch webhook or polling server.
    signal.signal(signal.SIGTERM, graceful_shutdown_handler)
    signal.signal(signal.SIGINT, graceful_shutdown_handler)
    init_db()

    app = ApplicationBuilder().token(BOT_TOKEN).http_version("2").post_init(_post_init).build()

    app.add_handler(CommandHandler(["start", "help"], lambda u, c: start_cmd(u, c, check_user_access)))
    app.add_handler(CommandHandler("train", lambda u, c: train_cmd(u, c, check_user_access)))
    app.add_handler(CommandHandler("en", lambda u, c: switch_language_cmd(u, c, Language.ENGLISH, check_user_access)))
    app.add_handler(CommandHandler("fi", lambda u, c: switch_language_cmd(u, c, Language.FINNISH, check_user_access)))
    app.add_handler(CommandHandler("cs", lambda u, c: switch_language_cmd(u, c, Language.CZECH, check_user_access)))
    app.add_handler(CommandHandler("find", lambda u, c: find_cmd(u, c, check_user_access)))
    app.add_handler(CommandHandler("settings", lambda u, c: settings_cmd(u, c, check_user_access)))
    app.add_handler(CommandHandler("stats", lambda u, c: stats_cmd(u, c, check_user_access)))

    app.add_handler(CallbackQueryHandler(lambda u, c: handle_train_callback(u, c, check_user_access), pattern=r"^tr:"))
    app.add_handler(CallbackQueryHandler(lambda u, c: handle_card_manage_callback(u, c, check_user_access), pattern=r"^cm:"))
    app.add_handler(CallbackQueryHandler(lambda u, c: handle_edit_callback(u, c, check_user_access), pattern=r"^ed:"))
    app.add_handler(CallbackQueryHandler(lambda u, c: handle_settings_callback(u, c, check_user_access), pattern=r"^st:"))
    app.add_handler(CallbackQueryHandler(handle_user_auth_decision, pattern=r"^auth_(approve|reject)_\d+$"))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, lambda u, c: handle_text_message(u, c, check_user_access)))

    if USE_WEBHOOK:
        detected_url = get_cloud_run_service_url()
        webhook_url = f"{detected_url}/{BOT_TOKEN}"
        logger.info(f"Starting ForeignCards Bot in webhook mode on port {PORT} ({detected_url})")
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=BOT_TOKEN,
            webhook_url=webhook_url,
            drop_pending_updates=False,
        )
    else:
        logger.info("Starting ForeignCards Bot in polling mode...")
        app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
