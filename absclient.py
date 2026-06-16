#!/usr/bin/env python3
"""Gemeinsamer Audiobookshelf-API-Client und Metadaten-Helfer.

Wird von run.py (KI-Metadaten-Cleanup) und clear_metadata.py (Felder leeren)
gemeinsam genutzt, damit die HTTP-Anbindung nur an einer Stelle gepflegt wird.
"""
from __future__ import annotations

from typing import Any

import requests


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

    def get_library_series(self, library_id: str) -> list[dict[str, Any]]:
        data = self.get_json(
            f"/api/libraries/{library_id}/series",
            limit=100,
            minified=0,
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
        title: str | None,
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

        # The caller has already gated the title cleanup (confidence + the cleaned
        # title being a genuine subset of the original), so just apply it here.
        if title:
            payload_metadata["title"] = title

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
