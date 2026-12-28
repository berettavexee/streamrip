import asyncio
import functools
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .. import converter, progress
from ..client import Client
from ..config import Config
from ..db import Database
from ..exceptions import NonStreamableError
from ..filepath_utils import clean_filepath
from ..metadata import AlbumMetadata
from ..metadata.util import get_album_track_ids
from ..qobuz_backfill import download_album_extras
from .artwork import download_artwork
from .media import DownloadStats, Media, Pending
from .track import PendingTrack

logger = logging.getLogger("streamrip")


@dataclass(slots=True)
class Album(Media):
    """An album: an ordered list of :class:`PendingTrack` objects sharing metadata.

    Attributes:
        meta: Album-level metadata used for the progress-bar title and folder
            naming.
        tracks: Pending track objects to be resolved and downloaded
            concurrently.
        config: Session-wide configuration.
        folder: Root directory where track files will be written.
        db: Session database (passed through to each track).
        download_extras: Fetches files that accompany the audio (Qobuz
            booklets). Run by :meth:`download` rather than while resolving, so
            that an album rejected by the discography filters gets none.
        item: ``(source, "album", id)``, the album's row among the failed
            downloads.
    """

    meta: AlbumMetadata
    tracks: list[PendingTrack]
    config: Config
    # folder where the tracks will be downloaded
    folder: str
    db: Database
    download_extras: Callable[[], Awaitable[None]] | None = None
    item: tuple[str, str, str] | None = None

    async def rip(self, stats: DownloadStats | None = None) -> None:
        """Download the album, and record whether it is still to be repaired.

        This is about the album itself: a track that fails does not raise here
        and is recorded on its own.

        Args:
            stats: Optional accumulator, see :meth:`Media.rip`.

        Raises:
            Exception: Whatever kept the album from being processed, after
                recording it so that ``rip repair`` can retry it.
        """
        try:
            # Not super(): slots=True recreates the class, which breaks it.
            await Media.rip(self, stats)
        except Exception:
            if self.item is not None:
                self.db.set_failed(*self.item)
            raise
        if self.item is not None:
            self.db.clear_failed(*self.item)

    async def preprocess(self):
        """Register the album title in the progress-bar header."""
        progress.add_title(self.meta.album)

    async def download(self, stats: DownloadStats | None = None):
        """Resolve and download all tracks concurrently.

        Advances the overall progress bar for tracks that are skipped (already
        in the database) or fail to resolve, and calls :meth:`Track.rip` for
        successfully resolved tracks.

        Args:
            stats: Optional accumulator updated with per-track success /
                failure counts and total bytes downloaded.
        """
        if self.download_extras is not None:
            await self.download_extras()

        if self.config.session.cli.progress_bars:
            progress.add_overall(len(self.tracks))

        async def _resolve_and_download(pending: Pending):
            track = None
            try:
                track = await pending.resolve()
                if track is None:
                    progress.advance_overall()  # already in DB or skipped
                    return
                await track.rip(stats)  # advance_overall() called in rip()'s finally
            except Exception as e:
                logger.error(f"Error downloading track: {e}")
                if track is None:
                    # resolve() raised before rip() could advance
                    progress.advance_overall()

        await asyncio.gather(*[_resolve_and_download(p) for p in self.tracks])

    async def postprocess(self):
        """Remove the album title from the progress-bar header."""
        progress.remove_title(self.meta.album)


@dataclass(slots=True)
class PendingAlbum(Pending):
    """An album awaiting metadata resolution.

    Fetches the album API response, builds :class:`AlbumMetadata`, downloads
    artwork, and constructs a list of :class:`PendingTrack` objects.

    Attributes:
        id: Platform-specific album identifier.
        client: API client for the source service.
        config: Session-wide configuration.
        db: Session database for skip / failure tracking.
    """

    id: str
    client: Client
    config: Config
    db: Database

    async def resolve(self) -> Album | None:
        """Fetch album metadata and artwork, returning a ready-to-download :class:`Album`.

        An album that cannot be resolved is recorded as failed, so that
        ``rip repair`` can retry it: none of its tracks is known at that point,
        so nothing else would. An earlier failure is only cleared once the
        album is processed, see :meth:`Album.rip`.

        Returns:
            A fully initialised :class:`Album`, or ``None`` when the album is
            unavailable or its metadata cannot be parsed.

        Raises:
            Exception: Any other failure (network, disk), after recording it.
        """
        item = (self.client.source, "album", self.id)
        try:
            album = await self._resolve()
        except Exception:
            self.db.set_failed(*item)
            raise
        if album is None:
            self.db.set_failed(*item)
        else:
            album.item = item
        return album

    async def _resolve(self) -> Album | None:
        """Do the work of :meth:`resolve`, without recording the outcome.

        Returns:
            The resolved album, or ``None`` when it is unavailable.
        """
        try:
            resp = await self.client.get_metadata(self.id, "album")
        except NonStreamableError as e:
            logger.error(
                f"Album {self.id} not available to stream on {self.client.source} ({e})",
            )
            return None

        try:
            meta = AlbumMetadata.from_album_resp(resp, self.client.source)
        except Exception as e:
            logger.error(f"Error building album metadata for {id=}: {e}")
            return None

        if meta is None:
            logger.error(
                f"Album {self.id} not available to stream on {self.client.source}",
            )
            return None

        tracklist = get_album_track_ids(self.client.source, resp)
        folder = self.config.session.downloads.folder
        album_folder = self._album_folder(folder, meta)
        if not self.config.session.cli.dry_run:
            os.makedirs(album_folder, exist_ok=True)
        embed_cover, _ = await download_artwork(
            self.client.session,
            album_folder,
            meta.covers,
            self.config.session.artwork,
            for_playlist=False,
        )
        pending_tracks = [
            PendingTrack(
                id,
                album=meta,
                client=self.client,
                config=self.config,
                folder=album_folder,
                db=self.db,
                cover_path=embed_cover,
            )
            for id in tracklist
        ]
        logger.debug(
            "Resolved %d pending tracks for album '%s'", len(pending_tracks), meta.album
        )
        album = Album(meta, pending_tracks, self.config, album_folder, self.db)
        if self.client.source == "qobuz":
            album.download_extras = functools.partial(
                self._download_extras, album_folder, resp, meta
            )
        return album

    async def _download_extras(
        self, album_folder: str, resp: dict, meta: AlbumMetadata
    ) -> None:
        """Download the Qobuz booklets and write the identity sidecar.

        A failure is logged and swallowed: a bad PDF must never prevent the
        album's audio from being downloaded.

        Args:
            album_folder: Existing folder of the album.
            resp: Raw album response from the Qobuz API.
            meta: Metadata built from *resp*.
        """
        try:
            extras = await download_album_extras(
                self.client,
                album_folder,
                resp,
                meta,
                download_booklets=self.config.session.qobuz.download_booklets,
                dry_run=self.config.session.cli.dry_run,
            )
        except Exception as exc:
            logger.warning("Qobuz album extras skipped: %s", exc)
            return
        for warning in extras.warnings:
            logger.warning("Qobuz album extras: %s", warning)
        for error in extras.errors:
            logger.error("Qobuz booklet: %s", error)
        for path in extras.downloaded:
            logger.info("Downloaded Qobuz booklet %s", path)

    def _album_folder(self, parent: str, meta: AlbumMetadata) -> str:
        config = self.config.session
        if config.downloads.source_subdirectories:
            parent = os.path.join(parent, self.client.source.capitalize())
        formatter = config.filepaths.folder_format
        configured_quality = config.get_source(self.client.source).quality
        effective_quality = min(configured_quality, meta.info.quality)
        account_max = self.client.max_account_quality()
        if account_max is not None:
            effective_quality = min(effective_quality, account_max)
        # When conversion is enabled the files are written in the target codec's
        # container, so name the folder after that rather than the downloaded
        # format (otherwise `-c OGG` still yields a "[FLAC]" folder).
        container_override = (
            converter.target_container(config.conversion.codec)
            if config.conversion.enabled
            else None
        )
        folder = clean_filepath(
            meta.format_folder_path(formatter, effective_quality, container_override),
            config.filepaths.restrict_characters,
        )

        return os.path.join(parent, folder)
