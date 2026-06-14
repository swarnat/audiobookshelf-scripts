#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from openai import OpenAI
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text


console = Console()


@dataclass(frozen=True)
class Config:
    abs_url: str
    abs_token: str
    openai_model: str
    apply: bool
    yes: bool
    library_id: str | None
    collection_id: str | None
    min_series_confidence: float
    min_metadata_confidence: float
    min_speaker_confidence: float
    min_cover_confidence: float
    overwrite_metadata: bool
    fetch_missing_covers: bool
    sleep_seconds: float
    max_items: int | None


class AudiobookshelfClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
        )

    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        url = f"{self.base_url}{path}"
        response = self.session.request(method, url, timeout=90, **kwargs)

        if response.status_code >= 400:
            raise RuntimeError(
                f"{method} {path} failed: HTTP {response.status_code}: {response.text[:1000]}"
            )

        return response

    def get_json(self, path: str, **params: Any) -> dict[str, Any]:
        response = self.request(
            "GET",
            path,
            params={k: v for k, v in params.items() if v is not None},
        )
        return response.json()

    def patch_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = self.request("PATCH", path, json=payload)
        return response.json()

    def get_libraries(self) -> list[dict[str, Any]]:
        data = self.get_json("/api/libraries")
        return data.get("libraries", [])

    def get_library_items(self, library_id: str) -> list[dict[str, Any]]:
        data = self.get_json(
            f"/api/libraries/{library_id}/items",
            limit=0,
            minified=0,
            collapseseries=0,
        )
        return data.get("results", [])

    def get_collection(self, collection_id: str) -> dict[str, Any]:
        return self.get_json(f"/api/collections/{collection_id}")

    def has_cover(self, item_id: str) -> bool:
        response = self.session.get(
            f"{self.base_url}/api/items/{item_id}/cover",
            params={"width": 64, "format": "jpeg"},
            timeout=30,
        )

        if response.status_code == 200 and response.content:
            return True

        if response.status_code == 404:
            return False

        if response.status_code >= 400:
            raise RuntimeError(
                f"GET /api/items/{item_id}/cover failed: "
                f"HTTP {response.status_code}: {response.text[:500]}"
            )

        return False

    def get_cover_bytes(self, item_id: str) -> bytes | None:
        response = self.session.get(
            f"{self.base_url}/api/items/{item_id}/cover",
            params={"width": 900, "format": "jpeg"},
            timeout=60,
        )

        if response.status_code == 404:
            return None

        if response.status_code >= 400:
            raise RuntimeError(
                f"GET /api/items/{item_id}/cover failed: "
                f"HTTP {response.status_code}: {response.text[:500]}"
            )

        return response.content or None

    def update_item_metadata(
        self,
        item: dict[str, Any],
        series_name: str | None,
        sequence: str | None,
        author: str | None,
        published_year: int | None,
        speaker: str | None,
        publisher: str | None,
        language: str | None,
        isbn: str | None,
        asin: str | None,
        overwrite_metadata: bool,
    ) -> dict[str, Any]:
        item_id = item["id"]
        media = item.get("media") or {}
        metadata = media.get("metadata") or {}

        payload_metadata = build_safe_book_metadata_payload(metadata)

        if series_name and sequence:
            payload_metadata["series"] = [
                {
                    "name": series_name,
                    "sequence": str(sequence),
                }
            ]

        existing_author = metadata.get("authorName") or metadata.get("authors")
        if author and (overwrite_metadata or not existing_author):
            payload_metadata["authors"] = [{"name": author}]

        existing_year = metadata.get("publishedYear") or metadata.get("publishedDate")
        if published_year and (overwrite_metadata or not existing_year):
            payload_metadata["publishedYear"] = str(published_year)

        existing_speaker = metadata.get("narratorName") or metadata.get("narrators")
        if speaker and (overwrite_metadata or not existing_speaker):
            payload_metadata["narrators"] = [
                x.strip()
                for x in str(speaker).split(",")
                if x.strip()
            ]

        if publisher and (overwrite_metadata or not metadata.get("publisher")):
            payload_metadata["publisher"] = publisher

        if language and (overwrite_metadata or not metadata.get("language")):
            payload_metadata["language"] = language

        if isbn and (overwrite_metadata or not metadata.get("isbn")):
            payload_metadata["isbn"] = isbn

        if asin and (overwrite_metadata or not metadata.get("asin")):
            payload_metadata["asin"] = asin

        payload: dict[str, Any] = {
            "metadata": payload_metadata,
        }

        if "tags" in media and isinstance(media["tags"], list):
            payload["tags"] = media["tags"]

        return self.patch_json(f"/api/items/{item_id}/media", payload)

    def upload_cover_from_url(self, item_id: str, cover_url: str) -> dict[str, Any]:
        response = self.request(
            "POST",
            f"/api/items/{item_id}/cover",
            json={"url": cover_url},
            headers={
                **self.session.headers,
                "Content-Type": "application/json",
            },
        )
        return response.json()


def parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if value is None:
        return default

    if isinstance(value, bool):
        return value

    normalized = value.strip().lower()

    if normalized in {"1", "true", "yes", "y", "on"}:
        return True

    if normalized in {"0", "false", "no", "n", "off"}:
        return False

    raise ValueError(f"Invalid boolean value: {value!r}")


def parse_optional_int(value: str | None) -> int | None:
    if value is None or value.strip() == "":
        return None
    return int(value)


def build_safe_book_metadata_payload(metadata: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}

    simple_fields = [
        "title",
        "subtitle",
        "publishedYear",
        "publishedDate",
        "publisher",
        "description",
        "isbn",
        "asin",
        "language",
        "explicit",
    ]

    for field in simple_fields:
        if field in metadata:
            payload[field] = metadata[field]

    if isinstance(metadata.get("authors"), list):
        payload["authors"] = metadata["authors"]
    elif metadata.get("authorName"):
        payload["authors"] = [{"name": metadata["authorName"]}]

    if isinstance(metadata.get("narrators"), list):
        payload["narrators"] = metadata["narrators"]
    elif metadata.get("narratorName"):
        payload["narrators"] = [
            x.strip()
            for x in str(metadata["narratorName"]).split(",")
            if x.strip()
        ]

    if isinstance(metadata.get("genres"), list):
        payload["genres"] = metadata["genres"]

    if isinstance(metadata.get("series"), list):
        payload["series"] = metadata["series"]
    elif isinstance(metadata.get("series"), dict):
        payload["series"] = [metadata["series"]]

    return payload


def metadata_of(item: dict[str, Any]) -> dict[str, Any]:
    return ((item.get("media") or {}).get("metadata") or {})


def item_label(item: dict[str, Any]) -> str:
    metadata = metadata_of(item)
    title = metadata.get("title") or item.get("relPath") or item.get("path") or item.get("id")
    author = metadata.get("authorName")
    return f"{title} — {author}" if author else str(title)


def clean_series_name(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_series_name(value: Any) -> str:
    text = clean_series_name(value).lower()
    text = re.sub(r"[^\wäöüÄÖÜß]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def split_series_name_and_sequence(value: Any) -> tuple[str | None, str | None]:
    text = clean_series_name(value)
    if not text:
        return None, None
    m = re.match(r"^(?P<name>.+?)\s*#\s*(?P<seq>[^#]+?)\s*$", text)
    if m:
        return m.group("name").strip(), m.group("seq").strip()
    return text, None


def get_current_series(metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    series_name = None
    sequence = None

    series = metadata.get("series")

    if isinstance(series, list) and series:
        first = series[0]
        if isinstance(first, dict):
            series_name = first.get("name")
            sequence = first.get("sequence")

    elif isinstance(series, dict):
        series_name = series.get("name")
        sequence = series.get("sequence")

    if not series_name and metadata.get("seriesName"):
        series_name = str(metadata["seriesName"]).split(",")[0]

    if not sequence:
        sequence = metadata.get("seriesSequence")

    if series_name:
        parsed_name, parsed_sequence = split_series_name_and_sequence(series_name)
        series_name = parsed_name
        if not sequence and parsed_sequence:
            sequence = parsed_sequence

    return series_name, sequence


def has_series(item: dict[str, Any]) -> bool:
    metadata = metadata_of(item)
    series_name, _ = get_current_series(metadata)
    return bool(series_name)


def get_existing_speaker(metadata: dict[str, Any]) -> str | None:
    narrators = metadata.get("narrators")

    if isinstance(narrators, list) and narrators:
        names: list[str] = []

        for narrator in narrators:
            if isinstance(narrator, str) and narrator.strip():
                names.append(narrator.strip())
            elif isinstance(narrator, dict) and narrator.get("name"):
                names.append(str(narrator["name"]).strip())

        if names:
            return ", ".join(names)

    if metadata.get("narratorName"):
        return str(metadata["narratorName"])

    return None


def collect_existing_series(items: list[dict[str, Any]]) -> list[str]:
    names: set[str] = set()

    for item in items:
        metadata = metadata_of(item)
        series = metadata.get("series")

        if isinstance(series, dict) and series.get("name"):
            names.add(clean_series_name(series["name"]))

        if isinstance(series, list):
            for entry in series:
                if isinstance(entry, dict) and entry.get("name"):
                    names.add(clean_series_name(entry["name"]))

        if metadata.get("seriesName"):
            for part in str(metadata["seriesName"]).split(","):
                name, _ = split_series_name_and_sequence(part)
                if name:
                    names.add(clean_series_name(name))

        collapsed = item.get("collapsedSeries")
        if isinstance(collapsed, dict) and collapsed.get("name"):
            names.add(clean_series_name(collapsed["name"]))

    return sorted(x for x in names if x)


def extract_collection_item_ids(collection: dict[str, Any]) -> set[str]:
    ids: set[str] = set()

    possible_lists = [
        collection.get("books"),
        collection.get("items"),
        collection.get("libraryItems"),
        collection.get("collectionItems"),
    ]

    for value in possible_lists:
        if not isinstance(value, list):
            continue

        for entry in value:
            if isinstance(entry, str):
                ids.add(entry)
                continue

            if not isinstance(entry, dict):
                continue

            for key in ("id", "libraryItemId", "libraryItemID", "itemId", "bookId"):
                if entry.get(key):
                    ids.add(str(entry[key]))

            nested = entry.get("libraryItem") or entry.get("item") or entry.get("book")
            if isinstance(nested, dict) and nested.get("id"):
                ids.add(str(nested["id"]))

    for key in ("bookIds", "itemIds", "libraryItemIds"):
        value = collection.get(key)
        if isinstance(value, list):
            ids.update(str(x) for x in value if x)

    return ids


def shorten(value: Any, max_len: int) -> str | None:
    if value is None:
        return None

    text = re.sub(r"\s+", " ", str(value)).strip()

    if len(text) <= max_len:
        return text

    return text[: max_len - 1] + "…"


def data_url_from_jpeg_bytes(image_bytes: bytes) -> str:
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def create_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "match": {"type": "boolean"},
            "series_name": {"type": ["string", "null"]},
            "sequence": {"type": ["string", "null"]},
            "author": {"type": ["string", "null"]},
            "published_year": {"type": ["integer", "null"]},
            "speaker": {"type": ["string", "null"]},
            "publisher": {"type": ["string", "null"]},
            "language": {"type": ["string", "null"]},
            "isbn": {"type": ["string", "null"]},
            "asin": {"type": ["string", "null"]},
            "series_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "metadata_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "speaker_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "cover_url": {"type": ["string", "null"]},
            "cover_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "cover_reason": {"type": "string"},
            "reason": {"type": "string"},
            "episode_number_source": {
                "type": "string",
                "enum": [
                    "cover",
                    "title",
                    "subtitle",
                    "path",
                    "description",
                    "web",
                    "unknown",
                    "none",
                ],
            },
            "metadata_source": {
                "type": "string",
                "enum": [
                    "cover",
                    "title",
                    "description",
                    "web",
                    "existing_metadata",
                    "mixed",
                    "none",
                ],
            },
            "speaker_source": {
                "type": "string",
                "enum": [
                    "web",
                    "cover",
                    "title",
                    "description",
                    "existing_metadata",
                    "mixed",
                    "unknown",
                    "none",
                ],
            },
        },
        "required": [
            "match",
            "series_name",
            "sequence",
            "author",
            "published_year",
            "speaker",
            "publisher",
            "language",
            "isbn",
            "asin",
            "series_confidence",
            "metadata_confidence",
            "speaker_confidence",
            "cover_url",
            "cover_confidence",
            "cover_reason",
            "reason",
            "episode_number_source",
            "metadata_source",
            "speaker_source",
        ],
    }


def create_decision_prompt(
    item: dict[str, Any],
    candidate_series: list[str],
    cover_missing: bool,
) -> str:
    metadata = metadata_of(item)
    current_series_name, current_sequence = get_current_series(metadata)

    compact_item = {
        "id": item.get("id"),
        "title": metadata.get("title"),
        "subtitle": metadata.get("subtitle"),
        "authorName": metadata.get("authorName"),
        "narratorName": metadata.get("narratorName"),
        "narrators": metadata.get("narrators"),
        "currentSeriesName": current_series_name,
        "currentSeriesSequence": current_sequence,
        "publishedYear": metadata.get("publishedYear"),
        "publishedDate": metadata.get("publishedDate"),
        "description": shorten(metadata.get("description"), 1600),
        "publisher": metadata.get("publisher"),
        "language": metadata.get("language"),
        "isbn": metadata.get("isbn"),
        "asin": metadata.get("asin"),
        "path": item.get("path"),
        "relPath": item.get("relPath"),
    }

    prompt = f"""
Du analysierst ein Hörbuch aus Audiobookshelf.

Aufgaben:
1. Prüfe, ob das Hörbuch zu einer bereits existierenden Serie gehört.
2. Ermittle falls möglich Band-/Episodennummer.
3. Ermittle Autor und Veröffentlichungsjahr.
4. Ermittle den Speaker/Sprecher/Narrator des Hörbuchs.
5. Ermittle Herausgeber/Verlag, Sprache, ISBN und ASIN.
6. Wenn cover_missing=true ist, suche zusätzlich eine passende Cover-URL.

Regeln für Serie und Episode:
- Wähle ausschließlich eine Serie aus der Kandidatenliste.
- Erfinde keine neue Serie.
- Wenn keine Serie sicher passt, gib match=false zurück.
- sequence muss kurz sein, z.B. "1", "2", "3.5", "01".
- Setze match nur true, wenn du dir sicher bist.
- Wenn currentSeriesName bereits gesetzt ist, darfst du dieselbe Serie zurückgeben, um eine fehlende currentSeriesSequence zu ergänzen.
- Wenn currentSeriesName bereits gesetzt ist, darfst du keine abweichende Serie vorschlagen.
- Wenn currentSeriesSequence bereits gesetzt ist, ändere sie nicht.

Regeln für Autor/Jahr:
- Ermittle den wahrscheinlich korrekten Autor.
- Ermittle das Veröffentlichungsjahr des ursprünglichen Werks oder der eindeutig passenden Hörbuchausgabe.
- Wenn unsicher, gib null zurück.
- Kein geratenes Jahr.
- Wenn vorhandene Metadaten plausibel sind, darfst du sie übernehmen.

Regeln für Speaker/Sprecher/Narrator:
- Ermittle den Sprecher des Hörbuchs, nicht den Buchautor.
- Nutze vorhandene Metadaten, Cover und Websuche.
- Bevorzuge Quellen wie Audible, Verlag, BookBeat, Spotify/Audiobook-Seiten, Google Books, OpenLibrary oder Händlerseiten.
- Wenn mehrere Sprecher genannt werden, gib sie als eine kommagetrennte Zeichenkette zurück.
- Wenn unsicher, gib speaker=null zurück.
- speaker_confidence muss widerspiegeln, wie sicher die Sprecher-Zuordnung ist.
- speaker_source soll angeben, woher die Sprecher-Information hauptsächlich stammt.

Regeln für Herausgeber/Sprache/ISBN/ASIN:
- publisher: Ermittle den Herausgeber/Verlag der konkreten Hörbuchausgabe.
- language: Ermittle die Sprache des Hörbuchs als kurzen Code oder Namen, z.B. "de" oder "Deutsch". Bleibe konsistent mit eventuell vorhandenen Metadaten.
- isbn: Gib nur eine ISBN zurück, wenn sie eindeutig zur passenden Ausgabe gehört.
- asin: Gib nur eine ASIN (Amazon/Audible) zurück, wenn sie eindeutig zur passenden Ausgabe gehört.
- Nutze vorhandene Metadaten, Cover und Websuche.
- Diese vier Felder werden über metadata_confidence abgesichert.
- Wenn unsicher, gib für das jeweilige Feld null zurück.
- Erfinde keine ISBN oder ASIN.

Regeln für Cover:
- cover_missing ist: {str(cover_missing).lower()}.
- Wenn cover_missing=false ist, gib cover_url=null zurück.
- Wenn cover_missing=true ist, nutze Websuche um ein Cover für dieses Hörbuch zu finden.
- Gib nur eine URL zurück, wenn sie sehr wahrscheinlich zum exakt passenden Titel/Autor gehört.
- Bevorzuge Verlags Webseite, Audible, OpenLibrary, Google Books, Goodreads, Amazon-Medien, Wikimedia oder seriöse Händler.
- Verwende kein generiertes Fantasiecover.
- Verwende keine Fanart.
- Verwende kein alternatives Cover, wenn Titel/Autor/Ausgabe nicht plausibel passen.
- Wenn du keine sichere Cover-URL findest, gib cover_url=null zurück.

Hörbuch:
{json.dumps(compact_item, ensure_ascii=False, indent=2)}

Existierende Serien:
{json.dumps(candidate_series, ensure_ascii=False, indent=2)}
""".strip()
    
    print(prompt)
    return prompt


def decide_with_chatgpt(
    openai_client: OpenAI,
    model: str,
    item: dict[str, Any],
    candidate_series: list[str],
    cover_bytes: bytes | None,
    cover_missing: bool,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [
        {
            "type": "input_text",
            "text": create_decision_prompt(item, candidate_series, cover_missing),
        }
    ]

    if cover_bytes:
        content.append(
            {
                "type": "input_image",
                "image_url": data_url_from_jpeg_bytes(cover_bytes),
                "detail": "high",
            }
        )

    response = openai_client.responses.create(
        model=model,
        tools=[
            {
                "type": "web_search",
                "search_context_size": "low",
            }
        ],
        tool_choice="auto",
        input=[
            {
                "role": "user",
                "content": content,
            }
        ],
        text={
            "format": {
                "type": "json_schema",
                "name": "audiobookshelf_metadata_decision",
                "schema": create_schema(),
                "strict": True,
            }
        },
    )

    decision = json.loads(response.output_text)

    proposed_series = decision.get("series_name")

    if proposed_series is not None and proposed_series not in candidate_series:
        decision["match"] = False
        decision["series_name"] = None
        decision["sequence"] = None
        decision["series_confidence"] = 0
        decision["reason"] = (
            "Keine exakt bekannte Serie aus der Kandidatenliste gewählt. "
            f"Modellvorschlag war: {proposed_series!r}"
        )

    if not cover_missing:
        decision["cover_url"] = None
        decision["cover_confidence"] = 0
        decision["cover_reason"] = "Cover ist bereits vorhanden."

    return decision


def is_probably_valid_cover_url(url: str | None) -> bool:
    if not url:
        return False

    parsed = urlparse(url)

    if parsed.scheme not in {"http", "https"}:
        return False

    if not parsed.netloc:
        return False

    lowered = url.lower()

    blocked = [
        "data:",
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
    ]

    return not any(x in lowered for x in blocked)


def check_remote_image_url(url: str) -> bool:
    try:
        response = requests.get(
            url,
            timeout=25,
            stream=True,
            allow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 AudiobookshelfMetadataFixer/1.0",
            },
        )

        if response.status_code >= 400:
            return False

        content_type = response.headers.get("Content-Type", "").lower()

        if content_type and not content_type.startswith("image/"):
            return False

        content_length_raw = response.headers.get("Content-Length")
        if content_length_raw:
            content_length = int(content_length_raw)
            if content_length < 5_000:
                return False
            if content_length > 20_000_000:
                return False

        first_chunk = next(response.iter_content(chunk_size=512), b"")
        if not first_chunk:
            return False

        image_magic = (
            first_chunk.startswith(b"\xff\xd8\xff")
            or first_chunk.startswith(b"\x89PNG\r\n\x1a\n")
            or first_chunk.startswith(b"GIF87a")
            or first_chunk.startswith(b"GIF89a")
            or first_chunk.startswith(b"RIFF")
        )

        return bool(content_type.startswith("image/") or image_magic)

    except Exception:
        return False


def get_current_metadata_summary(item: dict[str, Any], has_cover_value: bool) -> dict[str, Any]:
    metadata = metadata_of(item)
    series_name, sequence = get_current_series(metadata)

    return {
        "series": series_name,
        "sequence": sequence,
        "author": metadata.get("authorName"),
        "published_year": metadata.get("publishedYear") or metadata.get("publishedDate"),
        "speaker": get_existing_speaker(metadata),
        "publisher": metadata.get("publisher"),
        "language": metadata.get("language"),
        "isbn": metadata.get("isbn"),
        "asin": metadata.get("asin"),
        "has_cover": has_cover_value,
    }


def compute_possible_updates(
    item: dict[str, Any],
    decision: dict[str, Any],
    cover_missing: bool,
    config: Config,
) -> dict[str, bool]:
    metadata = metadata_of(item)

    current_series_name, current_sequence = get_current_series(metadata)

    already_has_series = bool(current_series_name)
    already_has_sequence = bool(current_sequence)

    existing_author = metadata.get("authorName") or metadata.get("authors")
    existing_year = metadata.get("publishedYear") or metadata.get("publishedDate")
    existing_speaker = get_existing_speaker(metadata)
    existing_publisher = metadata.get("publisher")
    existing_language = metadata.get("language")
    existing_isbn = metadata.get("isbn")
    existing_asin = metadata.get("asin")

    series_confidence = float(decision.get("series_confidence") or 0)
    metadata_confidence = float(decision.get("metadata_confidence") or 0)
    speaker_confidence = float(decision.get("speaker_confidence") or 0)
    cover_confidence = float(decision.get("cover_confidence") or 0)

    proposed_series_name = decision.get("series_name")
    proposed_sequence = decision.get("sequence")

    can_assign_new_series = (
        not already_has_series
        and bool(decision.get("match"))
        and series_confidence >= config.min_series_confidence
        and bool(proposed_series_name)
        and bool(proposed_sequence)
    )

    can_add_missing_sequence_to_existing_series = (
        already_has_series
        and not already_has_sequence
        and bool(decision.get("match"))
        and series_confidence >= config.min_series_confidence
        and bool(proposed_series_name)
        and bool(proposed_sequence)
        and normalize_series_name(proposed_series_name)
        == normalize_series_name(current_series_name)
    )

    can_update_series = (
        can_assign_new_series
        or can_add_missing_sequence_to_existing_series
    )

    can_update_author = (
        bool(decision.get("author"))
        and metadata_confidence >= config.min_metadata_confidence
        and (config.overwrite_metadata or not existing_author)
    )

    can_update_year = (
        bool(decision.get("published_year"))
        and metadata_confidence >= config.min_metadata_confidence
        and (config.overwrite_metadata or not existing_year)
    )

    can_update_speaker = (
        bool(decision.get("speaker"))
        and speaker_confidence >= config.min_speaker_confidence
        and (config.overwrite_metadata or not existing_speaker)
    )

    can_update_publisher = (
        bool(decision.get("publisher"))
        and metadata_confidence >= config.min_metadata_confidence
        and (config.overwrite_metadata or not existing_publisher)
    )

    can_update_language = (
        bool(decision.get("language"))
        and metadata_confidence >= config.min_metadata_confidence
        and (config.overwrite_metadata or not existing_language)
    )

    can_update_isbn = (
        bool(decision.get("isbn"))
        and metadata_confidence >= config.min_metadata_confidence
        and (config.overwrite_metadata or not existing_isbn)
    )

    can_update_asin = (
        bool(decision.get("asin"))
        and metadata_confidence >= config.min_metadata_confidence
        and (config.overwrite_metadata or not existing_asin)
    )

    cover_url = decision.get("cover_url")
    can_update_cover = (
        config.fetch_missing_covers
        and cover_missing
        and bool(cover_url)
        and cover_confidence >= config.min_cover_confidence
        and is_probably_valid_cover_url(cover_url)
    )

    return {
        "series": can_update_series,
        "author": can_update_author,
        "year": can_update_year,
        "speaker": can_update_speaker,
        "publisher": can_update_publisher,
        "language": can_update_language,
        "isbn": can_update_isbn,
        "asin": can_update_asin,
        "cover": can_update_cover,
        "any": (
            can_update_series
            or can_update_author
            or can_update_year
            or can_update_speaker
            or can_update_publisher
            or can_update_language
            or can_update_isbn
            or can_update_asin
            or can_update_cover
        ),
    }


def build_review_table(
    current: dict[str, Any],
    proposed: dict[str, Any],
    updates: dict[str, bool],
) -> Table:
    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("Update", justify="center")
    table.add_column("Feld")
    table.add_column("Aktuell", style="yellow")
    table.add_column("Vorschlag", style="green")
    table.add_column("Confidence", justify="right")

    def mark(enabled: bool) -> str:
        return "[green]ja[/green]" if enabled else "[dim]nein[/dim]"

    table.add_row(
        mark(updates["series"]),
        "Serie",
        current.get("series") or "",
        proposed.get("series_name") or current.get("series") or "",
        f"{float(proposed.get('series_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["series"]),
        "Band/Episode",
        current.get("sequence") or "",
        proposed.get("sequence") or "",
        f"{float(proposed.get('series_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["author"]),
        "Autor",
        current.get("author") or "",
        proposed.get("author") or "",
        f"{float(proposed.get('metadata_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["year"]),
        "Veröffentlichungsjahr",
        str(current.get("published_year") or ""),
        str(proposed.get("published_year") or ""),
        f"{float(proposed.get('metadata_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["speaker"]),
        "Speaker/Sprecher",
        current.get("speaker") or "",
        proposed.get("speaker") or "",
        f"{float(proposed.get('speaker_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["publisher"]),
        "Herausgeber",
        current.get("publisher") or "",
        proposed.get("publisher") or "",
        f"{float(proposed.get('metadata_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["language"]),
        "Sprache",
        current.get("language") or "",
        proposed.get("language") or "",
        f"{float(proposed.get('metadata_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["isbn"]),
        "ISBN",
        current.get("isbn") or "",
        proposed.get("isbn") or "",
        f"{float(proposed.get('metadata_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["asin"]),
        "ASIN",
        current.get("asin") or "",
        proposed.get("asin") or "",
        f"{float(proposed.get('metadata_confidence') or 0):.2f}",
    )

    table.add_row(
        mark(updates["cover"]),
        "Cover",
        "vorhanden" if current.get("has_cover") else "fehlt",
        proposed.get("cover_url") or "",
        f"{float(proposed.get('cover_confidence') or 0):.2f}",
    )

    return table


def confirm_relevant_update(
    item_label_value: str,
    current: dict[str, Any],
    decision: dict[str, Any],
    updates: dict[str, bool],
    config: Config,
) -> bool:
    console.print(
        Panel.fit(
            f"[bold]{item_label_value}[/bold]\n\n"
            f"[dim]Begründung:[/] {decision.get('reason') or ''}\n"
            f"[dim]Speaker-Quelle:[/] {decision.get('speaker_source') or ''}\n"
            f"[dim]Cover:[/] {decision.get('cover_reason') or ''}",
            border_style="cyan",
        )
    )
    console.print(build_review_table(current, decision, updates))

    if not config.apply:
        console.print("[cyan]Dry-Run: Es wird nichts geschrieben.[/cyan]")
        return False

    if config.yes:
        console.print("[green]Automatisch bestätigt durch --yes.[/green]")
        return True

    answer = Prompt.ask(
        "Diese relevanten Änderungen übernehmen?",
        choices=["y", "n", "q"],
        default="n",
    )

    if answer == "q":
        raise KeyboardInterrupt("Abbruch durch Benutzer")

    return answer == "y"


def render_summary(rows: list[dict[str, Any]]) -> None:
    table = Table(title="Audiobookshelf Metadata AI", show_lines=False)
    table.add_column("Status", style="bold")
    table.add_column("Medium")
    table.add_column("Serie")
    table.add_column("Nr.")
    table.add_column("Autor")
    table.add_column("Jahr")
    table.add_column("Speaker")
    table.add_column("Cover")
    table.add_column("Grund")

    for row in rows:
        status = row["status"]

        if status == "updated":
            status_text = "[green]UPDATED[/green]"
        elif status == "would_update":
            status_text = "[cyan]DRY-RUN[/cyan]"
        elif status == "user_skip":
            status_text = "[yellow]USER-SKIP[/yellow]"
        elif status == "skip":
            status_text = "[blue]SKIP[/blue]"
        else:
            status_text = "[red]ERROR[/red]"

        table.add_row(
            status_text,
            row.get("item", ""),
            row.get("series", "") or "",
            str(row.get("sequence", "") or ""),
            row.get("author", "") or "",
            str(row.get("published_year", "") or ""),
            row.get("speaker", "") or "",
            row.get("cover_status", "") or "",
            shorten(row.get("reason", ""), 100) or "",
        )

    console.print(table)


def parse_args() -> Config:
    parser = argparse.ArgumentParser(
        description=(
            "Ordnet Audiobookshelf-Hörbücher per OpenAI bestehenden Serien zu, "
            "ergänzt fehlende Episode, Autor/Jahr/Speaker und optional Cover."
        )
    )

    parser.add_argument("--env-file", default=".env", help="Pfad zur .env-Datei. Default: .env")
    parser.add_argument("--apply", action="store_true", help="Änderungen wirklich schreiben.")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Relevante Updates ohne y/n-Rückfrage übernehmen. Nur mit --apply sinnvoll.",
    )
    parser.add_argument("--library-id", help="Nur eine bestimmte Audiobookshelf-Library verarbeiten.")
    parser.add_argument("--collection-id", help="Nur Bücher aus dieser Audiobookshelf-Collection verarbeiten.")
    parser.add_argument("--model", help="OpenAI-Modell, z.B. gpt-5.5 oder gpt-4.1-mini.")
    parser.add_argument("--min-series-confidence", type=float)
    parser.add_argument("--min-metadata-confidence", type=float)
    parser.add_argument("--min-speaker-confidence", type=float)
    parser.add_argument("--min-cover-confidence", type=float)
    parser.add_argument(
        "--overwrite-metadata",
        action="store_true",
        help="Autor/Jahr/Speaker überschreiben, wenn bereits Werte vorhanden sind.",
    )
    parser.add_argument(
        "--fetch-missing-covers",
        action="store_true",
        help="Fehlende Cover per Websuche suchen und nach Bestätigung setzen.",
    )
    parser.add_argument("--sleep", type=float, help="Pause zwischen Items.")
    parser.add_argument("--max-items", type=int, help="Zum Testen: maximal so viele Items pro Library analysieren.")

    args = parser.parse_args()

    if args.env_file:
        load_dotenv(args.env_file, override=False)

    abs_url = os.getenv("ABS_URL")
    abs_token = os.getenv("ABS_TOKEN")

    if not abs_url:
        console.print("[red]ABS_URL fehlt.[/red]")
        sys.exit(2)

    if not abs_token:
        console.print("[red]ABS_TOKEN fehlt.[/red]")
        sys.exit(2)

    if not os.getenv("OPENAI_API_KEY"):
        console.print("[red]OPENAI_API_KEY fehlt.[/red]")
        sys.exit(2)

    library_id = args.library_id or os.getenv("LIBRARY_ID") or None
    collection_id = args.collection_id or os.getenv("COLLECTION_ID") or None
    openai_model = args.model or os.getenv("OPENAI_MODEL", "gpt-5.5")

    min_series_confidence = (
        args.min_series_confidence
        if args.min_series_confidence is not None
        else float(os.getenv("MIN_SERIES_CONFIDENCE", "0.85"))
    )
    min_metadata_confidence = (
        args.min_metadata_confidence
        if args.min_metadata_confidence is not None
        else float(os.getenv("MIN_METADATA_CONFIDENCE", "0.82"))
    )
    min_speaker_confidence = (
        args.min_speaker_confidence
        if args.min_speaker_confidence is not None
        else float(os.getenv("MIN_SPEAKER_CONFIDENCE", "0.86"))
    )
    min_cover_confidence = (
        args.min_cover_confidence
        if args.min_cover_confidence is not None
        else float(os.getenv("MIN_COVER_CONFIDENCE", "0.80"))
    )

    overwrite_metadata = args.overwrite_metadata or parse_bool(
        os.getenv("OVERWRITE_METADATA"),
        default=False,
    )

    fetch_missing_covers = args.fetch_missing_covers or parse_bool(
        os.getenv("FETCH_MISSING_COVERS"),
        default=False,
    )
    print(min_cover_confidence, fetch_missing_covers)

    sleep_seconds = (
        args.sleep
        if args.sleep is not None
        else float(os.getenv("SLEEP_SECONDS", "0.2"))
    )

    max_items = (
        args.max_items
        if args.max_items is not None
        else parse_optional_int(os.getenv("MAX_ITEMS"))
    )

    return Config(
        abs_url=abs_url,
        abs_token=abs_token,
        openai_model=openai_model,
        apply=args.apply,
        yes=args.yes,
        library_id=library_id,
        collection_id=collection_id,
        min_series_confidence=min_series_confidence,
        min_metadata_confidence=min_metadata_confidence,
        min_speaker_confidence=min_speaker_confidence,
        min_cover_confidence=min_cover_confidence,
        overwrite_metadata=overwrite_metadata,
        fetch_missing_covers=fetch_missing_covers,
        sleep_seconds=sleep_seconds,
        max_items=max_items,
    )


def main() -> int:
    config = parse_args()

    mode = "APPLY" if config.apply else "DRY-RUN"

    console.print(
        Panel.fit(
            f"[bold]Audiobookshelf Metadata AI[/bold]\n"
            f"Modus: [{'green' if config.apply else 'cyan'}]{mode}[/]\n"
            f"Interaktiv: [{'yellow' if not config.yes else 'green'}]{'nein (--yes)' if config.yes else 'ja'}[/]\n"
            f"Modell: [magenta]{config.openai_model}[/]\n"
            f"Library-Filter: [magenta]{config.library_id or '-'}[/]\n"
            f"Collection-Filter: [magenta]{config.collection_id or '-'}[/]\n"
            f"Serien-Confidence: [yellow]{config.min_series_confidence}[/]\n"
            f"Metadaten-Confidence: [yellow]{config.min_metadata_confidence}[/]\n"
            f"Speaker-Confidence: [yellow]{config.min_speaker_confidence}[/]\n"
            f"Cover-Confidence: [yellow]{config.min_cover_confidence}[/]\n"
            f"Overwrite Metadata: [{'green' if config.overwrite_metadata else 'dim'}]{config.overwrite_metadata}[/]\n"
            f"Fehlende Cover suchen: [{'green' if config.fetch_missing_covers else 'dim'}]{config.fetch_missing_covers}[/]\n"
            f"Max Items: [magenta]{config.max_items if config.max_items is not None else '-'}[/]",
            border_style="green" if config.apply else "cyan",
        )
    )

    abs_client = AudiobookshelfClient(config.abs_url, config.abs_token)
    openai_client = OpenAI()

    libraries = abs_client.get_libraries()

    if config.library_id:
        libraries = [lib for lib in libraries if lib.get("id") == config.library_id]
        if not libraries:
            console.print(f"[red]Library nicht gefunden: {config.library_id}[/red]")
            return 1

    collection_item_ids: set[str] | None = None

    if config.collection_id:
        collection = abs_client.get_collection(config.collection_id)
        collection_item_ids = extract_collection_item_ids(collection)

        if not collection_item_ids:
            console.print(
                f"[red]Collection {config.collection_id!r} enthält keine erkennbaren Library-Item-IDs.[/red]"
            )
            return 1

        console.print(
            f"[cyan]Collection-Filter geladen:[/cyan] "
            f"{len(collection_item_ids)} Item-IDs gefunden."
        )

    all_rows: list[dict[str, Any]] = []

    try:
        for library in libraries:
            library_id = library["id"]
            library_name = library.get("name", library_id)
            media_type = library.get("mediaType")

            if media_type != "book":
                console.print(
                    f"[blue]Überspringe Library '{library_name}' mit mediaType={media_type!r}[/blue]"
                )
                continue

            console.rule(f"[bold cyan]Library: {library_name}[/bold cyan]")

            items = abs_client.get_library_items(library_id)

            if collection_item_ids is not None:
                before_count = len(items)
                items = [
                    item
                    for item in items
                    if str(item.get("id")) in collection_item_ids
                ]

                console.print(
                    f"[cyan]Collection-Filter aktiv:[/cyan] "
                    f"{len(items)} von {before_count} Medien in dieser Library."
                )

                if not items:
                    continue

            candidate_series = collect_existing_series(items)

            if not candidate_series:
                console.print(
                    "[yellow]Keine existierenden Serien in dieser Auswahl gefunden. "
                    "Serien-Zuordnung wird dadurch unmöglich; Metadaten/Cover/Speaker können trotzdem geprüft werden.[/yellow]"
                )

            candidates = []

            for item in items:
                metadata = metadata_of(item)

                current_series_name, current_sequence = get_current_series(metadata)

                needs_series = (
                    (not current_series_name and bool(candidate_series))
                    or (bool(current_series_name) and not current_sequence)
                )

                needs_author = config.overwrite_metadata or not (
                    metadata.get("authorName") or metadata.get("authors")
                )

                needs_year = config.overwrite_metadata or not (
                    metadata.get("publishedYear") or metadata.get("publishedDate")
                )

                needs_speaker = config.overwrite_metadata or not get_existing_speaker(metadata)

                needs_publisher = config.overwrite_metadata or not metadata.get("publisher")
                needs_language = config.overwrite_metadata or not metadata.get("language")
                needs_isbn = config.overwrite_metadata or not metadata.get("isbn")
                needs_asin = config.overwrite_metadata or not metadata.get("asin")

                needs_cover_unknown = config.fetch_missing_covers

                if (
                    needs_series
                    or needs_author
                    or needs_year
                    or needs_speaker
                    or needs_publisher
                    or needs_language
                    or needs_isbn
                    or needs_asin
                    or needs_cover_unknown
                ):
                    candidates.append(item)

            if config.max_items is not None:
                candidates = candidates[: config.max_items]

            console.print(
                f"[dim]Medien gesamt in Auswahl:[/] {len(items)} | "
                f"[dim]zu prüfen:[/] {len(candidates)} | "
                f"[dim]bekannte Serien in Auswahl:[/] {len(candidate_series)}"
            )

            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TextColumn("{task.completed}/{task.total}"),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                task_id = progress.add_task("Analysiere Medien", total=len(candidates))

                for item in candidates:
                    label = item_label(item)

                    try:
                        cover_exists = False
                        cover_missing = False
                        cover_bytes: bytes | None = None

                        if config.fetch_missing_covers:
                            cover_exists = abs_client.has_cover(item["id"])
                            cover_missing = not cover_exists

                            if cover_exists:
                                cover_bytes = abs_client.get_cover_bytes(item["id"])
                        else:
                            try:
                                cover_bytes = abs_client.get_cover_bytes(item["id"])
                                cover_exists = bool(cover_bytes)
                            except Exception:
                                cover_exists = False
                                cover_bytes = None

                        decision = decide_with_chatgpt(
                            openai_client=openai_client,
                            model=config.openai_model,
                            item=item,
                            candidate_series=candidate_series,
                            cover_bytes=cover_bytes,
                            cover_missing=cover_missing,
                        )

                        updates = compute_possible_updates(
                            item=item,
                            decision=decision,
                            cover_missing=cover_missing,
                            config=config,
                        )

                        if updates["cover"]:
                            cover_url = decision.get("cover_url")
                            if not check_remote_image_url(str(cover_url)):
                                updates["cover"] = False
                                updates["any"] = (
                                    updates["series"]
                                    or updates["author"]
                                    or updates["year"]
                                    or updates["speaker"]
                                    or updates["cover"]
                                )
                                decision["cover_reason"] = (
                                    f"{decision.get('cover_reason') or ''} "
                                    "Cover-URL war technisch nicht als Bild validierbar."
                                ).strip()

                        if not updates["any"]:
                            all_rows.append(
                                {
                                    "status": "skip",
                                    "item": label,
                                    "reason": decision.get("reason")
                                    or "Keine relevante sichere Änderung.",
                                    "cover_status": "skip",
                                }
                            )
                            progress.advance(task_id)
                            time.sleep(config.sleep_seconds)
                            continue

                        current_summary = get_current_metadata_summary(
                            item=item,
                            has_cover_value=cover_exists,
                        )

                        progress.stop()
                        should_apply = confirm_relevant_update(
                            item_label_value=label,
                            current=current_summary,
                            decision=decision,
                            updates=updates,
                            config=config,
                        )
                        progress.start()

                        current_series_name, _ = get_current_series(metadata_of(item))

                        series_name_to_write = None
                        sequence_to_write = None

                        if updates["series"]:
                            series_name_to_write = (
                                decision.get("series_name")
                                or current_series_name
                            )
                            sequence_to_write = str(decision.get("sequence"))

                        if should_apply:
                            abs_client.update_item_metadata(
                                item=item,
                                series_name=series_name_to_write,
                                sequence=sequence_to_write,
                                author=decision.get("author") if updates["author"] else None,
                                published_year=decision.get("published_year")
                                if updates["year"]
                                else None,
                                speaker=decision.get("speaker") if updates["speaker"] else None,
                                publisher=decision.get("publisher") if updates["publisher"] else None,
                                language=decision.get("language") if updates["language"] else None,
                                isbn=decision.get("isbn") if updates["isbn"] else None,
                                asin=decision.get("asin") if updates["asin"] else None,
                                overwrite_metadata=config.overwrite_metadata,
                            )

                            cover_status = "unchanged"
                            if updates["cover"]:
                                abs_client.upload_cover_from_url(
                                    item["id"],
                                    str(decision["cover_url"]),
                                )
                                cover_status = "updated"

                            all_rows.append(
                                {
                                    "status": "updated",
                                    "item": label,
                                    "series": series_name_to_write or "",
                                    "sequence": sequence_to_write or "",
                                    "author": decision.get("author")
                                    if updates["author"]
                                    else "",
                                    "published_year": decision.get("published_year")
                                    if updates["year"]
                                    else "",
                                    "speaker": decision.get("speaker")
                                    if updates["speaker"]
                                    else "",
                                    "cover_status": cover_status,
                                    "reason": decision.get("reason") or "",
                                }
                            )

                        else:
                            all_rows.append(
                                {
                                    "status": "would_update"
                                    if not config.apply
                                    else "user_skip",
                                    "item": label,
                                    "series": series_name_to_write or "",
                                    "sequence": sequence_to_write or "",
                                    "author": decision.get("author")
                                    if updates["author"]
                                    else "",
                                    "published_year": decision.get("published_year")
                                    if updates["year"]
                                    else "",
                                    "speaker": decision.get("speaker")
                                    if updates["speaker"]
                                    else "",
                                    "cover_status": "would_update"
                                    if updates["cover"]
                                    else "unchanged",
                                    "reason": decision.get("reason") or "",
                                }
                            )

                    except KeyboardInterrupt:
                        raise

                    except Exception as exc:
                        all_rows.append(
                            {
                                "status": "error",
                                "item": label,
                                "reason": str(exc),
                                "cover_status": "error",
                            }
                        )

                    finally:
                        progress.advance(task_id)
                        time.sleep(config.sleep_seconds)

    except KeyboardInterrupt:
        console.print("[yellow]Abgebrochen.[/yellow]")

    render_summary(all_rows)

    updated = sum(1 for row in all_rows if row["status"] == "updated")
    would_update = sum(1 for row in all_rows if row["status"] == "would_update")
    user_skip = sum(1 for row in all_rows if row["status"] == "user_skip")
    skipped = sum(1 for row in all_rows if row["status"] == "skip")
    errors = sum(1 for row in all_rows if row["status"] == "error")

    summary = Text()
    summary.append("Fertig. ", style="bold")
    summary.append(f"Updated: {updated} ", style="green")
    summary.append(f"Dry-Run relevant: {would_update} ", style="cyan")
    summary.append(f"Manuell übersprungen: {user_skip} ", style="yellow")
    summary.append(f"Automatisch übersprungen: {skipped} ", style="blue")
    summary.append(f"Errors: {errors}", style="red" if errors else "green")

    console.print(Panel(summary, border_style="red" if errors else "green"))

    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())