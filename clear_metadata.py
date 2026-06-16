#!/usr/bin/env python3
"""Leert ein gewähltes Metadatenfeld bei vielen Audiobookshelf-Einträgen auf einmal.

Ablauf:
  1. Feld auswählen (Pfeiltasten).
  2. Alle vorhandenen Werte dieses Feldes werden geladen und gruppiert mit der
     Anzahl betroffener Einträge angezeigt.
  3. Einen Wert auswählen (Pfeiltasten).
  4. Bestätigen, dass das Feld bei allen Einträgen mit diesem Wert geleert wird.
  5. Leeren (bei Listenfeldern wie ``authors``/``narrators``/``genres``/``tags``
     wird nur der gewählte Wert entfernt, übrige Werte bleiben erhalten).
  6. Werte werden neu geladen und erneut angezeigt.

Sicherheitsmodell wie run.py, aber umgekehrt: es wird standardmäßig geschrieben
(``--apply`` ist quasi Default). ``--dry-run`` führt einen Testlauf ohne Schreiben
durch. Pro Wert wird grundsätzlich nachgefragt – außer mit ``--yes``.

Anwendungsfall: viele Einträge tragen einen Serien-Namen fälschlich im Feld
``author``. Diesen Wert auswählen und das Autorenfeld dieser Einträge leeren.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from typing import Any

import questionary
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table

from absclient import (
    AudiobookshelfClient,
    build_safe_book_metadata_payload,
    extract_collection_item_ids,
    item_label,
    metadata_of,
    parse_bool,
    parse_optional_int,
)

console = Console()


@dataclass(frozen=True)
class Config:
    abs_url: str
    abs_token: str
    dry_run: bool
    yes: bool
    library_id: str | None
    collection_id: str | None
    max_items: int | None
    sleep_seconds: float


@dataclass(frozen=True)
class FieldSpec:
    key: str          # Schlüssel für die Schreib-Payload (z.B. "authors")
    label: str        # Anzeigename
    kind: str         # "scalar" | "authors" | "narrators" | "series" | "genres" | "tags"
    read_key: str     # Schlüssel zum Lesen der Werte (Listen-Endpoint liefert *Name-Strings*)
    location: str     # "metadata" | "media"


# Auswählbare Felder: alle editierbaren Metadatenfelder.
#
# Wichtig: /api/libraries/{id}/items liefert Autor/Sprecher/Serie als kommagetrennte
# *Name-Strings* (authorName/narratorName/seriesName), nicht als Arrays. Wir lesen
# daher diese Felder und schreiben non-destruktiv zurück. ``tags`` liegt auf
# Media-Ebene, alles andere im metadata-Objekt.
FIELD_SPECS: list[FieldSpec] = [
    FieldSpec("title", "Titel", "scalar", "title", "metadata"),
    FieldSpec("subtitle", "Untertitel", "scalar", "subtitle", "metadata"),
    FieldSpec("authors", "Autor", "authors", "authorName", "metadata"),
    FieldSpec("narrators", "Sprecher", "narrators", "narratorName", "metadata"),
    FieldSpec("series", "Serie", "series", "seriesName", "metadata"),
    FieldSpec("publisher", "Verlag", "scalar", "publisher", "metadata"),
    FieldSpec("publishedYear", "Erscheinungsjahr", "scalar", "publishedYear", "metadata"),
    FieldSpec("publishedDate", "Erscheinungsdatum", "scalar", "publishedDate", "metadata"),
    FieldSpec("genres", "Genres", "genres", "genres", "metadata"),
    FieldSpec("language", "Sprache", "scalar", "language", "metadata"),
    FieldSpec("isbn", "ISBN", "scalar", "isbn", "metadata"),
    FieldSpec("asin", "ASIN", "scalar", "asin", "metadata"),
    FieldSpec("description", "Beschreibung", "scalar", "description", "metadata"),
    FieldSpec("tags", "Tags", "tags", "tags", "media"),
]


def name_of(entry: Any) -> str | None:
    """Liefert den Anzeigenamen eines Listeneintrags (String oder ``{"name": ...}``)."""
    if isinstance(entry, str):
        text = entry.strip()
        return text or None
    if isinstance(entry, dict):
        name = entry.get("name")
        if name is not None and str(name).strip():
            return str(name).strip()
    return None


def container_for(item: dict[str, Any], spec: FieldSpec) -> dict[str, Any]:
    media = item.get("media") or {}
    if spec.location == "media":
        return media
    return media.get("metadata") or {}


def _dedup(values: list[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        if v and v not in out:
            out.append(v)
    return out


def extract_values(item: dict[str, Any], spec: FieldSpec) -> list[str]:
    """Alle (nicht-leeren) Werte des Feldes für einen Eintrag."""
    container = container_for(item, spec)
    raw = container.get(spec.read_key)

    if spec.kind in ("scalar", "series"):
        # Serie als ganze Zeichenkette behandeln (z.B. "Mittelerde #1").
        if raw is None:
            return []
        text = str(raw).strip()
        return [text] if text else []

    if spec.kind in ("authors", "narrators"):
        # Kommagetrennte Name-Strings, z.B. "Sebastian Fitzek, Vince Kliesch".
        if not raw:
            return []
        return _dedup([p.strip() for p in str(raw).split(",")])

    if spec.kind in ("genres", "tags"):
        if isinstance(raw, list):
            return _dedup([name_of(e) or "" for e in raw])
        return []

    return []


def aggregate_values(
    items: list[dict[str, Any]], spec: FieldSpec
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Gruppiert Werte → Liste betroffener Einträge, sortiert nach Häufigkeit."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        for value in extract_values(item, spec):
            groups.setdefault(value, []).append(item)

    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0].lower()))


def clear_payload_for_item(
    item: dict[str, Any], spec: FieldSpec, value: str
) -> dict[str, Any]:
    """Baut die non-destruktive PATCH-Payload, die ``value`` aus dem Feld entfernt."""
    media = item.get("media") or {}
    metadata = media.get("metadata") or {}

    payload_metadata = build_safe_book_metadata_payload(metadata)

    if spec.kind == "scalar":
        payload_metadata[spec.key] = ""
    elif spec.kind == "authors":
        remaining = [v for v in extract_values(item, spec) if v != value]
        payload_metadata["authors"] = [{"name": v} for v in remaining]
    elif spec.kind == "narrators":
        remaining = [v for v in extract_values(item, spec) if v != value]
        payload_metadata["narrators"] = remaining
    elif spec.kind == "series":
        # Serie komplett entfernen (Name und Sequenz), vgl. Anforderung O3.
        payload_metadata["series"] = []
    elif spec.kind == "genres":
        remaining = [v for v in extract_values(item, spec) if v != value]
        payload_metadata["genres"] = remaining

    payload: dict[str, Any] = {"metadata": payload_metadata}

    tags = media.get("tags")
    if spec.kind == "tags":
        current_tags = tags if isinstance(tags, list) else []
        payload["tags"] = [t for t in current_tags if str(t).strip() != value]
    elif isinstance(tags, list):
        # Tags non-destruktiv mitschreiben, wenn ein Metadatenfeld geändert wird.
        payload["tags"] = tags

    return payload


def load_items(client: AudiobookshelfClient, config: Config) -> list[dict[str, Any]]:
    libraries = [
        lib for lib in client.get_libraries() if lib.get("mediaType") == "book"
    ]
    if config.library_id:
        libraries = [lib for lib in libraries if lib.get("id") == config.library_id]
        if not libraries:
            console.print(
                f"[red]Library {config.library_id!r} nicht gefunden oder keine Buch-Library.[/red]"
            )
            sys.exit(2)

    collection_item_ids: set[str] | None = None
    if config.collection_id:
        collection = client.get_collection(config.collection_id)
        collection_item_ids = extract_collection_item_ids(collection)
        if not collection_item_ids:
            console.print(
                f"[red]Collection {config.collection_id!r} enthält keine erkennbaren Item-IDs.[/red]"
            )
            sys.exit(2)

    items: list[dict[str, Any]] = []
    for lib in libraries:
        for item in client.get_library_items(lib["id"]):
            if collection_item_ids is not None and str(item.get("id")) not in collection_item_ids:
                continue
            items.append(item)

    if config.max_items is not None:
        items = items[: config.max_items]

    return items


def select_field() -> FieldSpec | None:
    choice = questionary.select(
        "Welches Metadatenfeld soll geleert werden?",
        choices=[questionary.Choice(title=spec.label, value=spec.key) for spec in FIELD_SPECS],
    ).ask()

    if choice is None:
        return None
    return next(spec for spec in FIELD_SPECS if spec.key == choice)


def render_value_overview(spec: FieldSpec, groups: list[tuple[str, list[dict[str, Any]]]]) -> None:
    table = Table(title=f"Werte im Feld „{spec.label}“", show_lines=False)
    table.add_column("Wert", overflow="fold")
    table.add_column("Einträge", justify="right")
    for value, members in groups[:50]:
        table.add_row(value, str(len(members)))
    if len(groups) > 50:
        table.add_row("…", f"+{len(groups) - 50} weitere Werte")
    console.print(table)


_BACK = "__back__"
_QUIT = "__quit__"


def select_value(
    spec: FieldSpec, groups: list[tuple[str, list[dict[str, Any]]]]
) -> str | None:
    choices: list[Any] = [
        questionary.Choice(title=f"{value}  ({len(members)})", value=value)
        for value, members in groups
    ]
    choices.append(questionary.Separator())
    choices.append(questionary.Choice(title="↩  Anderes Feld wählen", value=_BACK))
    choices.append(questionary.Choice(title="✗  Beenden", value=_QUIT))

    return questionary.select(
        f"Welchen Wert im Feld „{spec.label}“ leeren?",
        choices=choices,
        use_search_filter=True,
        use_jk_keys=False,
    ).ask()


def apply_clear(
    client: AudiobookshelfClient,
    config: Config,
    spec: FieldSpec,
    value: str,
    members: list[dict[str, Any]],
) -> None:
    if config.dry_run:
        console.print(
            f"[yellow]Testlauf:[/yellow] Feld „{spec.label}“ würde bei "
            f"[bold]{len(members)}[/bold] Eintrag/Einträgen vom Wert "
            f"[cyan]{value!r}[/cyan] befreit. Es wird nichts geschrieben."
        )
        for item in members[:20]:
            console.print(f"  • {item_label(item)}")
        if len(members) > 20:
            console.print(f"  … und {len(members) - 20} weitere.")
        return

    errors = 0
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(f"Leere „{spec.label}“", total=len(members))
        for item in members:
            try:
                payload = clear_payload_for_item(item, spec, value)
                client.patch_json(f"/api/items/{item['id']}/media", payload)
            except Exception as exc:  # noqa: BLE001 - pro Eintrag tolerant bleiben
                errors += 1
                console.print(f"[red]Fehler bei {item_label(item)}: {exc}[/red]")
            progress.advance(task)
            if config.sleep_seconds:
                time.sleep(config.sleep_seconds)

    done = len(members) - errors
    console.print(
        f"[green]Fertig:[/green] {done} Eintrag/Einträge aktualisiert"
        + (f", [red]{errors} Fehler[/red]" if errors else "")
        + "."
    )


def run_field(client: AudiobookshelfClient, config: Config, spec: FieldSpec) -> str:
    """Bearbeitet ein Feld in einer Schleife. Rückgabe: 'back' oder 'quit'."""
    while True:
        console.print(f"\n[dim]Lade Werte für Feld „{spec.label}“ …[/dim]")
        items = load_items(client, config)
        groups = aggregate_values(items, spec)

        if not groups:
            console.print(
                f"[yellow]Keine Werte im Feld „{spec.label}“ gefunden.[/yellow]"
            )
            return "back"

        render_value_overview(spec, groups)

        selection = select_value(spec, groups)
        if selection is None or selection == _QUIT:
            return "quit"
        if selection == _BACK:
            return "back"

        members = next(m for v, m in groups if v == selection)

        if config.yes and not config.dry_run:
            confirmed = True
        else:
            confirmed = questionary.confirm(
                f"Soll das Feld „{spec.label}“ bei {len(members)} Eintrag/Einträgen "
                f"mit dem Wert „{selection}“ geleert werden?",
                default=False,
            ).ask()

        if not confirmed:
            console.print("[dim]Übersprungen.[/dim]")
            continue

        apply_clear(client, config, spec, selection, members)
        # Schleife lädt die Werte anschließend neu.


def parse_args() -> Config:
    parser = argparse.ArgumentParser(
        description=(
            "Leert ein gewähltes Metadatenfeld bei vielen Audiobookshelf-Einträgen. "
            "Standardmäßig wird geschrieben; --dry-run macht einen Testlauf."
        )
    )
    parser.add_argument("--env-file", default=".env", help="Pfad zur .env-Datei. Default: .env")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Testlauf ohne Schreiben. Zeigt nur, was geleert würde.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Ohne Rückfrage pro Wert leeren. Wird im --dry-run ignoriert.",
    )
    parser.add_argument("--library-id", help="Nur eine bestimmte Audiobookshelf-Library verarbeiten.")
    parser.add_argument("--collection-id", help="Nur Einträge aus dieser Collection verarbeiten.")
    parser.add_argument("--max-items", type=int, help="Zum Testen: maximal so viele Einträge laden.")
    parser.add_argument("--sleep", type=float, help="Pause zwischen Schreibvorgängen in Sekunden.")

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

    library_id = args.library_id or os.getenv("LIBRARY_ID") or None
    collection_id = args.collection_id or os.getenv("COLLECTION_ID") or None

    dry_run = args.dry_run or parse_bool(os.getenv("DRY_RUN"), default=False)

    max_items = (
        args.max_items
        if args.max_items is not None
        else parse_optional_int(os.getenv("MAX_ITEMS"))
    )

    sleep_seconds = (
        args.sleep
        if args.sleep is not None
        else float(os.getenv("SLEEP_SECONDS", "0.2"))
    )

    return Config(
        abs_url=abs_url,
        abs_token=abs_token,
        dry_run=dry_run,
        yes=args.yes,
        library_id=library_id,
        collection_id=collection_id,
        max_items=max_items,
        sleep_seconds=sleep_seconds,
    )


def main() -> int:
    config = parse_args()
    client = AudiobookshelfClient(config.abs_url, config.abs_token)

    mode = (
        "[yellow]TESTLAUF (--dry-run) – es wird nichts geschrieben[/yellow]"
        if config.dry_run
        else "[red]SCHREIBMODUS – Änderungen werden gespeichert[/red]"
    )
    console.print(
        Panel.fit(
            f"Audiobookshelf Metadaten leeren\n"
            f"Server: [cyan]{config.abs_url}[/cyan]\n"
            f"Library-Filter: [magenta]{config.library_id or '-'}[/]\n"
            f"Collection-Filter: [magenta]{config.collection_id or '-'}[/]\n"
            f"Modus: {mode}",
            title="clear_metadata",
        )
    )

    while True:
        spec = select_field()
        if spec is None:
            break
        result = run_field(client, config, spec)
        if result == "quit":
            break

    console.print("[dim]Beendet.[/dim]")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        console.print("\n[dim]Abgebrochen.[/dim]")
        sys.exit(130)
