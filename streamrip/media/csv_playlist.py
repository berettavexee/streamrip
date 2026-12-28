"""A playlist read from a CSV file, whose tracks are searched for by title."""

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass

from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn

from ..client import Client
from ..config import Config
from ..console import console
from ..db import Database
from ..filepath_utils import clean_filename, clean_filepath
from ..metadata import SearchResults
from ..metadata.search_results import TrackSummary
from ..utils.csv_input import parse_csv
from ..utils.matching import score_similarity, strip_collab
from .media import Pending
from .playlist import PendingPlaylistTrack, Playlist

logger = logging.getLogger("streamrip")

# Searches in flight at once. The clients limit their own request rate; this
# keeps the size of the file from deciding how many wait for them.
_MAX_SEARCHES = 20


@dataclass(slots=True)
class PendingCsvPlaylist(Pending):
    """A local track list, matched on the configured sources.

    Attributes:
        csv_path: The file.
        client: Where the tracks are searched for.
        fallback_client: Where to search for those ``client`` does not have.
        config: The config.
        db: Where failures and unmatched tracks are recorded.
    """

    csv_path: str
    client: Client
    fallback_client: Client | None
    config: Config
    db: Database

    @dataclass(slots=True)
    class Status:
        """How many tracks were found so far, for the progress bar."""

        found: int
        failed: int
        total: int

    async def resolve(self) -> Playlist | None:
        """Read the list and look for each of its tracks.

        Returns:
            The playlist, holding the tracks that were found. The others are
            recorded as failures and listed in ``unmatched.txt``.

        Raises:
            CsvParseError: When the file is not a usable track list.
        """
        try:
            playlist_title, titles_artists = await asyncio.to_thread(
                parse_csv, self.csv_path
            )
        except Exception as e:
            logger.error("Could not read the track list %s: %s", self.csv_path, e)
            self.db.record_error("CSV", "playlist", self.csv_path)
            raise

        s = self.Status(0, 0, len(titles_artists))
        if self.config.session.cli.progress_bars:
            with Progress(
                TextColumn("{task.description}"),
                BarColumn(
                    bar_width=None,
                    style="dim magenta",
                    complete_style="magenta",
                    finished_style="magenta",
                ),
                MofNCompleteColumn(),
                console=console,
            ) as prog:
                task = prog.add_task(
                    "[magenta]Matching CSV tracks[/magenta]",
                    total=len(titles_artists),
                )

                def callback():
                    prog.advance(task)
                    prog.update(
                        task,
                        description=(
                            "[magenta]Matching CSV tracks[/magenta]"
                            f"  [green]{s.found} found[/green]"
                            f"  [red]{s.failed} failed[/red]"
                        ),
                    )

                results = await self._match_all(titles_artists, s, callback)
        else:
            results = await self._match_all(titles_artists, s, lambda: None)

        parent = self.config.session.downloads.folder
        folder = os.path.join(parent, clean_filepath(clean_filename(playlist_title)))

        pending_tracks = []
        unmatched: list[tuple[str, str]] = []
        for pos, (id, from_fallback) in enumerate(results, start=1):
            title, artist, _ = titles_artists[pos - 1]
            if id is None:
                logger.warning(
                    "Track not found on any source: '%s' by '%s'", title, artist
                )
                unmatched.append((title, artist))
                # The position tells apart two lines that read the same.
                self.db.record_error("CSV", "unmatched", f"{pos}. {artist} - {title}")
                continue

            if from_fallback:
                assert self.fallback_client is not None
                client = self.fallback_client
            else:
                client = self.client

            pending_tracks.append(
                PendingPlaylistTrack(
                    id,
                    client,
                    self.config,
                    folder,
                    playlist_title,
                    pos,
                    self.db,
                ),
            )

        if unmatched and not self.config.session.cli.dry_run:
            os.makedirs(folder, exist_ok=True)
            unmatched_path = os.path.join(folder, "unmatched.txt")
            content = "".join(f"{t} — {a}\n" for t, a in unmatched)

            def _write_unmatched():
                with open(unmatched_path, "w", encoding="utf-8") as f:
                    f.write(content)

            await asyncio.to_thread(_write_unmatched)
            logger.info(
                "Wrote %d unmatched track(s) to %s", len(unmatched), unmatched_path
            )
        elif unmatched:
            logger.info(
                "Dry run: %d track(s) unmatched; no report written", len(unmatched)
            )

        return Playlist(playlist_title, self.config, self.client, pending_tracks)

    async def _match_all(
        self,
        titles_artists: list[tuple[str, str, int | None]],
        search_status: Status,
        callback: Callable[[], None],
    ) -> list[tuple[str | None, bool]]:
        """Look for every track, a few at a time.

        Args:
            titles_artists: The title, artist and duration of each track.
            search_status: Mutable counter updated with found/failed totals.
            callback: Called after each track.

        Returns:
            What :meth:`_make_query` returned for each track, in order.
        """
        slots = asyncio.Semaphore(_MAX_SEARCHES)

        async def match(title: str, artist: str, duration: int | None):
            async with slots:
                return await self._make_query(
                    title, artist, duration, search_status, callback
                )

        return await asyncio.gather(*[match(*entry) for entry in titles_artists])

    async def _make_query(
        self,
        title: str,
        artist: str,
        duration: int | None,
        search_status: Status,
        callback: Callable[[], None],
    ) -> tuple[str | None, bool]:
        """Search for a track with the main source, and use fallback source if that fails.

        A search that ends in an error counts as finding nothing on that source.

        The search query strips collaboration credits (e.g. "feat. X") from the
        title to improve API hit rate. Candidates are ranked by a weighted
        title+artist similarity score and the best match is returned.

        Args:
            title: Track title from the list.
            artist: Artist name from the list.
            duration: Expected track duration in seconds, or ``None`` when the
                list does not give it.
            search_status: Mutable counter updated with found/failed totals.
            callback: Callable invoked after each query completes (updates the
                progress display).

        Returns:
            A 2-tuple ``(id, from_fallback)`` where ``id`` is the best-matching
            track ID (or ``None`` when nothing was found on any source) and
            ``from_fallback`` is ``True`` when the fallback client was used.
        """
        query = f"{strip_collab(title)} {artist}".strip()

        min_score = self.config.session.csv.min_score

        def _best_id(pages: list[dict], source: str) -> str | None:
            results: list[TrackSummary] = SearchResults.from_pages(
                source, "track", pages
            ).results  # type: ignore[assignment]
            if not results:
                return None
            scored = [
                (
                    score_similarity(
                        title, [artist], r.name, r.artist, duration, r.duration
                    ),
                    r,
                )
                for r in results
            ]
            best_score, best = max(scored, key=lambda x: x[0])
            dur_info = (
                f", dur: {duration}s vs {best.duration}s"
                if duration and best.duration
                else ""
            )
            logger.debug(
                "Best match for '%s' by '%s' on %s: '%s' by '%s' (score=%.2f%s)",
                title,
                artist,
                source,
                best.name,
                best.artist,
                best_score,
                dur_info,
            )
            if best_score < min_score:
                logger.warning(
                    "Rejecting match for '%s' by '%s' on %s: "
                    "'%s' by '%s' scored %.2f (min_score=%.2f)",
                    title,
                    artist,
                    source,
                    best.name,
                    best.artist,
                    best_score,
                    min_score,
                )
                return None
            return best.id

        try:
            for client, is_fallback in (
                (self.client, False),
                (self.fallback_client, True),
            ):
                if client is None:
                    continue
                try:
                    pages = await client.search("track", query, limit=10)
                    best = _best_id(pages, client.source) if pages else None
                except Exception as e:
                    # One failed search must not lose the rest of the list.
                    logger.error(
                        "Search for '%s' by '%s' failed on %s: %r",
                        title,
                        artist,
                        client.source,
                        e,
                    )
                    continue
                if best is not None:
                    search_status.found += 1
                    return best, is_fallback
                logger.debug(
                    "No result found for '%s' by '%s' on %s",
                    title,
                    artist,
                    client.source,
                )
            search_status.failed += 1
            return None, False
        finally:
            callback()
