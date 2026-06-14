# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Single-file Python CLI (`run.py`) that uses an OpenAI model to clean up Audiobookshelf
audiobook metadata: assigning books to **existing** series, filling missing series/episode
numbers, author, publication year, narrator/speaker, and optionally fetching missing cover
images via web search.

> Note: the README calls the script `abs_metadata_ai.py`, but the actual entry point is `run.py`.

## Commands

```bash
# Install dependencies (no requirements.txt — these are the imports used)
pip install openai requests rich python-dotenv

# Safe dry-run (default; writes nothing). Reads config from .env
python run.py

# Dry-run including missing-cover web search, limited to 5 items for testing
python run.py --fetch-missing-covers --max-items 5

# Apply changes interactively (y/n/q prompt per item)
python run.py --apply

# Apply all confident updates without prompting
python run.py --apply --yes

# Scope to one library or one collection
python run.py --library-id <id>
python run.py --collection-id <id>
```

There are no tests, linters, or build steps configured.

## Configuration

Config is resolved in `parse_args()` with precedence: **CLI flag > env var > hardcoded default**.
Copy `.env.dist` to `.env` (gitignored). Required: `ABS_URL`, `ABS_TOKEN`, `OPENAI_API_KEY`.
Optional: `OPENAI_MODEL` (default `gpt-5.5`), the `MIN_*_CONFIDENCE` thresholds,
`FETCH_MISSING_COVERS`, `OVERWRITE_METADATA`, `SLEEP_SECONDS`, `LIBRARY_ID`, `COLLECTION_ID`,
`MAX_ITEMS`. All runtime state lives in the frozen `Config` dataclass.

## Architecture

The flow in `main()`: load libraries (only `mediaType == "book"`) → for each, fetch items and
optionally filter to a collection → `collect_existing_series()` builds the candidate series list →
pre-filter to `candidates` that actually need work → per item, call `decide_with_chatgpt()` →
`compute_possible_updates()` gates the decision against confidence thresholds → confirm → write.

Two main collaborators:

- **`AudiobookshelfClient`** — wraps the ABS REST API (`/api/libraries`, `/api/items/{id}/media`
  for metadata PATCH, `/api/items/{id}/cover` for cover GET/POST). All writes go through
  `update_item_metadata()` and `upload_cover_from_url()`.
- **`decide_with_chatgpt()`** — calls the OpenAI **Responses API** (`responses.create`) with the
  `web_search` tool enabled and a **strict JSON schema** (`create_schema()`) forcing structured
  output. The cover image, when present, is passed inline as a base64 data URL. The prompt
  (`create_decision_prompt()`) is written in German.

### Key safety invariants (preserve these when editing)

- **Conservative by design.** Series are only ever assigned from `candidate_series` (existing
  library series). `decide_with_chatgpt()` post-validates: if the model proposes a series not in
  the candidate list, it forces `match=False`. Never weaken this — no inventing new series.
- **Dry-run is the default.** Nothing is written unless `--apply` is passed.
- **Gating is centralized** in `compute_possible_updates()`: each field (series/author/year/
  speaker/cover) has its own confidence threshold and its own "don't overwrite existing unless
  `--overwrite-metadata`" rule. A book that already has a series will only ever get a *missing
  sequence* added to that *same* series (matched via `normalize_series_name()`), never a different one.
- **Metadata writes are non-destructive.** `build_safe_book_metadata_payload()` copies the
  existing metadata into the PATCH payload so a partial update doesn't wipe other fields.
- **Cover URLs are double-validated** before writing: `is_probably_valid_cover_url()` (scheme/host/
  blocklist) then `check_remote_image_url()` (HEAD-like fetch checking content-type, size, and magic bytes).

The whole script is German-facing (console output, prompts, and the LLM instructions). Match that
language for any user-visible strings.
