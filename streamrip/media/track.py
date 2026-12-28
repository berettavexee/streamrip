import asyncio
import logging
import os
import time
from dataclasses import dataclass
from weakref import WeakValueDictionary

import aiohttp
import requests

from .. import converter
from ..client import Client, Downloadable
from ..client.downloadable import discard_partial_file
from ..config import Config
from ..db import Database
from ..exceptions import NonStreamableError
from ..filepath_utils import MAX_NAME_BYTES, clean_filename, truncate_str
from ..metadata import (
    TAGGABLE_EXTENSIONS,
    AlbumMetadata,
    TrackMetadata,
    tag_file,
)
from ..progress import add_title, advance_overall, get_progress_callback, remove_title
from ..utils.integrity import check_integrity
from .artwork import download_embed_cover
from .media import DownloadStats, Media, Pending
from .semaphore import global_download_semaphore

logger = logging.getLogger("streamrip")

# Room kept in a file name for what is added to it. The longest is
# ".flac.part.encrypted.meta" (25 bytes), while a download is in progress.
SUFFIX_BYTES = 32

# Waits before the second and third download attempts. Most failures are
# transient -- a dropped connection, a CDN that refuses for a moment -- and an
# immediate retry tends to hit the same condition. One attempt more than
# there are delays.
RETRY_DELAYS: tuple[float, ...] = (2, 4)

# Raised when the body ends before the advertised size. Either the connection
# dropped or the CDN stores a truncated file; see STALL_TOLERANCE.
_TRUNCATED_BODY_ERRORS = (
    requests.exceptions.ChunkedEncodingError,
    aiohttp.ClientPayloadError,
)

# Two attempts cut within this many bytes of each other are taken to have hit
# the end of a truncated file, not two connection drops. Not zero: what the
# HTTP client had buffered when the body ended is lost, up to about 128 KB.
STALL_TOLERANCE = 2**18

# (source codec, target codec) pairs already warned about in this run: a
# playlist of MP3s converted to Opus would otherwise repeat the same warning
# for every track.
_lossy_to_lossy_warned: set[tuple[str, str]] = set()


def _is_bad_file_error(error: Exception) -> bool:
    """Tell whether a download failed because of the file the server holds.

    Args:
        error: What the download attempt raised.

    Returns:
        ``True`` when the server answered with something that is not the audio
        (a wrong size, a failed integrity check, an error message, no file).
        ``False`` for network, server and disk errors, which say nothing about
        the file and may be gone on the next run.
    """
    if isinstance(error, NonStreamableError):
        return True
    status = None
    if isinstance(error, requests.HTTPError) and error.response is not None:
        status = error.response.status_code
    elif isinstance(error, aiohttp.ClientResponseError):
        status = error.status
    return status in (404, 410)


_destination_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

# The (source, id) of the track that each output path of this run belongs to.
# The paths have no extension, for the reason given in _destination_lock.
_destination_owners: dict[str, tuple[str, str]] = {}


def _destination_lock(path: str) -> asyncio.Lock:
    """Return the lock that covers everything done to one output file.

    Two items of a run can lead to the same file. Downloadable serialises the
    transfers, but not the tagging and conversion that follow: without this, the
    second download replaces the file while the first is being tagged.

    The extension is left out, since a conversion or a fallback to a lower
    quality changes it: ``song.flac`` and ``song.mp3`` can both end up as
    ``song.mp3``.

    Args:
        path: The path of the downloaded file, before any conversion.

    Returns:
        A lock shared by every track with this path, whatever its extension,
        and freed with its last user.
    """
    stem = os.path.splitext(path)[0]
    lock = _destination_locks.get(stem)
    if lock is None:
        lock = _destination_locks[stem] = asyncio.Lock()
    return lock


@dataclass(slots=True)
class Track(Media):
    """A single audio track ready for download and tagging.

    Created by :class:`PendingTrack` or :class:`PendingPlaylistTrack` after
    metadata resolution.  The :meth:`rip` method drives the full lifecycle:
    path computation → download (with one retry) → tagging → optional format
    conversion → integrity check → database recording.

    Attributes:
        meta: Track and album metadata used for tagging and path formatting.
        downloadable: Encapsulates the download URL and audio format.
        config: Session-wide configuration.
        folder: Directory where the audio file will be written.
        cover_path: Path to the embedded cover image, or ``None`` when no
            artwork is available.
        db: Session database for skip / failure tracking.
        download_path: Final on-disk path; set during :meth:`preprocess`.
        is_single: ``True`` when the track is downloaded standalone (not as
            part of an album), which affects the progress-bar title.
        client: API client, set by the pending class that resolved the track.
            Used by :meth:`download` to refresh the signed URL and fall back
            to lower qualities when the CDN serves a broken file. ``None``
            disables the quality fallback.
        quality: Quality tier the downloadable was resolved at. Used together
            with :attr:`client` for the quality fallback in :meth:`download`.
        _name_suffix: Added to the file name when another track of this run has
            the same one; set by :meth:`preprocess`.
        _queue_wait: Seconds spent waiting for a download-semaphore slot; set
            by :meth:`download` and reported in the phase-timing debug log.
        _download_time: Seconds spent actually transferring the file (all
            attempts, excluding queue wait); set by :meth:`download`.
    """

    meta: TrackMetadata
    downloadable: Downloadable
    config: Config
    folder: str
    # Is None if a cover doesn't exist for the track
    cover_path: str | None
    db: Database
    # change?
    download_path: str = ""
    is_single: bool = False
    # Set by PendingTrack/PendingSingle so download() can refresh the signed
    # URL and fall back to lower qualities when the CDN serves a broken file.
    client: Client | None = None
    quality: int | None = None
    _name_suffix: str = ""
    _queue_wait: float = 0.0
    _download_time: float = 0.0

    async def rip(self, stats: DownloadStats | None = None) -> None:
        try:
            if self.config.session.cli.dry_run:
                logger.info(
                    "[DRY RUN] Would download: '%s' by '%s'",
                    self.meta.title,
                    self.meta.artist,
                )
                if stats is not None:
                    stats.record_success("")
                return
            try:
                await self.preprocess()
                lock = _destination_lock(self.download_path)
                had_to_wait = lock.locked()
                async with lock:
                    if had_to_wait and self.db.downloaded(
                        self.downloadable.source, self.meta.info.id
                    ):
                        logger.info(
                            "Skipping '%s': the same track was just downloaded to %s",
                            self.meta.title,
                            self.folder,
                        )
                        if self.is_single:
                            remove_title(self.meta.title)
                        return
                    await self.download()
                    t0 = time.monotonic()
                    await self.postprocess()
                logger.debug(
                    "Phase timing for '%s': queue wait %.2fs, download %.2fs, "
                    "postprocess %.2fs",
                    self.meta.title,
                    self._queue_wait,
                    self._download_time,
                    time.monotonic() - t0,
                )
                if stats is not None:
                    stats.record_success(self.download_path)
            except Exception:
                # download() and postprocess() record the failures they
                # foresee; this catches the rest (tagging, an unwritable
                # folder), which `rip repair` could otherwise never retry.
                # Recording the same id twice is a no-op.
                self.db.set_failed(self.downloadable.source, "track", self.meta.info.id)
                if stats is not None:
                    stats.record_failure()
                raise
        finally:
            advance_overall()

    async def preprocess(self):
        """Compute the download path and create the destination directory.

        When another track of this run already has that path, the id is added to
        the file name: the second file would otherwise replace the first, with
        both recorded as downloaded.

        Also registers the track title in the progress-bar header when the
        track is downloaded as a standalone single.
        """
        self._set_download_path()
        if not self._claim_destination():
            self._name_suffix = f" [{clean_filename(str(self.meta.info.id))}]"
            self._set_download_path()
            self._claim_destination()
            logger.warning(
                "Another track has the same file name as '%s': saving it as %s",
                self.meta.title,
                os.path.basename(self.download_path),
            )
        os.makedirs(self.folder, exist_ok=True)
        if self.is_single:
            add_title(self.meta.title)

    def _claim_destination(self) -> bool:
        """Reserve :attr:`download_path` for this track.

        Returns:
            False when it belongs to another track of this run.
        """
        me = (self.downloadable.source, str(self.meta.info.id))
        stem = os.path.splitext(self.download_path)[0]
        return _destination_owners.setdefault(stem, me) == me

    async def _expected_size(self) -> int:
        """Return the download's size for the progress bar, 0 when unknown.

        The size is cosmetic, but finding it out may take a request (a HEAD on
        the CDN). Its failure must not cost the track its download attempts.
        """
        try:
            return await self.downloadable.size()
        except Exception as e:
            logger.debug("Could not get the size of '%s': %s", self.meta.title, e)
            return 0

    async def download(self, stats: DownloadStats | None = None):
        """Download the audio file to :attr:`download_path`.

        Acquires the global download semaphore, then attempts the download up
        to three times at the current quality, waiting :data:`RETRY_DELAYS`
        (2 s, then 4 s) before each retry. Downloads use a stable ``.part``
        file and replace the destination atomically only after a successful
        integrity check.

        When every retry at the current quality fails and the track was
        resolved with client context (:attr:`client` and :attr:`quality` are
        set), the download falls back to lower qualities one by one. This
        handles CDN edges that serve corrupted or truncated files for a
        specific quality tier: retrying the same URL would hit the same broken
        object, while a lower tier is served from a different file. It does not
        happen after a network or disk error: the track is recorded as failed
        instead, so ``rip repair`` can fetch it at full quality later. Each
        fallback quality gets a single attempt — the failure mode is persistent
        rather than transient, so extra retries would only add delay.

        Once every quality has been exhausted, the track is recorded as failed
        in the database and the error is raised, so that :meth:`postprocess`
        never runs on a missing or truncated file.

        Sets :attr:`_queue_wait` (time blocked on the semaphore) and, on
        success, :attr:`_download_time` (transfer time across all attempts),
        so the phase-timing debug log can separate contention from bandwidth.

        Args:
            stats: Unused (kept for interface symmetry with
                :meth:`Media.download`).

        Raises:
            NonStreamableError: When every attempt at every quality fails.
        """
        t0 = time.monotonic()
        async with global_download_semaphore(self.config.session.downloads):
            self._queue_wait = time.monotonic() - t0
            t0 = time.monotonic()
            attempts = len(RETRY_DELAYS) + 1
            last_err: Exception | None = None
            # Bytes reached by the previous and the current attempt. A resumed
            # download reports its offset first, so this is a file position.
            previous_position: int | None = None
            position = 0
            served_bad_file = False

            # Phase 1: retry at the current quality.
            for attempt in range(attempts):
                suffix = f" (retry {attempt})" if attempt else ""
                label = f"Track {self.meta.tracknumber}{suffix}"
                delay = None
                previous_position = position if attempt else None
                position = 0
                with get_progress_callback(
                    self.config.session.cli.progress_bars,
                    await self._expected_size(),
                    label,
                ) as callback:

                    def _count(n: int, _advance=callback) -> None:
                        nonlocal position
                        position += n
                        _advance(n)

                    try:
                        self.downloadable.resume = True
                        self.downloadable.validate_audio = True
                        await self.downloadable.download(self.download_path, _count)
                        self._download_time = time.monotonic() - t0
                        return
                    except Exception as e:
                        last_err = e
                        served_bad_file = _is_bad_file_error(e) or (
                            isinstance(e, _TRUNCATED_BODY_ERRORS)
                            and previous_position is not None
                            and abs(position - previous_position) < STALL_TOLERANCE
                        )
                        if attempt < len(RETRY_DELAYS):
                            delay = RETRY_DELAYS[attempt]
                            logger.error(
                                f"Error downloading track '{self.meta.title}', "
                                f"retrying in {delay:g}s: {e}"
                            )
                        else:
                            logger.warning(
                                f"Persistent error at quality {self.quality} for "
                                f"'{self.meta.title}': {e}"
                            )
                # Outside the progress bar: it is not waiting on the network.
                # The download slot is kept, so the retry does not queue again
                # behind tracks that started meanwhile. On the last attempt
                # delay is None — there is nothing to wait for.
                if delay is not None:
                    await asyncio.sleep(delay)

            # Phase 2: fall back to lower qualities, only when the file served at
            # this one is bad. After a network or disk error the lower quality
            # could succeed merely because the problem had passed, and would
            # then be recorded as downloaded for good. The .part file from the
            # failed higher quality is orphaned (different extension, different
            # content) and is cleaned up as we switch.
            fallback_attempted = False
            if (
                served_bad_file
                and self.client is not None
                and self.quality is not None
                and self.quality > 1
            ):
                fallback_attempted = True
                old_part = f"{self.download_path}.part"
                for fallback_q in range(self.quality - 1, 0, -1):
                    logger.warning(
                        f"Falling back to quality {fallback_q} for track "
                        f"'{self.meta.title}' after stream error: {last_err}"
                    )
                    try:
                        self.downloadable = await self.client.get_downloadable(
                            self.meta.info.id, fallback_q
                        )
                        self.quality = fallback_q
                        self._set_download_path()
                        discard_partial_file(old_part)
                        old_part = f"{self.download_path}.part"

                        label = f"Track {self.meta.tracknumber} (q{fallback_q})"
                        with get_progress_callback(
                            self.config.session.cli.progress_bars,
                            await self._expected_size(),
                            label,
                        ) as callback:
                            self.downloadable.resume = True
                            self.downloadable.validate_audio = True
                            await self.downloadable.download(
                                self.download_path, callback
                            )
                            self._download_time = time.monotonic() - t0
                            return
                    except Exception as e:
                        last_err = e
                        logger.warning(
                            f"Quality {fallback_q} also failed for "
                            f"'{self.meta.title}': {e}"
                        )
                        # A single attempt cannot show that a cut is persistent,
                        # but the higher quality already did.
                        if not (
                            _is_bad_file_error(e)
                            or isinstance(e, _TRUNCATED_BODY_ERRORS)
                        ):
                            break

            # Nothing usable was downloaded: record the failure and raise.
            logger.error(
                f"Persistent error downloading track '{self.meta.title}', "
                f"skipping: {last_err}"
            )
            self.db.set_failed(self.downloadable.source, "track", self.meta.info.id)
            # postprocess() normally clears the header, but the raise below
            # skips it — the title would otherwise sit in the progress display
            # for the whole run.
            if self.is_single:
                remove_title(self.meta.title)
            if fallback_attempted:
                detail = "after all quality attempts"
            else:
                detail = f"after {attempts} attempts"
            raise NonStreamableError(
                f"Failed to download '{self.meta.title}' {detail}: {last_err}"
            ) from last_err

    async def postprocess(self):
        """Tag, convert, and record the downloaded track.

        Steps in order:

        1. Run the integrity check (readable audio with a duration) on the
           file as downloaded.
        2. Run Mutagen tagging in a thread pool (non-blocking).
        3. If conversion is enabled, convert to the configured codec and
           update :attr:`download_path` to the new extension.
        4. Record the track as downloaded in the database.

        The check runs before tagging and conversion: it judges what the
        service sent, and a body that is not audio is reported as such rather
        than as whatever mutagen raises while tagging it.

        A file that fails the integrity check is recorded as *failed*, not as
        downloaded: marking it as downloaded would make the database skip it on
        every subsequent run, leaving a broken file in the library forever.
        The file itself is kept on disk so it can be inspected; the next run
        overwrites it.

        Raises:
            NonStreamableError: When the downloaded file fails the integrity check.
                Also when a failed conversion leaves no file behind.
            Exception: Propagated from :func:`tag_file` on tagging failure. A
                conversion failure is logged and does not raise: the original
                file is kept and the track recorded as downloaded.
        """
        if self.is_single:
            remove_title(self.meta.title)

        ok, reason = await asyncio.to_thread(check_integrity, self.download_path)
        if not ok:
            logger.error(
                "Integrity check failed for '%s' by '%s': %s",
                self.meta.title,
                self.meta.artist,
                reason,
            )
            self.db.set_failed(self.downloadable.source, "track", self.meta.info.id)
            raise NonStreamableError(
                f"Integrity check failed for '{self.meta.title}': {reason}"
            )

        await tag_file(
            self.download_path,
            self.meta,
            self.cover_path,
            self.config.session.metadata.exclude,
        )
        if self.config.session.conversion.enabled:
            try:
                await self._convert()
            except Exception as e:
                # The download is sound and already tagged: keep it and record
                # it. Failing here would re-download the track on every run for
                # a cause that is almost always local and persistent (ffmpeg
                # missing, or built without the encoder) -- upstream #1010.
                logger.error(
                    "Could not convert '%s', keeping the original file: %s: %s",
                    self.meta.title,
                    type(e).__name__,
                    e,
                )
                if not await asyncio.to_thread(os.path.isfile, self.download_path):
                    # rip() records the failure.
                    raise NonStreamableError(
                        f"No file left after converting '{self.meta.title}'"
                    ) from e

        self.db.set_downloaded(self.downloadable.source, self.meta.info.id)

    async def _warn_if_lossy_source(self, target: str) -> None:
        """Warn when a lossy file is about to be re-encoded to a lossy codec.

        Every lossy encode discards detail that the next one cannot recover, so
        MP3 → Opus sounds worse than the MP3 it starts from, at any bitrate.
        This happens when the service only served a lossy tier (quality 0/1,
        an account without HiFi, a track without a FLAC). The warning is
        logged once per source/target pair and run; each track is logged at
        DEBUG.

        Args:
            target: The configured conversion codec (``[conversion] codec``).
        """
        source = await asyncio.to_thread(
            converter.lossy_source_codec, self.download_path
        )
        if source is None:
            return
        logger.debug(
            "Lossy-to-lossy conversion (%s -> %s): %s",
            source,
            target,
            self.download_path,
        )
        pair = (source, target.upper())
        if pair in _lossy_to_lossy_warned:
            return
        _lossy_to_lossy_warned.add(pair)
        logger.warning(
            "Converting %s files to %s re-encodes audio that is already lossy: "
            "the result will sound worse than the %s source, whatever the "
            "bitrate. Download in FLAC (quality 2) or convert to a lossless "
            "codec to avoid this generation loss.",
            source,
            target.upper(),
            source,
        )

    async def _convert(self):
        """Convert the downloaded file to the configured codec and re-tag it.

        :attr:`download_path` is updated to the converted file, whose
        extension differs from the source's.

        The result is tagged again because ffmpeg does not reliably carry every
        field across a container change, and writes no tags at all for some
        containers (AIFF among them). That happens before it replaces the
        original, which is thus still there if it fails. Only the containers
        :func:`tag_file` knows how to write are re-tagged; the others (opus,
        ogg, ...) keep whatever ffmpeg copied over, since calling
        :func:`tag_file` on them would raise.

        Raises:
            Exception: Propagated from the converter when ffmpeg fails, or
                from :func:`tag_file` when re-tagging fails.
        """
        c = self.config.session.conversion
        engine_class = converter.get(c.codec)
        if not engine_class.lossless:
            await self._warn_if_lossy_source(c.codec)
        # Lossless codecs take no quality argument. Lossy ones keep their own
        # default (MP3 V0, Opus 128k, AAC 256k) unless lossy_bitrate sets one:
        # a single rate means something different for each codec.
        ffmpeg_arg = (
            engine_class.get_quality_arg(c.lossy_bitrate)
            if not engine_class.lossless and c.lossy_bitrate > 0
            else None
        )
        engine = engine_class(
            filename=self.download_path,
            ffmpeg_arg=ffmpeg_arg,
            sampling_rate=c.sampling_rate,
            bit_depth=c.bit_depth,
            remove_source=True,  # always going to delete the old file
        )

        async def retag(path: str) -> None:
            ext = os.path.splitext(path)[1].lstrip(".").lower()
            if ext in TAGGABLE_EXTENSIONS:
                await tag_file(
                    path,
                    self.meta,
                    self.cover_path,
                    self.config.session.metadata.exclude,
                )

        await engine.convert(finalize=retag)
        self.download_path = engine.final_fn  # because the extension changed

    def _set_download_path(self):
        c = self.config.session.filepaths
        formatter = c.track_format
        track_path = clean_filename(
            self.meta.format_track_path(formatter),
            restrict=c.restrict_characters,
        )
        if c.truncate_to > 0 and len(track_path) > c.truncate_to:
            track_path = track_path[: c.truncate_to]
        room = MAX_NAME_BYTES - SUFFIX_BYTES - len(self._name_suffix.encode())
        track_path = truncate_str(track_path, room) + self._name_suffix

        self.download_path = os.path.join(
            self.folder,
            f"{track_path}.{self.downloadable.extension}",
        )


@dataclass(slots=True)
class PendingTrack(Pending):
    """A track awaiting resolution in the context of a known album.

    Used for tracks within an album download: the album metadata and cover art
    are already available, so resolution only needs to fetch track-level
    metadata and a download URL.

    Attributes:
        id: Platform-specific track identifier.
        album: Pre-resolved album metadata shared by all tracks in the album.
        client: API client for the source service.
        config: Session-wide configuration.
        folder: Destination directory (may be a per-disc sub-directory).
        db: Session database for skip / failure tracking.
        cover_path: Path to the shared embedded cover image, or ``None``.
    """

    id: str
    album: AlbumMetadata
    client: Client
    config: Config
    folder: str
    db: Database
    # cover_path is None <==> Artwork for this track doesn't exist in API
    cover_path: str | None

    async def resolve(self) -> Track | None:
        if self.db.downloaded(self.client.source, self.id):
            logger.info(
                f"Skipping track {self.id}. Marked as downloaded in the database.",
            )
            return None

        source = self.client.source
        # Every failure below is recorded, not merely logged. A track that dies
        # here produces no file and no downloads row, so without a failed row
        # it leaves no trace at all: it simply goes missing from the album, and
        # `rip repair` has nothing to retry.
        try:
            resp = await self.client.get_metadata(self.id, "track")
        except Exception as e:
            logger.error(f"Track {self.id} not available for stream on {source}: {e}")
            self.db.set_failed(source, "track", self.id)
            return None

        try:
            meta = TrackMetadata.from_resp(self.album, source, resp)
        except Exception as e:
            logger.error(f"Error building track metadata for {self.id}: {e}")
            self.db.set_failed(source, "track", self.id)
            return None

        if meta is None:
            logger.error(f"Track {self.id} not available for stream on {source}")
            self.db.set_failed(source, "track", self.id)
            return None

        quality = self.config.session.get_source(source).quality
        try:
            downloadable = await self.client.get_downloadable(self.id, quality)
        except Exception as e:
            logger.error(
                f"Error getting downloadable data for track {meta.tracknumber} [{self.id}]: {e}"
            )
            self.db.set_failed(source, "track", self.id)
            return None

        downloads_config = self.config.session.downloads
        if downloads_config.disc_subdirectories and self.album.disctotal > 1:
            folder = os.path.join(self.folder, f"Disc {meta.discnumber}")
        else:
            folder = self.folder

        return Track(
            meta,
            downloadable,
            self.config,
            folder,
            self.cover_path,
            self.db,
            client=self.client,
            quality=quality,
        )


@dataclass(slots=True)
class PendingSingle(Pending):
    """Whereas PendingTrack is used in the context of an album, where the album metadata
    and cover have been resolved, PendingSingle is used when a single track is downloaded.

    This resolves the Album metadata and downloads the cover to pass to the Track class.
    """

    id: str
    client: Client
    config: Config
    db: Database

    async def resolve(self) -> Track | None:
        if self.db.downloaded(self.client.source, self.id):
            logger.info(
                f"Skipping track {self.id}. Marked as downloaded in the database.",
            )
            return None

        # As in PendingTrack.resolve: record every failure so a track that dies
        # here stays retryable by `rip repair` instead of vanishing.
        try:
            resp = await self.client.get_metadata(self.id, "track")
        except Exception as e:
            logger.error(f"Error fetching track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None
        # Patch for soundcloud
        try:
            album = AlbumMetadata.from_track_resp(resp, self.client.source)
        except Exception as e:
            logger.error(f"Error building album metadata for track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None

        if album is None:
            self.db.set_failed(self.client.source, "track", self.id)
            logger.error(
                f"Cannot stream track (am) ({self.id}) on {self.client.source}",
            )
            return None

        try:
            meta = TrackMetadata.from_resp(album, self.client.source, resp)
        except Exception as e:
            logger.error(f"Error building track metadata for track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None

        if meta is None:
            self.db.set_failed(self.client.source, "track", self.id)
            logger.error(
                f"Cannot stream track (tm) ({self.id}) on {self.client.source}",
            )
            return None

        config = self.config.session
        quality = getattr(config, self.client.source).quality
        assert isinstance(quality, int)

        # Resolve the downloadable first, and only fetch the cover once the
        # track is known to be streamable. These used to run together in a
        # gather, but asyncio.gather does not cancel the cover fetch when
        # get_downloadable raises, so every unstreamable track still pulled its
        # cover — `rip repair` over hundreds of still-failing tracks downloaded
        # hundreds of covers for files that were never written.
        try:
            downloadable = await self.client.get_downloadable(self.id, quality)
        except Exception as e:
            logger.error(f"Error getting downloadable for track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None

        try:
            parent = config.downloads.folder
            if config.filepaths.add_singles_to_folder:
                folder = self._format_folder(album)
            else:
                folder = parent

            if not config.cli.dry_run:
                os.makedirs(folder, exist_ok=True)

            embedded_cover_path = await download_embed_cover(
                self.client.session,
                folder,
                album.covers,
                self.config.session.artwork,
                for_playlist=False,
            )
        except Exception as e:
            logger.error(f"Error preparing the folder of track {self.id}: {e}")
            self.db.set_failed(self.client.source, "track", self.id)
            return None

        return Track(
            meta,
            downloadable,
            self.config,
            folder,
            embedded_cover_path,
            self.db,
            is_single=True,
            client=self.client,
            quality=quality,
        )

    def _format_folder(self, meta: AlbumMetadata) -> str:
        c = self.config.session
        parent = c.downloads.folder
        formatter = c.filepaths.folder_format
        if c.downloads.source_subdirectories:
            parent = os.path.join(parent, self.client.source.capitalize())
        configured_quality = c.get_source(self.client.source).quality
        effective_quality = min(configured_quality, meta.info.quality)
        account_max = self.client.max_account_quality()
        if account_max is not None:
            effective_quality = min(effective_quality, account_max)
        # Name the folder after the conversion target's container when enabled,
        # so a converted single does not land in a "[FLAC]" folder (see
        # AlbumMetadata.format_folder_path).
        container_override = (
            converter.target_container(c.conversion.codec)
            if c.conversion.enabled
            else None
        )
        return os.path.join(
            parent,
            meta.format_folder_path(formatter, effective_quality, container_override),
        )
