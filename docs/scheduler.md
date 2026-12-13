# Scheduler Requirements

## Motivation
This document is the single source of truth for user-defined scheduler requirements accumulated through development and troubleshooting. Code alone cannot preserve these requirements: when reworking or refactoring scheduling logic, older behaviors and edge-case fixes are easily lost or forgotten. Keeping every rule here preserves expected behavior across rewrites.

Every behavioral rule below uses a `WHEN ... THEN ...` construction. AI agents and developers must keep this file updated whenever scheduler behavior changes.

## Card Lifecycle & Defaults
- **WHEN** new cards are added (single or multi-card paste), **THEN** initialize each with `streak = 0`, `interval_days = 0.0`, `ease_factor = 2.5`, `due_at = now` (UTC), `last_reviewed_at = None`, and `is_archived = False`, flushing sequentially so pasted cards receive consecutive IDs for ID-locality.
- **WHEN** a card's content fields (`term`, `translations`, `context`, `transcription`, `example`) are edited, **THEN** preserve its scheduling state and review history unchanged.
- **WHEN** a card is archived or unarchived, **THEN** toggle `is_archived` (hiding archived cards from study selection) while preserving its scheduling state and review history.
- **WHEN** grading or advancing in training, **THEN** only `REMEMBER` and `FORGOT` ratings are permitted (ungraded `Skip` is removed; unsupported ratings such as legacy `SKIP` raise `ValueError`).

## Grading & SRS Intervals
- **WHEN** a user grades a card `FORGOT`, **THEN** reset `streak = 0` and `interval_days = 0.0`, decrease `ease_factor` by `0.20` (floor `1.3`), and schedule `due_at = now + 3 minutes` for short-term relearning.
- **WHEN** a user grades `REMEMBER` (normal or instant) on a card with `prev_interval > 0` before half its interval has elapsed (`elapsed_days < 0.5 * prev_interval`), **THEN** apply the anti-cramming guard: keep `streak` and `ease_factor` unchanged and scale the interval to `min(365.0, round(prev_interval * (1 + (prev_ease - 1) * (elapsed_days / prev_interval)), 1))`.
- **WHEN** a user taps front-face instant `✅ Next` (`instant=True`, without revealing the answer) on a card with `streak == 0` that was not forgotten within the last 24 hours (`elapsed_days is None` or `elapsed_days >= 1.0`), **THEN** skip `streak = 1` and jump directly to `streak = 2`, setting `interval_days = min(365.0, round(max(3.0, elapsed_days) * prev_ease, 1))` (`3.0` base when unseen, e.g., `7.5d` at `2.5` ease) and increasing `ease_factor` by `+0.08` (cap `3.0`).
- **WHEN** a user taps front-face instant `✅ Next` (`instant=True`) on a card with `streak == 0` that was forgotten less than 24 hours ago (`elapsed_days < 1.0`), **THEN** apply the post-lapse guard: do not jump to `streak = 2`, advance instead to `streak = 1` with `interval_days = 3.0`, and increase `ease_factor` by `+0.08` (cap `3.0`).
- **WHEN** a user grades post-reveal `✅ Remember` (`instant=False`) from `streak == 0`, **THEN** set `streak = 1`, set `interval_days = min(365.0, max(3.0, round(elapsed_days * 0.5, 1)))` (`3.0d` when unseen or recently lapsed; scaled modestly if forgotten long ago), and increase `ease_factor` by `+0.05` (cap `3.0`).
- **WHEN** a `REMEMBER` grade outside the anti-cramming guard results in `new_streak >= 2`, **THEN** compute `effective_base = max(3.0, prev_interval, elapsed_days)` (omitting `elapsed_days` when unseen), set `interval_days = min(365.0, round(effective_base * prev_ease * mult, 1))` (`mult = 1.25` for `instant=True`, `1.0` for `instant=False`), and increase `ease_factor` by `+0.08` (instant) or `+0.05` (normal), capped at `3.0`.
- **WHEN** any `REMEMBER` outcome is computed, **THEN** cap `interval_days` at `365.0` days and set `due_at = now + timedelta(days=new_interval_days)`.
- **WHEN** training in 1-tap spoiler mode, **THEN** grade cards with `instant=False` (`Remember` / `Forgot`) without exposing the front-face instant `Next` shortcut.

## Card Selection, Cadence & Endless Loop
- **WHEN** selecting the next card after grading or archiving a card, **THEN** exclude `exclude_card_id` if other active cards exist in the deck; if only 1 active card exists, fall back to re-showing it.
- **WHEN** one or more due cards (`due_at <= now`) are in relearning (`interval_days == 0.0` and `last_reviewed_at is not None`), **THEN** preempt all other pools and cadence rules and pick the earliest relearning card by `(due_at, id)`.
- **WHEN** no expired relearning card is due and due cards exist, **THEN** partition remaining due cards into `recent_pool` (`last_reviewed_at >= now - 30 days` and `streak <= 1`) and `old_pool` (never-reviewed, `streak >= 2`, or `last_reviewed_at` older than `30` days).
- **WHEN** choosing between `recent_pool` and `old_pool`, **THEN** follow a persistent `3:1` cadence using the deck's total non-`SKIP` review count (`prefer_old = (deck_review_count % 4) == 0`, picking 1 old-deck card per 3 recent-active cards), falling back to the other pool if the chosen pool is empty.
- **WHEN** picking from `recent_pool`, **THEN** select the card with minimum `(due_at, staleness_ts, id)` without ID-locality (where `staleness_ts = last_reviewed_at or created_at`).
- **WHEN** picking from `old_pool`, **THEN** restrict candidates to the stalest UTC calendar date (`min(staleness_ts.date())`), sort by `(staleness_ts, due_at, id)`, and apply ID-locality within radius `15` of `last_card_id` (minimum `abs(id - last_card_id)`, tie-breaking forward `id > last_card_id`, then smaller `id`).
- **WHEN** no due cards exist, **THEN** continue seamlessly as an endless loop without due-queue counters or "studying ahead" banners by taking the `10` soonest upcoming cards ordered by `(due_at, staleness_ts, id)` and applying ID-locality within radius `15`.
- **WHEN** querying candidates from the database, **THEN** fetch expired relearning (`limit=5`), recent-active due (`limit=30`), stalest due (`limit=30`), and upcoming ahead cards (`limit=min(limit, 11)` so `10` remain after excluding the current card) together with each card's `FORGOT` count in a single SQL `UNION` query.

## Guards, Telemetry & Undo
- **WHEN** a rating button tap arrives with `card.last_reviewed_at >= shown_at`, **THEN** ignore it as a duplicate tap without modifying SRS state, review history, or the cadence cache.
- **WHEN** computing review duration from `shown_at` to `now`, **THEN** record `duration_ms` only when `0 <= raw_ms <= 30_000` (30s); otherwise store `None`.
- **WHEN** the user taps `↩️ Back` to undo the previous review, **THEN** delete that `CardReview`, restore `streak`, `interval_days`, and `ease_factor` to `prev_*`, restore `last_reviewed_at` to the latest remaining non-`SKIP` review (or `None`), set `due_at = prior_review.reviewed_at + prev_interval_days` (or `now` if `prev_interval_days == 0` or no prior review exists), decrement the deck review-count cache, and re-display that card.
- **WHEN** reviews are recorded, undone, or cards are deleted, **THEN** keep the in-memory per-deck review-count cache synchronized (increment on non-`SKIP` review without double-counting on cold cache, decrement on undo, evict affected decks on card deletion, unchanged on duplicate tap) so the `3:1` cadence never drifts.
- **WHEN** grading a card in training, **THEN** persist the review and fetch the next card (with its forget count) atomically in a single DB transaction while preserving all scheduling rules.

## Training UI Signals Tied to Scheduler
- **WHEN** rendering grading buttons, **THEN** omit pre-grade interval previews on `✅ Remember` and show the scheduled interval only in the post-grade toast (`✅ Next in <interval>` or `⚠️ Relearn in 3m`).
- **WHEN** rendering the negative grading button, **THEN** display `⚠️ Don't remember` if `last_reviewed_at` was `< 24` hours ago and `⚠️ Forgot` if never reviewed or `>= 24` hours ago, while submitting `FORGOT` for both.
- **WHEN** rendering the training card header, **THEN** display `{lang_badge} • {recency} • ↻ {reset_count}` (plus `• 📦 Archived` if archived) with no due-queue counter or card `#id`, where `reset_count` is lifetime `FORGOT` count and `recency` is `"new"` or floored single-unit elapsed time (`<N>s ago`, `<N>m ago`, `<N>h ago`, `<N>d ago`, negative skew clamped to `0s ago`).
