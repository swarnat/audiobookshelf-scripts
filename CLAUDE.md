# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

A small **collection of Python CLIs** to support Audiobookshelf housekeeping. They share one
HTTP/metadata core in **`absclient.py`** (`AudiobookshelfClient`, `build_safe_book_metadata_payload`,
`parse_bool`/`parse_optional_int`, `extract_collection_item_ids`, `metadata_of`, `item_label`).

- **`run.py`** — uses an OpenAI model to clean up metadata: assigning books to **existing** series,
  filling missing series/episode numbers, author, publication year, narrator/speaker, and optionally
  fetching missing cover images via web search.
- **`clear_metadata.py`** — interactively **bulk-clears one metadata field** across many items.
  Pick a field (arrow keys via `questionary`) → see all values grouped with per-value record counts
  → pick a value → confirm → clear it. Primary use case: series names mistakenly stored in `author`.

> Note: the README calls the AI script `abs_metadata_ai.py`, but the actual entry point is `run.py`.

## Commands

```bash
# Install dependencies (no requirements.txt — these are the imports used)
pip install openai requests rich python-dotenv questionary

# --- run.py (AI metadata cleanup) ---
# Safe dry-run (default; writes nothing). Reads config from .env
python run.py
# Dry-run including missing-cover web search, limited to 5 items for testing
python run.py --fetch-missing-covers --max-items 5
# Apply changes interactively (y/n/q prompt per item) / without prompting
python run.py --apply
python run.py --apply --yes
# Scope to one library or one collection
python run.py --library-id <id>
python run.py --collection-id <id>

# --- clear_metadata.py (bulk field clearing) ---
# Writes by DEFAULT (inverse of run.py). Per-value confirmation unless --yes.
python clear_metadata.py
# Safe test run (writes nothing)
python clear_metadata.py --dry-run
# No per-value prompt (ignored under --dry-run); scope/limit like run.py
python clear_metadata.py --yes --library-id <id> --max-items 50
```

There are no tests, linters, or build steps configured.

## Configuration

Config is resolved in `parse_args()` with precedence: **CLI flag > env var > hardcoded default**.
Copy `.env.dist` to `.env` (gitignored). Required: `ABS_URL`, `ABS_TOKEN`, `OPENAI_API_KEY`.
Optional: `OPENAI_MODEL` (default `gpt-5.5`), the `MIN_*_CONFIDENCE` thresholds,
`FETCH_MISSING_COVERS`, `OVERWRITE_METADATA`, `SLEEP_SECONDS`, `LIBRARY_ID`, `COLLECTION_ID`,
`MAX_ITEMS`. All runtime state lives in the frozen `Config` dataclass.

## Architecture

Shared code lives in **`absclient.py`** and is imported by both scripts — keep the HTTP/metadata
plumbing there, not duplicated. `run.py`'s `parse_args()`/`main()` and all OpenAI logic stay in
`run.py`; `clear_metadata.py` is self-contained apart from the `absclient` import.

### `clear_metadata.py` flow

`main()` → `select_field()` (questionary) → `run_field()` loops: `load_items()` (book libraries,
optional library/collection/max-items scoping) → `aggregate_values()` groups values by count →
`select_value()` (questionary, with "other field"/"quit" entries) → confirm → `apply_clear()` →
reload. Important data-shape note: `/api/libraries/{id}/items` returns author/narrator/series as
**comma-joined name strings** (`authorName`/`narratorName`/`seriesName`), not arrays — `FieldSpec.read_key`
captures this. **Clear semantics:** list-like fields (`authors`/`narrators`/`genres`/`tags`) remove
*only the selected value*, preserving co-values; scalars are emptied; `series` is cleared wholesale
(name + sequence). Writes reuse `build_safe_book_metadata_payload()` so other fields are never wiped.

### `run.py` flow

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
- **Dry-run is the default** *in `run.py`*. Nothing is written unless `--apply` is passed.
  `clear_metadata.py` **inverts this** (writes by default, `--dry-run` for a test run), so its
  mandatory per-value confirmation prompt is the real guard there — never make it skippable except
  via the explicit `--yes` flag.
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
