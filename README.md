# Audiobookshelf Metadata AI

This script helps clean up Audiobookshelf audiobook metadata with OpenAI.

It can analyze audiobook metadata, existing covers, known series in the library, and optional web search results to suggest:

* Series assignment
* Series / episode number
* Author
* Publication year
* Missing cover image

The script is intentionally conservative. It does not create arbitrary new series names. Series assignments are only made against series that already exist in the Audiobookshelf library.

## Features

* Connects to the Audiobookshelf API
* Loads all audiobook items from one or more libraries
* Skips audiobooks that already have a series assigned
* Collects existing series names from the library
* Uses OpenAI to decide whether an audiobook belongs to an existing series
* Extracts episode / volume number from metadata, path, description, cover, or web search
* Optionally fills missing author and publication year
* Optionally searches for missing cover images
* Shows only relevant proposed updates
* Requires interactive `y/n` confirmation before writing changes, unless `--yes` is used
* Runs in dry-run mode by default

## Installation

```bash
pip install openai requests rich
```

## Required Environment Variables

```bash
export ABS_URL="https://your-audiobookshelf.example.com"
export ABS_TOKEN="your_audiobookshelf_api_token"
export OPENAI_API_KEY="sk-..."
```

Optional:

```bash
export OPENAI_MODEL="gpt-5.5"
export MIN_SERIES_CONFIDENCE="0.85"
export MIN_METADATA_CONFIDENCE="0.82"
export MIN_COVER_CONFIDENCE="0.90"
export SLEEP_SECONDS="0.2"
```

## Basic Usage

Run a safe dry-run:

```bash
python abs_metadata_ai.py
```

Dry-run with missing cover search enabled:

```bash
python abs_metadata_ai.py --fetch-missing-covers
```

Limit the first test run to a few items:

```bash
python abs_metadata_ai.py --fetch-missing-covers --max-items 5
```

Process only one Audiobookshelf library:

```bash
python abs_metadata_ai.py --library-id your_library_id
```

## Applying Changes

By default, the script does not write anything to Audiobookshelf.

To enable writing, use:

```bash
python abs_metadata_ai.py --apply
```

With `--apply`, every relevant proposed update is shown before it is written. The script asks:

```text
Diese relevanten Änderungen übernehmen? [y/n/q]
```

Options:

* `y`: apply the proposed changes for this audiobook
* `n`: skip this audiobook
* `q`: abort the script

## Automatic Mode

To apply all relevant confident updates without confirmation:

```bash
python abs_metadata_ai.py --apply --yes
```

Use this carefully. For metadata and cover updates, interactive review is usually safer.

## Missing Cover Search

To let the script search for missing cover images:

```bash
python abs_metadata_ai.py --fetch-missing-covers
```

To search and write confirmed cover updates:

```bash
python abs_metadata_ai.py --fetch-missing-covers --apply
```

The script only proposes a cover update if:

* The audiobook currently has no cover
* OpenAI finds a likely matching image URL
* The confidence is high enough
* The URL looks technically valid
* The URL can be validated as an image

## Metadata Overwrite Behavior

By default, author and publication year are only filled if the existing fields are empty.

To allow overwriting existing author and publication year:

```bash
python abs_metadata_ai.py --overwrite-metadata --apply
```

This should be used with care.

## Confidence Thresholds

The script uses separate confidence thresholds for different update types.

```bash
python abs_metadata_ai.py \
  --min-series-confidence 0.88 \
  --min-metadata-confidence 0.85 \
  --min-cover-confidence 0.92
```

Recommended defaults:

| Field    | Default | Notes                                                       |
| -------- | ------: | ----------------------------------------------------------- |
| Series   |  `0.85` | Should be strict enough to avoid wrong series assignments   |
| Metadata |  `0.82` | Used for author and publication year                        |
| Cover    |  `0.90` | Should be high because wrong covers are visually disruptive |

## Relevant Update Logic

The script only asks for confirmation if at least one real update is possible.

A proposed update is considered relevant when:

* The audiobook has no series yet and OpenAI matched it to an existing known series
* The author is missing, or overwrite mode is enabled
* The publication year is missing, or overwrite mode is enabled
* The cover is missing and a validated cover URL was found

If no relevant update is found, the item is skipped automatically.

## Safety Rules

The script follows these rules:

* It does not assign a series if the audiobook already has one.
* It only assigns existing Audiobookshelf series.
* It does not invent new series names.
* It does not update low-confidence suggestions.
* It does not write anything without `--apply`.
* It asks for confirmation before each relevant update unless `--yes` is used.
* It validates remote cover URLs before proposing them.

## Example Workflow

Recommended first run:

```bash
python abs_metadata_ai.py --fetch-missing-covers --max-items 5
```

Review the proposed changes.

Then run a full dry-run:

```bash
python abs_metadata_ai.py --fetch-missing-covers
```

If the results look good, apply interactively:

```bash
python abs_metadata_ai.py --fetch-missing-covers --apply
```

## Troubleshooting

### `ABS_URL fehlt`

The `ABS_URL` environment variable is missing.

```bash
export ABS_URL="https://your-audiobookshelf.example.com"
```

### `ABS_TOKEN fehlt`

The Audiobookshelf token is missing.

```bash
export ABS_TOKEN="your_token"
```

### `OPENAI_API_KEY fehlt`

The OpenAI API key is missing.

```bash
export OPENAI_API_KEY="sk-..."
```

### No series are detected

The script can only assign audiobooks to series that already exist in the same Audiobookshelf library. Create or assign at least one correct series manually first.

### Covers are not updated

Check that:

* `--fetch-missing-covers` is enabled
* The item currently has no cover
* The cover confidence is above the configured threshold
* The remote image URL is reachable from the machine running the script
* The script is running with `--apply`

## Important Notes

This tool modifies Audiobookshelf metadata. Always start with dry-run mode and test on a small number of items first.

For best results, keep existing Audiobookshelf metadata reasonably clean. Good titles, authors, paths, and existing series names improve the quality of AI decisions.
