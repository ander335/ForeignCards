---
name: review-stats
description: Aggregate flashcard review statistics, review duration distributions, and hardest cards from ForeignCards review history. Use when the user asks for review stats, hardest cards, recall speed, or duration distributions.
---

# Review Statistics

Query `card_reviews` joined with `cards` using `.venv\Scripts\python.exe` and present summary metrics, hardest cards, and duration distributions.

## 1. Data Source
- Use `FOREIGN_CARDS_DB_URL` via SQLAlchemy if set; otherwise read the newest `backups/foreign_cards_snapshot_*.db` (if missing or stale, refresh with `.\backup_db.bat --sqlite` or notify the user).
- Handle both `cards.translations` (current JSON/JSONB array) and `cards.translation` (older SQLite snapshots).

## 2. Aggregation Scope
- Convert UTC `reviewed_at` to the user's local timezone before filtering by date/period; group consecutive reviews separated by `> 2 min` into sessions.
- Treat `duration_ms IS NULL` as `>30s` idle/AFK (per `MAX_ACTIVE_DURATION_MS = 30_000` in `src/services/scheduler.py`); compute speed percentiles only on non-null `duration_ms` while reporting the idle count separately.

## 3. Output
- **Summary**: total reviews, unique cards, `remember`/`forgot` split, first-try pass count vs `2+` forgets, and cards ending the period on `forgot`.
- **Duration stats & distribution**: total active time, idle count, min/median/mean/p90/max (overall and by `remember` vs `forgot`), plus `2s` buckets (`0–30s` + `>30s`) rendered as an inline `generative_ui` chart when a visual distribution is requested.
- **Hardest cards**: rank by `forgot` count in the period, then total active duration and `ease_factor`, including each card's `F(...) -> R(...)` sequence; note slowest single-forget and slowest first-try `remember` cards.
