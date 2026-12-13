# ForeignCards
- These instructions apply to Codex, Claude Code, GitHub Copilot, and any other coding agent working in this repository.
- The bot cannot be run locally for testing. It is designed to be run only in cloud. Any verification should be performed by user manually.

## Repository Skills
- Before starting a task, inspect the repo-local `skills/` folder for a skill that matches the user's request.
- Also inspect the common skills folder at `..\Common\AI\skills`. Use a common skill when it matches the user's request and no more specific repo-local skill applies.

## Available Common Skills
- Common skills are stored one repo level above this repository in `..\Common\AI\skills`.

## Coding Guidelines
- **Mandatory Pre-requisite**: Before conducting any code changes, the agent must always read `CODING_GUIDELINES.md`. All code modifications must strictly adhere to these guidelines.

## Writing code
- When writing new code, add detailed logging using the `logger` object from `core.logger_config`.
- Writing code, make sure there is no similar logic, functions or blocks. If there is any, try to generalize it and use in both places.
- Keep function docstrings concise: use single-line comments only, no multi-line docstrings with Args/Returns sections.
- Do not test bot functionality by writing simple scripts. Deploy it to cloud right away instead.
- Important! Do not create any diagrams, not README files, not documentation, unless explicitly instructed to do so (except keeping `docs/scheduler.md` updated as specified below). This only consumes time and LLM tokens without adding value.

## Scheduler Documentation
- Read `docs/scheduler.md` before modifying SRS math, constants, card selection/cadence queries, review/undo handling, or training-loop rating behavior.
- Always update `docs/scheduler.md` in the same change using `WHEN ... THEN ...` rules whenever scheduler behavior changes.

## Unit Testing
- Cover pure and isolated logic (e.g., SRS scheduling, card parsing, legacy SQLite import, validation) with `pytest` unit tests in `tests/` (run via `.venv\Scripts\pytest.exe`).
- When fixing a bug in such logic, add regression tests covering the exact failing input, related edge cases (escaping, encoding, boundary lengths), and unrecoverable invalid inputs.

## Markdown & Documentation Style
- **Concise & Direct**: Keep sentences short and precise.
- **No Redundancy**: State each point once. Do not repeat the same concept from multiple angles or use filler adjectives.

## Version Control
- **No Unrequested Commits**: Never create git commits without an explicit instruction from the user.
- **No Binary Files**: Strictly forbid committing binary files (e.g., images, PDFs, compiled binaries, databases) to the repository.

## Database (Neon PostgreSQL)
- The application uses Neon Serverless PostgreSQL (`eu-central-1` Frankfurt).
- Required environment variable: `FOREIGN_CARDS_DB_URL` (format: `postgresql://<user>:<password>@<endpoint>-pooler.eu-central-1.aws.neon.tech/neondb?sslmode=require`).
- Schema tables (`users`, `cards`, `card_reviews`) are created automatically via SQLAlchemy on startup.
