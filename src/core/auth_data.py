# Fail-fast environment configuration for Telegram bot credentials.

import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BOT_TOKEN = (os.environ.get('TELEGRAM_BOT_TOKEN') or '').strip()
if not BOT_TOKEN: raise ValueError("TELEGRAM_BOT_TOKEN environment variable is not set")

_admin_id_str = (os.environ.get('TELEGRAM_ADMIN_ID') or '').strip()
if not _admin_id_str or not _admin_id_str.isdigit(): raise ValueError("TELEGRAM_ADMIN_ID environment variable is not set or invalid")
TELEGRAM_ADMIN_ID = int(_admin_id_str)
