import asyncio
import logging
import platform
import time

import click

from .. import db
from ..client import Client, DeezerClient, QobuzClient, TidalClient
from ..config import Config
from ..console import console
from ..media import (
    Media,
    Pending,
    PendingCsvPlaylist,
    PendingLastfmPlaylist,
    Track,
    remove_artwork_tempdirs,
)
from ..media.destinations import DestinationAllocator
from ..media.media import DownloadStats, resolve_pending
from ..progress import clear_progress
from .parse_url import URL, _pending_from_type, explain_unsupported, parse_url
from .prompter import get_prompter

logger = logging.getLogger("streamrip")

if platform.system() == "Windows":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]


class Main:
    """Provides all of the functionality called into by the CLI.

    * Logs in to Clients and prompts for credentials
    * Handles output logging
    * Handles downloading Media

    User input (urls) -> Main --> Download files & Output messages to terminal
    """

    def __init__(self, config: Config):
        # Data pipeline:
        # input URL -> (URL) -> (Pending) -> (Media) -> (Downloadable) -> audio file
        self.destinations = DestinationAllocator()
        self.pending: list[Pending] = []
        self.media: list[Media] = []
        self.config = config
        self.clients: dict[str, Client] = {
            "qobuz": QobuzClient(config),
            "tidal": TidalClient(config),
            "deezer": DeezerClient(config),
        }

        self.database: db.Database

        c = self.config.session.database
        dry_run = self.config.session.cli.dry_run
        downloads_db: db.DatabaseInterface
        if c.downloads_enabled:
            downloads_db = db.Downloads(c.downloads_path, read_only=dry_run)
        else:
            downloads_db = db.Dummy()

        failed_downloads_db: db.DatabaseInterface
        if c.failed_downloads_enabled:
            failed_downloads_db = db.Failed(c.failed_downloads_path, read_only=dry_run)
        else:
            failed_downloads_db = db.Dummy()

        if dry_run:
            # Resolving an item also fetches its cover. This only changes the
            # session, which is never written back to the config file.
            self.config.session.artwork.embed = False
            self.config.session.artwork.save_artwork = False

        self.database = db.Database(downloads_db, failed_downloads_db)

    async def add(self, url: str):
        """Add url as a pending item.

        Do not `asyncio.gather` calls to this! Use `add_all` for concurrency.
        """
        parsed = parse_url(url)
        if parsed is None:
            self._skip_url(url)
            return

        client = await self.get_logged_in_client(parsed.source)
        try:
            pending = await parsed.into_pending(client, self.config, self.database)
        except Exception as e:
            self.database.record_error(parsed.source, "url", url)
            logger.warning("Skipping %s: %s", url, e)
            console.print(f"[red]Error processing [cyan]{url}[/cyan]: {e}[/red]")
            return
        self.pending.append(pending)
        logger.debug("Added url=%s", url)

    def _skip_url(self, url: str) -> None:
        """Report a URL that no service handles, and count it as a failure.

        Args:
            url: The URL.
        """
        reason = explain_unsupported(url)
        self.database.record_error("", "url", url)
        logger.warning("%s, skipping: %s", reason, url)
        console.print(f"[red]{reason}, skipping: [cyan]{url}[/cyan][/red]")

    async def add_by_id(self, source: str, media_type: str, id: str):
        client = await self.get_logged_in_client(source)
        self._add_by_id_client(client, media_type, id)

    async def add_all_by_id(self, info: list[tuple[str, str, str]]):
        """Add items by id, leaving out those of an unknown service.

        The failures to repair can come from a service that is no longer
        supported: they must not keep the others from being retried.

        Args:
            info: ``(source, media_type, id)`` tuples.
        """
        sources = set(s for s, _, _ in info)
        clients = {
            s: await self.get_logged_in_client(s) for s in sources if s in self.clients
        }
        for source, media_type, id in info:
            if source in clients:
                self._add_by_id_client(clients[source], media_type, id)
            else:
                self.database.record_error(source, media_type, id)
                console.print(
                    f"[red]{source} is not supported, skipping {media_type} {id}[/red]"
                )

    def _add_by_id_client(self, client: Client, media_type: str, id: str):
        self.pending.append(
            _pending_from_type(media_type, id, client, self.config, self.database)
        )

    async def add_all(self, urls: list[str]):
        """Add multiple urls concurrently as pending items."""
        url_pairs: list[tuple[str, URL]] = []
        for url in urls:
            p = parse_url(url)
            if p is None:
                self._skip_url(url)
            else:
                url_pairs.append((url, p))

        if not url_pairs:
            return

        t0 = time.monotonic()
        unique_sources = {p.source for _, p in url_pairs}
        logged_in = await asyncio.gather(
            *[self.get_logged_in_client(s) for s in unique_sources]
        )
        clients = dict(zip(unique_sources, logged_in))
        t_login = time.monotonic() - t0

        t0 = time.monotonic()
        results = await asyncio.gather(
            *[
                p.into_pending(clients[p.source], self.config, self.database)
                for _, p in url_pairs
            ],
            return_exceptions=True,
        )
        for (url, parsed), result in zip(url_pairs, results):
            if isinstance(result, Exception):
                self.database.record_error(parsed.source, "url", url)
                logger.warning("Skipping %s: %s", url, result)
                console.print(
                    f"[red]Error processing [cyan]{url}[/cyan]: {result}[/red]"
                )
            else:
                self.pending.append(result)
        logger.debug(
            "Phase timing: login %.2fs, add %d URL(s) %.2fs",
            t_login,
            len(url_pairs),
            time.monotonic() - t0,
        )

    async def get_logged_in_client(self, source: str):
        """Return a functioning client instance for `source`."""
        client = self.clients.get(source)
        if client is None:
            raise click.UsageError(
                f"{source} is not supported. Choose one of: {', '.join(self.clients)}"
            )
        if client.logged_in:
            return client
        async with client._login_lock:
            if not client.logged_in:
                prompter = get_prompter(client, self.config)
                if not prompter.has_creds():
                    # Get credentials from user and log into client
                    await prompter.prompt_and_login()
                    prompter.save()
                else:
                    with console.status(f"[cyan]Logging into {source}", spinner="dots"):
                        # Log into client using credentials from config
                        await client.login()

        if not client.logged_in:
            raise RuntimeError(f"Failed to log into {source}")
        return client

    @property
    def failures(self) -> int:
        """Number of distinct items that failed during this run."""
        return len(self.database.session_failures)

    def _drop_duplicates(self) -> None:
        """Keep one pending item per piece of content.

        Items are resolved together, before any is recorded as downloaded, so
        the database does not catch a URL given twice.
        """
        unique: dict[tuple, Pending] = {}
        for pending in self.pending:
            item = pending.outcome
            if item is None:
                unique[None, id(pending)] = pending
                continue
            key = (item.source, item.kind, item.id)
            if unique.setdefault(key, pending) is not pending:
                logger.info(
                    "Skipping duplicate %s %s from %s", item.kind, item.id, item.source
                )
        self.pending = list(unique.values())

    async def resolve(self):
        """Resolve all currently pending items, each only once."""
        self._drop_duplicates()
        t0 = time.monotonic()
        n_pending = len(self.pending)
        with console.status("Resolving URLs...", spinner="dots"):
            results = await asyncio.gather(
                *[resolve_pending(p, self.destinations) for p in self.pending],
                return_exceptions=True,
            )
            new_media: list[Media] = []
            for p, result in zip(self.pending, results):
                if isinstance(result, Exception):
                    logger.error("Failed to resolve %s: %s", p, result)
                    if p.outcome is None:  # else see resolve_pending
                        self.database.record_error("", "item", str(p))
                elif result is not None:
                    new_media.append(result)

        self.media.extend(new_media)
        self.pending.clear()
        logger.debug(
            "Phase timing: resolved %d/%d pending item(s) %.2fs",
            len(new_media),
            n_pending,
            time.monotonic() - t0,
        )

    async def rip(self):
        """Download all resolved items and print an end-of-session summary."""
        stats = DownloadStats()
        t0 = time.monotonic()

        results = await asyncio.gather(
            *[item.rip(stats) for item in self.media], return_exceptions=True
        )

        elapsed = time.monotonic() - t0
        logger.debug(
            "Phase timing: downloaded %d media item(s) %.2fs", len(self.media), elapsed
        )

        for item, result in zip(self.media, results):
            if isinstance(result, Exception):
                logger.error(f"Error processing media item: {result}")
                # Media.rip and Track.rip have normally recorded it already;
                # counting the same item twice changes nothing.
                o = item.outcome
                if o is not None:
                    self.database.record_error(o.source, o.kind, o.id)
                elif not isinstance(item, Track):
                    self.database.record_error("", type(item).__name__, str(id(item)))

        # Stop the Live display before printing so the summary is never rendered
        # inside the live context and cannot be overwritten by cleanup().
        clear_progress()
        dry_run = self.config.session.cli.dry_run
        # stats only counts the tracks that failed while downloading.
        stats.tracks_failed = max(stats.tracks_failed, self.failures)
        console.print(stats.summary(elapsed, dry_run=dry_run))

    async def resolve_lastfm(self, playlist_url: str):
        """Resolve a last.fm playlist."""
        await self._resolve_track_list(PendingLastfmPlaylist, playlist_url)

    async def resolve_csv(self, path: str):
        """Resolve a local CSV track list."""
        await self._resolve_track_list(PendingCsvPlaylist, path)

    async def _resolve_track_list(
        self, pending_type: type[PendingLastfmPlaylist], location: str
    ):
        """Resolve a list of titles, matched on the configured sources.

        Args:
            pending_type: What reads the list.
            location: Its URL or path.
        """
        c = self.config.session.lastfm
        client = await self.get_logged_in_client(c.source)
        fallback_client = (
            await self.get_logged_in_client(c.fallback_source)
            if c.fallback_source
            else None
        )
        pending = pending_type(
            location, client, fallback_client, self.config, self.database
        )
        playlist = await resolve_pending(pending, self.destinations)
        if playlist is not None:
            self.media.append(playlist)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        # Ensure all client sessions are closed
        for client in self.clients.values():
            if hasattr(client, "session"):
                try:
                    await client.session.close()
                except Exception as e:
                    # The rest must still be cleaned up, and the error that
                    # ended the session, if any, must not be replaced.
                    logger.warning("Could not close a connection: %s", e)

        # close global progress bar manager
        clear_progress()
        # We remove artwork tempdirs here because multiple singles
        # may be able to share downloaded artwork in the same `rip` session
        # We don't know that a cover will not be used again until end of execution
        remove_artwork_tempdirs()
