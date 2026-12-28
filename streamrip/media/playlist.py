import asyncio
import logging
import os
from dataclasses import dataclass
from typing import ClassVar

from .. import progress
from ..client import Client
from ..config import Config
from ..db import Database
from ..exceptions import NonStreamableError
from ..filepath_utils import clean_filename, clean_filepath
from ..metadata import (
    AlbumMetadata,
    PlaylistMetadata,
    TrackMetadata,
)
from .artwork import download_embed_cover
from .media import DownloadStats, Media, Pending, resolve_pending
from .track import Track

logger = logging.getLogger("streamrip")


@dataclass(slots=True)
class PendingPlaylistTrack(Pending):
    kind: ClassVar[str | None] = "track"

    id: str
    client: Client
    config: Config
    folder: str
    playlist_name: str
    position: int
    db: Database

    async def resolve(self) -> Track | None:
        if self.db.downloaded(self.client.source, self.id):
            logger.info(f"Track ({self.id}) already logged in database. Skipping.")
            return None
        # As in PendingTrack/PendingSingle: record the failure, don't just log
        # it. Nothing else here leaves a trace — no file, no downloads row — so
        # an unrecorded track vanishes from the playlist with nothing for
        # `rip repair` to retry.
        try:
            resp = await self.client.get_track_for_playlist(self.id)
        except Exception as e:
            logger.error(f"Could not stream track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None

        try:
            album = AlbumMetadata.from_track_resp(resp, self.client.source)
            meta = (
                TrackMetadata.from_resp(album, self.client.source, resp)
                if album is not None
                else None
            )
        except Exception as e:
            logger.error(f"Error building metadata for track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None
        if album is None or meta is None:
            logger.error(
                f"Track ({self.id}) not available for stream on {self.client.source}",
            )
            self.db.set_failed(self.client.source, "track", self.id)
            return None

        quality = self.config.session.get_source(self.client.source).quality
        try:
            downloadable = await self.client.get_downloadable(self.id, quality)
        except Exception as e:
            logger.error(f"Error fetching download info for track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None

        # The track may be served from an alternate ("fallback") track whose id
        # differs from the requested one — either because the requested one is
        # geoblocked, or because it is delisted and Deezer redirects to the
        # release that superseded it. Either way the requested track's metadata
        # — most visibly its cover — no longer describes the bytes on disk
        # (Deezer serves its grey "no cover" placeholder for such releases), so
        # rebuild album/meta/cover from the track that was actually served.
        #
        # The cover is therefore only fetched once the served track is known.
        # Fetching it alongside get_downloadable, as this used to, downloaded
        # that placeholder for every fallback-served track, only to discard it.
        fb = None
        served_id = getattr(downloadable, "id", None)
        if served_id is not None and str(served_id) != str(self.id):
            fb = await self._resolve_fallback_metadata(str(served_id))
        if fb is not None:
            album, meta, embedded_cover_path = fb
            # Tags and cover come from the served track, but the databases,
            # `rip repair` and the "already downloaded" check know the
            # playlist's entry: keep its id, or every re-run downloads the
            # track again. (Fix from Stensel8/streamrip, review of #36.)
            meta.info.id = self.id
        else:
            try:
                embedded_cover_path = await download_embed_cover(
                    self.client.session,
                    self.folder,
                    album.covers,
                    self.config.session.artwork,
                    for_playlist=True,
                )
            except Exception as e:
                logger.error(f"Error fetching the cover of track {self.id}: {e}")
                self.db.set_failed(self.client.source, "track", self.id)
                return None

        c = self.config.session.metadata
        if c.renumber_playlist_tracks:
            meta.tracknumber = self.position
        if c.set_playlist_to_album:
            album.album = self.playlist_name

        return Track(
            meta,
            downloadable,
            self.config,
            self.folder,
            embedded_cover_path,
            self.db,
            client=self.client,
            quality=quality,
        )

    async def _resolve_fallback_metadata(
        self, served_id: str
    ) -> tuple[AlbumMetadata, TrackMetadata, str | None] | None:
        """Rebuild album, track metadata, and cover from the actually-served track.

        Used when ``get_downloadable`` followed ``FALLBACK.SNG_ID`` to an
        alternate track, be it for a geoblock or a delisting: the served track
        carries the real cover and album info, whereas the originally requested
        one exposes only a placeholder cover.

        Args:
            served_id: The Deezer ID of the track the download URL points to.

        Returns:
            An ``(album, meta, embedded_cover_path)`` tuple, or None if the
            fallback metadata could not be fetched (caller keeps the originals).
        """
        try:
            fb_resp = await self.client.get_track_for_playlist(served_id)
            fb_album = AlbumMetadata.from_track_resp(fb_resp, self.client.source)
            if fb_album is None:
                return None
            fb_meta = TrackMetadata.from_resp(fb_album, self.client.source, fb_resp)
            if fb_meta is None:
                return None
            cover = await download_embed_cover(
                self.client.session,
                self.folder,
                fb_album.covers,
                self.config.session.artwork,
                for_playlist=True,
            )
            logger.debug(
                "Track %s served from fallback %s; using it for metadata and cover",
                self.id,
                served_id,
            )
            return fb_album, fb_meta, cover
        except Exception as e:
            logger.warning(
                "Could not fetch fallback metadata for track %s "
                "(served %s): %s — keeping original metadata",
                self.id,
                served_id,
                e,
            )
            return None


@dataclass(slots=True)
class Playlist(Media):
    name: str
    config: Config
    client: Client
    tracks: list[PendingPlaylistTrack]

    async def preprocess(self):
        progress.add_title(self.name)

    async def postprocess(self):
        progress.remove_title(self.name)

    async def download(self, stats: DownloadStats | None = None):
        track_resolve_chunk_size = 20
        batches = list(self.batch(self.tracks, track_resolve_chunk_size))

        async def safe_resolve(item: PendingPlaylistTrack) -> Track | None:
            try:
                track = await resolve_pending(item, self.destinations)
                if track is None:
                    progress.advance_overall()  # already in DB or skipped
                return track
            except Exception as e:
                logger.error(f"Error resolving track {item.id}: {e}")
                progress.advance_overall()  # resolve failed
                return None

        async def resolve_batch(batch: list) -> list[Track]:
            results = await asyncio.gather(*[safe_resolve(t) for t in batch])
            return [r for r in results if r is not None]

        async def safe_rip(track: Track) -> None:
            try:
                await track.rip(stats)
            except Exception as e:
                logger.error(f"Error downloading track: {e}")

        if not batches:
            return

        bars = self.config.session.cli.progress_bars
        if bars:
            progress.add_overall(len(self.tracks))

        # Resolving the first batch's metadata (one gw.get_track per track)
        # happens before any download bar exists; a spinner keeps the display
        # from looking frozen at 0/N during those seconds.
        resolve_desc = f"Resolving {len(self.tracks)} tracks"
        with progress.resolving(resolve_desc, bars):
            resolved = await resolve_batch(batches[0])
        rip_tasks: list[asyncio.Task] = []
        next_task: asyncio.Task | None = None

        try:
            for i in range(len(batches)):
                # Kick off next batch resolution concurrently with current downloads.
                next_task = (
                    asyncio.create_task(resolve_batch(batches[i + 1]))
                    if i + 1 < len(batches)
                    else None
                )
                # Start each resolved track's download immediately — don't wait for
                # the whole batch to finish before moving on.  The global semaphore
                # caps concurrency; batch-N+1 slots can start filling as batch-N
                # tracks complete, eliminating idle time at batch boundaries.
                for track in resolved:
                    rip_tasks.append(asyncio.create_task(safe_rip(track)))
                if next_task is not None:
                    with progress.resolving(resolve_desc, bars):
                        resolved = await next_task
                else:
                    resolved = []

            await asyncio.gather(*rip_tasks)
        finally:
            # Cancelled while waiting for a batch: the downloads must not go on
            # once the session closes its connections.
            running = [t for t in (*rip_tasks, next_task) if t and not t.done()]
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)


@dataclass(slots=True)
class PendingPlaylist(Pending):
    kind: ClassVar[str | None] = "playlist"

    id: str
    client: Client
    config: Config
    db: Database

    async def resolve(self) -> Playlist | None:
        try:
            resp = await self.client.get_metadata(self.id, "playlist")
        except NonStreamableError as e:
            logger.error(
                f"Playlist {self.id} not available to stream on {self.client.source} ({e})",
            )
            self.db.record_error(self.client.source, "playlist", self.id)
            return None

        try:
            meta = PlaylistMetadata.from_resp(resp, self.client.source)
        except Exception as e:
            logger.error(f"Error creating playlist: {e}")
            self.db.record_error(self.client.source, "playlist", self.id)
            return None
        name = meta.name
        parent = self.config.session.downloads.folder
        folder = os.path.join(parent, clean_filepath(clean_filename(name)))
        ids = meta.ids()
        # A user's loved tracks and an artist's top tracks are both resolved as
        # playlists, so capping here covers all three. Truncation happens before
        # any track is resolved; Deezer has already fetched the metadata of all
        # the loved tracks, in batches of 50.
        max_tracks = self.config.session.cli.max_tracks
        if max_tracks > 0 and len(ids) > max_tracks:
            logger.info(
                "Limiting '%s' to the first %d of %d tracks (--max-tracks).",
                name,
                max_tracks,
                len(ids),
            )
            ids = ids[:max_tracks]

        tracks = [
            PendingPlaylistTrack(
                id,
                self.client,
                self.config,
                folder,
                name,
                position + 1,
                self.db,
            )
            for position, id in enumerate(ids)
        ]
        return Playlist(name, self.config, self.client, tracks)
