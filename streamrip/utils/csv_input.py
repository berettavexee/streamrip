"""Parse simple CSV track lists without third-party dependencies."""

import csv
import io
import re
from pathlib import Path


class CsvParseError(ValueError):
    """A CSV track list is malformed or uses an unsupported shape."""


_HEADER_ALIASES = {
    "title": "title",
    "track": "title",
    "track_name": "title",
    "track_title": "title",
    "artist": "artist",
    "artists": "artist",
    "artist_name": "artist",
    "artist_names": "artist",
    "artist_name_s": "artist",
    "duration": "duration",
    "duration_s": "duration",
    "duration_seconds": "duration",
    "length": "duration",
    "duration_ms": "duration_ms",
    "duration_milliseconds": "duration_ms",
}


def _normalize_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def _header_rank(normalized: str, canonical: str) -> int:
    """Rank how clearly a header names a column; the lowest rank wins."""
    if normalized == canonical:
        return 0
    # Next to a proper title column, "Track" holds the track number.
    return 2 if normalized == "track" else 1


def _canonical_headers(row: list[str], path: str) -> dict[str, int]:
    """Map each known column to its index in the header row.

    When several headers can name the same column, the clearest one is used:
    the exact name, then an alias, then the ambiguous ``track``.

    Args:
        row: Cells of the header row.
        path: CSV path, for the error message.

    Returns:
        The index of each recognised column, keyed by canonical name.

    Raises:
        CsvParseError: When two headers name the same column equally clearly.
    """
    headers: dict[str, int] = {}
    ranks: dict[str, int] = {}
    duplicates: set[str] = set()
    for index, value in enumerate(row):
        normalized = _normalize_header(value)
        canonical = _HEADER_ALIASES.get(normalized)
        if canonical is None:
            continue
        rank = _header_rank(normalized, canonical)
        best = ranks.get(canonical)
        if best is None or rank < best:
            headers[canonical] = index
            ranks[canonical] = rank
            duplicates.discard(canonical)
        elif rank == best:
            duplicates.add(canonical)
    if duplicates:
        raise CsvParseError(f"{path}: duplicate {min(duplicates)!r} column")
    return headers


def _duration(value: str, milliseconds: bool, path: str, line: int) -> int | None:
    value = value.strip()
    if not value or value == "0":
        return None
    try:
        number = int(value)
    except ValueError as exc:
        unit = "milliseconds" if milliseconds else "seconds"
        raise CsvParseError(
            f"{path}:{line}: duration must be an integer number of {unit}, got {value!r}"
        ) from exc
    if number < 0:
        raise CsvParseError(f"{path}:{line}: duration cannot be negative")
    if milliseconds:
        number = round(number / 1000)
    return number or None


def parse_csv(path: str) -> tuple[str, list[tuple[str, str, int | None]]]:
    """Return ``(playlist_title, [(title, artist, duration_seconds), ...])``.

    The header is mandatory. Comma, semicolon and tab delimiters are tried in
    that order; the first header containing both title and artist wins. Extra
    columns are ignored. Duration is optional and expressed in seconds, or in
    milliseconds when the header explicitly says ``duration_ms``.
    """
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeError) as exc:
        raise CsvParseError(f"Cannot read CSV file {path}: {exc}") from exc

    parsed: list[list[str]] = []
    line_numbers: list[int] = []
    headers: dict[str, int] = {}
    delimiter = ""
    try:
        for candidate in (",", ";", "\t"):
            reader = csv.reader(io.StringIO(text, newline=""), delimiter=candidate)
            rows: list[list[str]] = []
            candidate_lines: list[int] = []
            for row in reader:
                rows.append(row)
                candidate_lines.append(reader.line_num)
            if not rows:
                continue
            candidate_headers = _canonical_headers(rows[0], path)
            if {"title", "artist"}.issubset(candidate_headers):
                parsed = rows
                line_numbers = candidate_lines
                headers = candidate_headers
                delimiter = candidate
                break
    except csv.Error as exc:
        raise CsvParseError(f"{path}: malformed CSV: {exc}") from exc

    if not delimiter:
        raise CsvParseError(
            f"{path}: expected a header with title and artist columns "
            "(comma, semicolon or tab delimited)"
        )

    title_index = headers["title"]
    artist_index = headers["artist"]
    duration_index = headers.get("duration")
    duration_ms_index = headers.get("duration_ms")
    tracks: list[tuple[str, str, int | None]] = []
    try:
        for row, line in zip(parsed[1:], line_numbers[1:]):
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(parsed[0]):
                raise CsvParseError(
                    f"{path}:{line}: row has {len(row)} cells; "
                    f"expected {len(parsed[0])}"
                )
            title = row[title_index].strip()
            artist = row[artist_index].strip()
            if not title or not artist:
                raise CsvParseError(f"{path}:{line}: title and artist are required")
            duration = None
            if duration_index is not None:
                duration = _duration(row[duration_index], False, path, line)
            elif duration_ms_index is not None:
                duration = _duration(row[duration_ms_index], True, path, line)
            tracks.append((title, artist, duration))
    except csv.Error as exc:
        raise CsvParseError(f"{path}: malformed CSV: {exc}") from exc

    return Path(path).stem, tracks
