"""Tests for streamrip/media/track.py."""

import asyncio
import contextlib
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import requests

from streamrip.exceptions import NonStreamableError
from streamrip.media.media import DownloadStats
from streamrip.media.track import PendingSingle, PendingTrack, Track

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _downloadable(ext="flac", size=1000, source="deezer"):
    d = MagicMock()
    d.extension = ext
    d.size = AsyncMock(return_value=size)
    d.download = AsyncMock()
    d.source = source
    return d


def _track_meta(title="Song", tracknumber=1, discnumber=1):
    m = MagicMock()
    m.title = title
    m.tracknumber = tracknumber
    m.discnumber = discnumber
    m.format_track_path = MagicMock(return_value=f"{tracknumber:02d} - {title}")
    m.info = MagicMock()
    m.info.id = "track-42"
    return m


def _config(
    restrict_characters=False,
    truncate_to=0,
    progress_bars=False,
    conversion_enabled=False,
    disc_subdirectories=False,
    source_subdirectories=False,
    add_singles_to_folder=True,
):
    cfg = MagicMock()
    cfg.session.filepaths.track_format = "{tracknumber} - {title}"
    cfg.session.filepaths.restrict_characters = restrict_characters
    cfg.session.filepaths.truncate_to = truncate_to
    cfg.session.filepaths.folder_format = "{albumartist}/{album}"
    cfg.session.filepaths.add_singles_to_folder = add_singles_to_folder
    cfg.session.cli.progress_bars = progress_bars
    cfg.session.cli.dry_run = False
    cfg.session.conversion.enabled = conversion_enabled
    cfg.session.downloads.disc_subdirectories = disc_subdirectories
    cfg.session.downloads.source_subdirectories = source_subdirectories
    cfg.session.downloads.folder = "/dl"
    cfg.session.get_source.return_value.quality = 2
    return cfg


def _db(downloaded=False):
    db = MagicMock()
    db.downloaded.return_value = downloaded
    return db


def _track(is_single=False, cover_path=None, cfg=None):
    return Track(
        meta=_track_meta(),
        downloadable=_downloadable(),
        config=cfg or _config(),
        folder="/dl/album",
        cover_path=cover_path,
        db=_db(),
        is_single=is_single,
    )


def _async_cm():
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _sync_cm():
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=MagicMock())
    cm.__exit__ = MagicMock(return_value=False)
    return cm


# ---------------------------------------------------------------------------
# Track._set_download_path
# ---------------------------------------------------------------------------


def test_set_download_path_basic():
    t = _track()
    t._set_download_path()
    assert t.download_path == "/dl/album/01 - Song.flac"


def test_set_download_path_truncates():
    cfg = _config(truncate_to=5)
    t = _track(cfg=cfg)
    t._set_download_path()
    name_no_ext = os.path.basename(t.download_path).rsplit(".", 1)[0]
    assert len(name_no_ext) <= 5


def test_set_download_path_no_truncate_when_zero():
    t = _track(cfg=_config(truncate_to=0))
    t.meta.format_track_path = MagicMock(return_value="Long Title Track Name")
    t._set_download_path()
    assert "Long Title Track Name" in t.download_path


# ---------------------------------------------------------------------------
# Track.preprocess
# ---------------------------------------------------------------------------


async def test_preprocess_creates_folder(tmp_path):
    t = _track()
    t.folder = str(tmp_path / "new_dir")
    with patch("streamrip.media.track.add_title") as mock_add:
        await t.preprocess()
    assert (tmp_path / "new_dir").is_dir()
    mock_add.assert_not_called()


async def test_preprocess_adds_title_when_single(tmp_path):
    t = _track(is_single=True)
    t.folder = str(tmp_path)
    with patch("streamrip.media.track.add_title") as mock_add:
        await t.preprocess()
    mock_add.assert_called_once_with(t.meta.title)


# ---------------------------------------------------------------------------
# Track.download
# ---------------------------------------------------------------------------


async def test_download_success_first_attempt():
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
    ):
        await t.download()
    t.downloadable.download.assert_awaited_once()


async def test_download_records_queue_wait_and_transfer_separately():
    """The two phase timers must measure disjoint spans, not one another.

    They exist to answer whether a slow session is bandwidth-bound or bound by
    ``max_connections``; a timer that started before the semaphore would fold
    contention into the transfer figure and answer neither.
    """
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"

    async def slow_acquire():
        await asyncio.sleep(0.05)

    slow_cm = _async_cm()
    slow_cm.__aenter__ = AsyncMock(side_effect=slow_acquire)

    async def slow_download(*_args, **_kwargs):
        await asyncio.sleep(0.05)

    t.downloadable.download = AsyncMock(side_effect=slow_download)
    with (
        patch("streamrip.media.track.global_download_semaphore", return_value=slow_cm),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
    ):
        await t.download()

    assert t._queue_wait >= 0.04
    assert t._download_time >= 0.04
    # The transfer timer starts after the slot is acquired, so it cannot have
    # absorbed the wait.
    assert t._download_time < t._queue_wait + 0.04


async def test_rip_logs_the_phase_breakdown(caplog, tmp_path):
    """rip() emits one DEBUG line per track splitting wait / transfer / postprocess."""
    t = _track()
    t.folder = str(tmp_path)
    t.postprocess = AsyncMock()
    with (
        caplog.at_level(logging.DEBUG, logger="streamrip"),
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.advance_overall"),
    ):
        await t.rip()

    assert "Phase timing for 'Song'" in caplog.text
    assert "queue wait" in caplog.text
    assert "postprocess" in caplog.text


async def test_download_retries_on_first_failure(caplog):
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    t.downloadable.download = AsyncMock(side_effect=[RuntimeError("network"), None])
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
    ):
        await t.download()
    assert t.downloadable.download.await_count == 2
    assert "retrying" in caplog.text


async def test_download_waits_two_then_four_seconds_between_attempts(monkeypatch):
    """An immediate retry tends to hit the same transient failure."""
    monkeypatch.setattr("streamrip.media.track.RETRY_DELAYS", (2, 4))
    sleep = AsyncMock()
    monkeypatch.setattr("streamrip.media.track.asyncio.sleep", sleep)
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    t.downloadable.download = AsyncMock(
        side_effect=[RuntimeError("reset"), RuntimeError("reset"), None]
    )
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
    ):
        await t.download()

    assert t.downloadable.download.await_count == 3
    assert [c.args[0] for c in sleep.await_args_list] == [2, 4]
    t.db.set_failed.assert_not_called()


async def test_download_marks_failed_after_three_failures(caplog):
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("bad"))
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        pytest.raises(NonStreamableError, match="after 3 attempts"),
    ):
        await t.download()
    assert t.downloadable.download.await_count == 3
    assert "skipping" in caplog.text
    t.db.set_failed.assert_called_once()


async def test_download_preserves_destination_after_persistent_failure(tmp_path):
    """A failed re-download must never delete a copy already in the library."""
    destination = tmp_path / "01 - Song.flac"
    destination.write_bytes(b"known-good")

    t = _track()
    t.download_path = str(destination)
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        pytest.raises(NonStreamableError),
    ):
        await t.download()

    assert destination.read_bytes() == b"known-good"


async def test_download_failure_does_not_attempt_to_remove_destination(tmp_path):
    """Cleanup is confined to the .part file, never the final destination."""
    destination = tmp_path / "01 - Song.flac"
    destination.write_bytes(b"known-good")

    t = _track()
    t.download_path = str(destination)
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.os.remove") as mock_remove,
        pytest.raises(NonStreamableError, match="after 3 attempts"),
    ):
        await t.download()

    mock_remove.assert_not_called()
    assert destination.read_bytes() == b"known-good"


async def test_download_no_partial_to_remove_is_not_an_error():
    t = _track()
    t.download_path = "/dl/album/does-not-exist.flac"
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.os.remove") as mock_remove,
        pytest.raises(NonStreamableError),
    ):
        await t.download()

    mock_remove.assert_not_called()


async def test_download_failure_clears_progress_title_when_single():
    """postprocess() normally clears it, but a failed download never gets there."""
    t = _track(is_single=True)
    t.download_path = "/dl/album/01 - Song.flac"
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.remove_title") as mock_remove_title,
        pytest.raises(NonStreamableError),
    ):
        await t.download()

    mock_remove_title.assert_called_once_with(t.meta.title)


async def test_download_failure_does_not_clear_title_when_not_single():
    """Album tracks don't register a title of their own; the album owns it."""
    t = _track(is_single=False)
    t.download_path = "/dl/album/01 - Song.flac"
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.remove_title") as mock_remove_title,
        pytest.raises(NonStreamableError),
    ):
        await t.download()

    mock_remove_title.assert_not_called()


async def test_rip_does_not_postprocess_when_download_fails():
    """A failed download must not reach tagging — postprocess() would otherwise
    tag a missing or truncated file and record it as downloaded."""
    t = _track()
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("bad"))
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
        patch("streamrip.media.track.advance_overall"),
        patch("streamrip.media.track.os.makedirs"),
        pytest.raises(NonStreamableError),
    ):
        await t.rip()
    mock_tag.assert_not_awaited()
    t.db.set_downloaded.assert_not_called()


# ---------------------------------------------------------------------------
# Track.download — quality fallback (PR 1052)
# ---------------------------------------------------------------------------


def _track_with_client(failing_qualities: set[int], initial_quality: int = 4):
    """Build a Track whose downloadable fails at the given qualities.

    The mock client returns a fresh downloadable per quality, each of which
    has its body cut at the same point when its quality is in
    ``failing_qualities``, as with a file truncated on the CDN.
    """
    cfg = _config()
    cfg.session.downloads.folder = "/dl"

    client = MagicMock()
    client.source = "qobuz"

    def make_downloadable(quality: int):
        d = MagicMock()
        d.source = "qobuz"
        d.extension = "flac" if quality > 1 else "mp3"
        d.size = AsyncMock(return_value=1024)
        d.resume = False
        d.validate_audio = False

        async def _download(path, callback):
            if quality in failing_qualities:
                raise requests.exceptions.ChunkedEncodingError(
                    f"IncompleteRead at q{quality}"
                )

        d.download = AsyncMock(side_effect=_download)
        return d

    client.get_downloadable = AsyncMock(
        side_effect=lambda item_id, q: make_downloadable(q)
    )

    t = Track(
        meta=_track_meta(),
        downloadable=make_downloadable(initial_quality),
        config=cfg,
        folder="/dl/album",
        cover_path=None,
        db=_db(),
        client=client,
        quality=initial_quality,
    )
    t.download_path = "/dl/album/01 - Song.flac"
    return t, client


async def test_download_falls_back_to_lower_quality_on_stream_error():
    """When the CDN serves a broken file at the current quality, the download
    falls back to lower qualities until one succeeds."""
    t, client = _track_with_client(failing_qualities={4, 3}, initial_quality=4)

    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.asyncio.sleep", new=AsyncMock()),
        patch("streamrip.media.track.discard_partial_file"),
    ):
        await t.download()

    assert t.quality == 2
    t.db.set_failed.assert_not_called()
    # Initial quality + 3 retries at q4, then q3, then q2 succeeds.
    qualities_tried = [c.args[1] for c in client.get_downloadable.call_args_list]
    assert qualities_tried == [3, 2]


async def test_download_marks_failed_when_all_qualities_fail():
    """When every quality fails, the track is recorded as failed."""
    t, client = _track_with_client(failing_qualities={4, 3, 2, 1}, initial_quality=4)

    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.asyncio.sleep", new=AsyncMock()),
        patch("streamrip.media.track.discard_partial_file"),
        pytest.raises(NonStreamableError, match="after all quality attempts"),
    ):
        await t.download()

    t.db.set_failed.assert_called_once_with("qobuz", "track", "track-42")
    qualities_tried = [c.args[1] for c in client.get_downloadable.call_args_list]
    assert qualities_tried == [3, 2, 1]


async def test_download_no_fallback_without_client():
    """Without client context, the download fails after the normal retries —
    same behavior as before the quality fallback was added."""
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    t.downloadable.download = AsyncMock(side_effect=RuntimeError("bad"))

    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.asyncio.sleep", new=AsyncMock()),
        pytest.raises(NonStreamableError, match="after 3 attempts"),
    ):
        await t.download()

    assert t.downloadable.download.await_count == 3
    t.db.set_failed.assert_called_once()


async def test_download_no_fallback_at_lowest_quality():
    """At quality 1 there is no lower tier to fall back to."""
    t, client = _track_with_client(failing_qualities={1}, initial_quality=1)

    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.asyncio.sleep", new=AsyncMock()),
        pytest.raises(NonStreamableError, match="after 3 attempts"),
    ):
        await t.download()

    # No get_downloadable call — quality 1 has no fallback.
    client.get_downloadable.assert_not_called()
    t.db.set_failed.assert_called_once()


async def test_download_fallback_cleans_orphaned_part_file():
    """Switching quality orphans the previous .part file; it must be removed."""
    t, _client = _track_with_client(failing_qualities={4}, initial_quality=4)

    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.asyncio.sleep", new=AsyncMock()),
        patch("streamrip.media.track.discard_partial_file") as mock_discard,
    ):
        await t.download()

    assert t.quality == 3
    mock_discard.assert_called()


async def _download_with_errors(errors, positions=(0, 0, 0)):
    """Run a q4 download whose three attempts fail with *errors*.

    Args:
        errors: Exception raised by each attempt.
        positions: Bytes each attempt reaches before failing.

    Returns:
        The track and its client, after the download has succeeded or failed.
    """
    t, client = _track_with_client(failing_qualities=set(), initial_quality=4)
    attempts = iter(zip(errors, positions, strict=True))

    async def _download(_path, callback):
        error, position = next(attempts)
        callback(position)
        raise error

    t.downloadable.download = AsyncMock(side_effect=_download)
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch(
            "streamrip.media.track.get_progress_callback",
            return_value=contextlib.nullcontext(lambda _n: None),
        ),
        patch("streamrip.media.track.asyncio.sleep", new=AsyncMock()),
        patch("streamrip.media.track.discard_partial_file"),
        contextlib.suppress(NonStreamableError),
    ):
        await t.download()
    return t, client


def _cut():
    return requests.exceptions.ChunkedEncodingError("IncompleteRead")


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(str(status), response=response)


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("unreachable"),
        requests.Timeout("slow"),
        aiohttp.ClientConnectionError("reset"),
        TimeoutError(),
        OSError(28, "No space left on device"),
        _http_error(503),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_download_does_not_downgrade_after_a_transient_error(error):
    """An outage must leave a failed track to repair, not a lower quality."""
    t, client = await _download_with_errors([error] * 3)

    client.get_downloadable.assert_not_called()
    assert t.quality == 4
    t.db.set_failed.assert_called_once_with("qobuz", "track", "track-42")


async def test_download_does_not_downgrade_while_attempts_progress():
    """Bodies cut further each time are dropped connections, not a bad file."""
    t, client = await _download_with_errors([_cut()] * 3, (10**6, 5 * 10**6, 10**7))

    client.get_downloadable.assert_not_called()
    t.db.set_failed.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        NonStreamableError("failed its integrity check"),
        _http_error(404),
        _cut(),
        aiohttp.ClientPayloadError("not completed"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_download_downgrades_when_the_served_file_is_bad(error):
    t, client = await _download_with_errors([error] * 3, (10**6, 10**6, 10**6 + 1000))

    assert client.get_downloadable.await_count == 1
    assert t.quality == 3
    t.db.set_failed.assert_not_called()


async def test_download_stops_downgrading_when_the_network_fails():
    t, client = _track_with_client(failing_qualities={4}, initial_quality=4)
    client.get_downloadable = AsyncMock(
        side_effect=aiohttp.ClientConnectionError("unreachable")
    )
    with (
        patch(
            "streamrip.media.track.global_download_semaphore", return_value=_async_cm()
        ),
        patch("streamrip.media.track.get_progress_callback", return_value=_sync_cm()),
        patch("streamrip.media.track.asyncio.sleep", new=AsyncMock()),
        pytest.raises(NonStreamableError),
    ):
        await t.download()

    assert client.get_downloadable.await_count == 1
    t.db.set_failed.assert_called_once()


# ---------------------------------------------------------------------------
# Track.postprocess
# ---------------------------------------------------------------------------


def _integrity_ok():
    """Patch check_integrity to pass: postprocess() unit tests use a fake path."""
    return patch("streamrip.media.track.check_integrity", return_value=(True, ""))


async def test_postprocess_tags_file():
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    t.config.session.metadata.exclude = ["genre"]
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
        patch("streamrip.media.track.remove_title"),
        _integrity_ok(),
    ):
        await t.postprocess()
    # [metadata] exclude reaches the tagger; it used to be read and dropped.
    mock_tag.assert_awaited_once_with(t.download_path, t.meta, t.cover_path, ["genre"])


async def test_postprocess_removes_title_when_single():
    t = _track(is_single=True)
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title") as mock_rm,
        _integrity_ok(),
    ):
        await t.postprocess()
    mock_rm.assert_called_once_with(t.meta.title)


async def test_postprocess_no_remove_title_when_not_single():
    t = _track(is_single=False)
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title") as mock_rm,
        _integrity_ok(),
    ):
        await t.postprocess()
    mock_rm.assert_not_called()


async def test_postprocess_marks_downloaded():
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title"),
        _integrity_ok(),
    ):
        await t.postprocess()
    t.db.set_downloaded.assert_called_once_with(t.downloadable.source, t.meta.info.id)


async def test_postprocess_logs_error_when_integrity_fails(caplog):
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    import logging

    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title"),
        patch(
            "streamrip.media.track.check_integrity",
            return_value=(False, "effective bitrate 10 kbps is below minimum"),
        ),
        caplog.at_level(logging.ERROR, logger="streamrip"),
        pytest.raises(NonStreamableError, match="Integrity check failed"),
    ):
        await t.postprocess()
    assert any("Integrity check failed" in r.message for r in caplog.records)
    assert any("Song" in r.message for r in caplog.records)


async def test_postprocess_no_warning_when_integrity_ok():
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title"),
        patch("streamrip.media.track.check_integrity", return_value=(True, "")),
    ):
        await t.postprocess()
    # db.set_downloaded must still be called even when integrity passes
    t.db.set_downloaded.assert_called_once()


async def test_postprocess_marks_failed_when_integrity_fails():
    """A truncated file must never be recorded as downloaded: the database would
    skip it on every subsequent run, leaving it corrupt in the library forever."""
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title"),
        patch(
            "streamrip.media.track.check_integrity", return_value=(False, "truncated")
        ),
        pytest.raises(NonStreamableError),
    ):
        await t.postprocess()
    t.db.set_downloaded.assert_not_called()
    t.db.set_failed.assert_called_once_with(
        t.downloadable.source, "track", t.meta.info.id
    )


async def test_postprocess_checks_integrity_before_conversion():
    """The check judges the downloaded file, never the converted one.

    It is about what the service sent. When it ran after conversion it judged
    the re-encode instead: with the bitrate floor it then had, a FLAC turned
    into Opus at lossy_bitrate = 96 was reported as truncated, marked failed
    and downloaded again on every run.
    """
    t = _track(cfg=_config(conversion_enabled=True))
    t.download_path = "/dl/album/01 - Song.flac"
    checked = []

    async def fake_convert():
        t.download_path = "/dl/album/01 - Song.opus"

    def fake_check(path):
        checked.append(path)
        return True, ""

    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
        patch("streamrip.media.track.remove_title"),
        patch.object(t, "_convert", new=fake_convert),
        patch("streamrip.media.track.check_integrity", side_effect=fake_check),
    ):
        await t.postprocess()

    assert checked == ["/dl/album/01 - Song.flac"]
    t.db.set_downloaded.assert_called_once()
    mock_tag.assert_awaited_once()


async def test_postprocess_does_not_tag_a_file_failing_integrity():
    """A truncated file is reported as such, before mutagen trips over it."""
    t = _track()
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
        patch("streamrip.media.track.remove_title"),
        patch(
            "streamrip.media.track.check_integrity", return_value=(False, "truncated")
        ),
        pytest.raises(NonStreamableError),
    ):
        await t.postprocess()
    mock_tag.assert_not_awaited()


async def test_postprocess_keeps_the_original_when_conversion_fails(caplog, tmp_path):
    """A failed conversion must not cost the track (upstream #1010).

    The download is sound and tagged; raising here used to leave the track
    unrecorded, so every run downloaded it again only to fail converting it.
    """
    from streamrip.exceptions import ConversionError

    t = _track(cfg=_config(conversion_enabled=True))
    original = tmp_path / "01 - Song.flac"
    original.write_bytes(b"flac")
    t.download_path = str(original)
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title"),
        patch.object(
            t, "_convert", new=AsyncMock(side_effect=ConversionError("no libfdk_aac"))
        ),
        _integrity_ok(),
        caplog.at_level("ERROR", logger="streamrip"),
    ):
        await t.postprocess()

    assert t.download_path == str(original)
    t.db.set_downloaded.assert_called_once()
    t.db.set_failed.assert_not_called()
    assert any("keeping the original file" in r.message for r in caplog.records)


async def test_postprocess_fails_when_the_conversion_leaves_no_file(tmp_path):
    """The track used to be recorded as downloaded, and skipped ever after."""
    t = _track(cfg=_config(conversion_enabled=True))
    t.download_path = str(tmp_path / "gone.flac")
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch.object(t, "_convert", new=AsyncMock(side_effect=OSError("disk full"))),
        _integrity_ok(),
        pytest.raises(NonStreamableError, match="No file left"),
    ):
        await t.postprocess()

    t.db.set_downloaded.assert_not_called()


async def test_postprocess_runs_conversion_when_enabled():
    t = _track(cfg=_config(conversion_enabled=True))
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title"),
        patch.object(t, "_convert", new=AsyncMock()) as mock_cv,
        _integrity_ok(),
    ):
        await t.postprocess()
    mock_cv.assert_awaited_once()


async def test_postprocess_skips_conversion_when_disabled():
    t = _track(cfg=_config(conversion_enabled=False))
    t.download_path = "/dl/album/01 - Song.flac"
    with (
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
        patch("streamrip.media.track.remove_title"),
        patch.object(t, "_convert", new=AsyncMock()) as mock_cv,
        _integrity_ok(),
    ):
        await t.postprocess()
    mock_cv.assert_not_awaited()


# ---------------------------------------------------------------------------
# Track._convert
# ---------------------------------------------------------------------------

CONVERTED_TEMPORARY = "/dl/album/.streamrip-tmp"


def _engine(final_fn: str) -> MagicMock:
    """A converter that runs no ffmpeg but completes its result as the real one."""
    engine = MagicMock(final_fn=final_fn)

    async def convert(finalize):
        await finalize(CONVERTED_TEMPORARY + os.path.splitext(final_fn)[1])

    engine.convert = AsyncMock(side_effect=convert)
    return engine


async def test_convert_calls_engine_and_updates_path():
    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.codec = "MP3"
    cfg.session.conversion.sampling_rate = 44100
    cfg.session.conversion.bit_depth = 16
    t = _track(cfg=cfg)
    t.download_path = "/dl/album/01 - Song.flac"

    engine = _engine("/dl/album/01 - Song.mp3")

    with (
        patch(
            "streamrip.media.track.converter.get",
            return_value=MagicMock(return_value=engine),
        ),
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
    ):
        await t._convert()

    engine.convert.assert_awaited_once()
    assert t.download_path == "/dl/album/01 - Song.mp3"
    # ffmpeg drops fields across a container change (ISRC and lyrics, at
    # least), so the converted file is tagged again, before it is published.
    mock_tag.assert_awaited_once_with(
        f"{CONVERTED_TEMPORARY}.mp3",
        t.meta,
        t.cover_path,
        t.config.session.metadata.exclude,
    )


@pytest.mark.parametrize(
    ("codec", "rate", "expected_arg"),
    [
        ("MP3", 192, "-b:a 192k"),
        ("OPUS", 192, "-b:a 192k"),
        ("FLAC", 192, None),
        # 0 keeps each codec's own default: one rate means something
        # different for MP3, Opus and AAC.
        ("MP3", 0, None),
        ("OPUS", 0, None),
        ("AAC", 0, None),
    ],
)
async def test_convert_passes_lossy_bitrate(codec, rate, expected_arg):
    """[conversion] lossy_bitrate reaches lossy encoders when set, and only them.

    A set value used to be read from the config and dropped. Left at 0, the
    converter falls back to the codec default (ffmpeg_arg=None).
    """
    from streamrip import converter as converter_mod

    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.codec = codec
    cfg.session.conversion.lossy_bitrate = rate
    t = _track(cfg=cfg)
    t.download_path = "/dl/album/01 - Song.flac"

    real_class = converter_mod.get(codec)
    engine = _engine("/dl/album/01 - Song.opus")
    engine_class = MagicMock(return_value=engine)
    engine_class.lossless = real_class.lossless
    engine_class.get_quality_arg = real_class.get_quality_arg

    with (
        patch("streamrip.media.track.converter.get", return_value=engine_class),
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
    ):
        await t._convert()

    assert engine_class.call_args.kwargs["ffmpeg_arg"] == expected_arg


@pytest.mark.parametrize("ext", ["flac", "m4a", "mp3", "aiff", "aif"])
async def test_convert_retags_taggable_containers(ext):
    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.codec = ext.upper()
    cfg.session.conversion.sampling_rate = 44100
    cfg.session.conversion.bit_depth = 16
    t = _track(cfg=cfg)
    t.download_path = "/dl/album/01 - Song.flac"

    engine = _engine(f"/dl/album/01 - Song.{ext}")

    with (
        patch(
            "streamrip.media.track.converter.get",
            return_value=MagicMock(return_value=engine),
        ),
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
    ):
        await t._convert()

    mock_tag.assert_awaited_once()


@pytest.mark.parametrize("ext", ["opus", "ogg"])
async def test_convert_skips_retag_for_untaggable_containers(ext):
    """tag_file() raises on these containers, so _convert must not call it.

    They keep whatever metadata ffmpeg copied during the conversion.
    """
    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.codec = ext.upper()
    cfg.session.conversion.sampling_rate = 44100
    cfg.session.conversion.bit_depth = 16
    t = _track(cfg=cfg)
    t.download_path = "/dl/album/01 - Song.flac"

    engine = _engine(f"/dl/album/01 - Song.{ext}")

    with (
        patch(
            "streamrip.media.track.converter.get",
            return_value=MagicMock(return_value=engine),
        ),
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
    ):
        await t._convert()

    mock_tag.assert_not_awaited()


@pytest.fixture
def fresh_lossy_warnings(monkeypatch):
    """The once-per-pair memory is module state; isolate it per test."""
    monkeypatch.setattr("streamrip.media.track._lossy_to_lossy_warned", set())


def _convert_patches(engine_class):
    engine = engine_class.return_value
    engine.convert = AsyncMock()
    engine.final_fn = "/dl/album/01 - Song.out"
    return (
        patch("streamrip.media.track.converter.get", return_value=engine_class),
        patch("streamrip.media.track.tag_file", new=AsyncMock()),
    )


def _engine_class(lossless):
    cls = MagicMock()
    cls.lossless = lossless
    cls.get_quality_arg = MagicMock(return_value="")
    return cls


async def test_lossy_to_lossy_conversion_warns_once(fresh_lossy_warnings, caplog):
    """MP3 -> Opus is generation loss: warn, but not once per track."""
    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.codec = "OPUS"
    cfg.session.conversion.lossy_bitrate = 0
    engine_class = _engine_class(lossless=False)
    get_patch, tag_patch = _convert_patches(engine_class)

    with get_patch, tag_patch, caplog.at_level("WARNING", logger="streamrip"):
        for _ in range(3):
            t = _track(cfg=cfg)
            t.download_path = "/dl/album/01 - Song.mp3"
            await t._convert()

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "MP3 files to OPUS" in warnings[0].getMessage()


@pytest.mark.parametrize(
    ("source", "lossless_target"),
    [
        ("/dl/album/01 - Song.flac", False),  # FLAC -> Opus: one lossy encode
        ("/dl/album/01 - Song.mp3", True),  # MP3 -> FLAC: nothing lost again
    ],
)
async def test_no_lossy_warning_without_two_lossy_steps(
    fresh_lossy_warnings, caplog, source, lossless_target
):
    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.codec = "FLAC" if lossless_target else "OPUS"
    cfg.session.conversion.lossy_bitrate = 0
    engine_class = _engine_class(lossless=lossless_target)
    get_patch, tag_patch = _convert_patches(engine_class)

    t = _track(cfg=cfg)
    t.download_path = source
    with get_patch, tag_patch, caplog.at_level("WARNING", logger="streamrip"):
        await t._convert()

    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_lossy_warning_is_per_source_and_target(fresh_lossy_warnings, caplog):
    """A different pair is new information and gets its own warning."""
    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.lossy_bitrate = 0
    engine_class = _engine_class(lossless=False)
    get_patch, tag_patch = _convert_patches(engine_class)

    with get_patch, tag_patch, caplog.at_level("WARNING", logger="streamrip"):
        for source, codec in [
            ("/dl/a.mp3", "OPUS"),
            ("/dl/b.mp3", "AAC"),
            ("/dl/c.mp3", "OPUS"),
        ]:
            cfg.session.conversion.codec = codec
            t = _track(cfg=cfg)
            t.download_path = source
            await t._convert()

    messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(messages) == 2
    assert any("to OPUS" in m for m in messages)
    assert any("to AAC" in m for m in messages)


async def test_convert_retag_matches_extension_case_insensitively():
    """An uppercase extension must still be recognised as taggable."""
    cfg = _config(conversion_enabled=True)
    cfg.session.conversion.codec = "AIFF"
    cfg.session.conversion.sampling_rate = 44100
    cfg.session.conversion.bit_depth = 24
    t = _track(cfg=cfg)
    t.download_path = "/dl/album/01 - Song.flac"

    engine = _engine("/dl/album/01 - Song.AIFF")

    with (
        patch(
            "streamrip.media.track.converter.get",
            return_value=MagicMock(return_value=engine),
        ),
        patch("streamrip.media.track.tag_file", new=AsyncMock()) as mock_tag,
    ):
        await t._convert()

    mock_tag.assert_awaited_once()


# ---------------------------------------------------------------------------
# Track.rip
# ---------------------------------------------------------------------------


async def test_rip_calls_lifecycle_methods():
    t = _track()
    with (
        patch.object(t, "preprocess", new=AsyncMock()) as mock_pre,
        patch.object(t, "download", new=AsyncMock()) as mock_dl,
        patch.object(t, "postprocess", new=AsyncMock()) as mock_post,
    ):
        await t.rip()
    mock_pre.assert_awaited_once()
    mock_dl.assert_awaited_once()
    mock_post.assert_awaited_once()


async def test_rip_records_success_in_stats():
    t = _track()
    t.download_path = "/nonexistent/path.flac"
    stats = DownloadStats()
    with (
        patch.object(t, "preprocess", new=AsyncMock()),
        patch.object(t, "download", new=AsyncMock()),
        patch.object(t, "postprocess", new=AsyncMock()),
    ):
        await t.rip(stats)
    assert stats.tracks_downloaded == 1


async def test_rip_records_failure_and_reraises():
    t = _track()
    stats = DownloadStats()
    with patch.object(
        t, "preprocess", new=AsyncMock(side_effect=RuntimeError("disk full"))
    ):
        with pytest.raises(RuntimeError, match="disk full"):
            await t.rip(stats)
    assert stats.tracks_failed == 1


async def test_rip_reraises_without_stats():
    t = _track()
    with patch.object(t, "preprocess", new=AsyncMock(side_effect=RuntimeError("boom"))):
        with pytest.raises(RuntimeError):
            await t.rip()


async def test_rip_dry_run_skips_lifecycle():
    """dry_run=True records success but skips preprocess/download/postprocess."""
    t = _track()
    t.config.session.cli.dry_run = True
    stats = DownloadStats()
    with (
        patch.object(t, "preprocess", new=AsyncMock()) as mock_pre,
        patch.object(t, "download", new=AsyncMock()) as mock_dl,
        patch.object(t, "postprocess", new=AsyncMock()) as mock_post,
    ):
        await t.rip(stats)
    mock_pre.assert_not_awaited()
    mock_dl.assert_not_awaited()
    mock_post.assert_not_awaited()
    assert stats.tracks_downloaded == 1


async def test_rip_dry_run_no_stats():
    """dry_run=True with stats=None completes without error."""
    t = _track()
    t.config.session.cli.dry_run = True
    with (
        patch.object(t, "preprocess", new=AsyncMock()),
        patch.object(t, "download", new=AsyncMock()),
        patch.object(t, "postprocess", new=AsyncMock()),
    ):
        await t.rip()


# ---------------------------------------------------------------------------
# PendingTrack.resolve
# ---------------------------------------------------------------------------


def _pending_track(downloaded=False, disc_subdirectories=False):
    client = MagicMock()
    client.source = "deezer"
    client.get_metadata = AsyncMock(return_value={"id": "42", "title": "Song"})
    client.get_downloadable = AsyncMock(return_value=_downloadable())

    album = MagicMock()
    album.disctotal = 1

    return PendingTrack(
        id="42",
        album=album,
        client=client,
        config=_config(disc_subdirectories=disc_subdirectories),
        folder="/dl/album",
        db=_db(downloaded=downloaded),
        cover_path="/cover.jpg",
    )


async def test_pending_track_skips_if_downloaded():
    pt = _pending_track(downloaded=True)
    assert await pt.resolve() is None
    pt.client.get_metadata.assert_not_called()


async def test_pending_track_returns_none_on_get_metadata_non_streamable():
    pt = _pending_track()
    pt.client.get_metadata = AsyncMock(side_effect=NonStreamableError("geo"))
    assert await pt.resolve() is None


async def test_pending_track_returns_none_on_metadata_exception():
    pt = _pending_track()
    with patch(
        "streamrip.media.track.TrackMetadata.from_resp",
        side_effect=ValueError("bad resp"),
    ):
        assert await pt.resolve() is None


async def test_pending_track_records_failure_on_get_metadata_non_streamable():
    """A track that dies in resolve() leaves no file and no downloads row, so
    without a failed row it just goes missing with nothing left to retry."""
    pt = _pending_track()
    pt.client.get_metadata = AsyncMock(side_effect=NonStreamableError("geo"))
    await pt.resolve()
    pt.db.set_failed.assert_called_once_with("deezer", "track", "42")


async def test_pending_track_records_failure_on_metadata_exception():
    pt = _pending_track()
    with patch(
        "streamrip.media.track.TrackMetadata.from_resp", side_effect=ValueError("bad")
    ):
        await pt.resolve()
    pt.db.set_failed.assert_called_once_with("deezer", "track", "42")


async def test_pending_track_records_failure_on_downloadable_non_streamable():
    pt = _pending_track()
    pt.client.get_downloadable = AsyncMock(side_effect=NonStreamableError("no url"))
    await pt.resolve()
    pt.db.set_failed.assert_called_once_with("deezer", "track", "42")


async def test_pending_track_does_not_record_failure_when_already_downloaded():
    """Skipping an already-downloaded track is not a failure."""
    pt = _pending_track(downloaded=True)
    assert await pt.resolve() is None
    pt.db.set_failed.assert_not_called()


async def test_pending_track_returns_none_when_meta_is_none():
    pt = _pending_track()
    with patch("streamrip.media.track.TrackMetadata.from_resp", return_value=None):
        result = await pt.resolve()
    assert result is None
    pt.db.set_failed.assert_called_once()


async def test_pending_track_returns_none_on_downloadable_non_streamable():
    pt = _pending_track()
    pt.client.get_downloadable = AsyncMock(side_effect=NonStreamableError("no dl"))
    with patch(
        "streamrip.media.track.TrackMetadata.from_resp",
        return_value=MagicMock(tracknumber=1),
    ):
        assert await pt.resolve() is None


async def test_pending_track_returns_track():
    pt = _pending_track()
    with patch(
        "streamrip.media.track.TrackMetadata.from_resp", return_value=MagicMock()
    ):
        result = await pt.resolve()
    assert isinstance(result, Track)
    assert result.folder == "/dl/album"


async def test_pending_track_disc_subdirectory():
    pt = _pending_track(disc_subdirectories=True)
    pt.album.disctotal = 3
    meta = MagicMock()
    meta.discnumber = 2
    with patch("streamrip.media.track.TrackMetadata.from_resp", return_value=meta):
        result = await pt.resolve()
    assert result.folder == "/dl/album/Disc 2"


async def test_pending_track_no_disc_folder_when_single_disc():
    pt = _pending_track(disc_subdirectories=True)
    pt.album.disctotal = 1
    with patch(
        "streamrip.media.track.TrackMetadata.from_resp", return_value=MagicMock()
    ):
        result = await pt.resolve()
    assert result.folder == "/dl/album"


# ---------------------------------------------------------------------------
# PendingSingle.resolve
# ---------------------------------------------------------------------------


def _pending_single(downloaded=False, add_singles_to_folder=True, source="deezer"):
    client = MagicMock()
    client.source = source
    client.max_account_quality = MagicMock(return_value=None)  # rights unknown
    client.session = MagicMock()
    client.get_metadata = AsyncMock(return_value={"id": "1", "title": "Song"})
    client.get_downloadable = AsyncMock(return_value=_downloadable())

    cfg = _config(add_singles_to_folder=add_singles_to_folder)
    setattr(cfg.session, source, MagicMock(quality=2))

    return PendingSingle(
        id="1", client=client, config=cfg, db=_db(downloaded=downloaded)
    )


async def test_pending_single_skips_if_downloaded():
    ps = _pending_single(downloaded=True)
    assert await ps.resolve() is None
    ps.client.get_metadata.assert_not_called()


async def test_pending_single_records_failure_on_get_metadata_non_streamable():
    ps = _pending_single()
    ps.client.get_metadata = AsyncMock(side_effect=NonStreamableError("geo"))
    await ps.resolve()
    ps.db.set_failed.assert_called_once_with("deezer", "track", "1")


async def test_pending_single_records_failure_on_album_metadata_exception():
    ps = _pending_single()
    with patch(
        "streamrip.media.track.AlbumMetadata.from_track_resp",
        side_effect=ValueError("bad"),
    ):
        await ps.resolve()
    ps.db.set_failed.assert_called_once_with("deezer", "track", "1")


async def test_pending_single_records_failure_on_track_metadata_exception():
    ps = _pending_single()
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp",
            return_value=MagicMock(),
        ),
        patch(
            "streamrip.media.track.TrackMetadata.from_resp",
            side_effect=ValueError("bad"),
        ),
    ):
        await ps.resolve()
    ps.db.set_failed.assert_called_once_with("deezer", "track", "1")


async def test_pending_single_does_not_record_failure_when_already_downloaded():
    ps = _pending_single(downloaded=True)
    assert await ps.resolve() is None
    ps.db.set_failed.assert_not_called()


async def test_pending_single_returns_none_on_metadata_non_streamable():
    ps = _pending_single()
    ps.client.get_metadata = AsyncMock(side_effect=NonStreamableError("geo"))
    assert await ps.resolve() is None


async def test_pending_single_returns_none_on_album_exception():
    ps = _pending_single()
    with patch(
        "streamrip.media.track.AlbumMetadata.from_track_resp",
        side_effect=ValueError("bad"),
    ):
        assert await ps.resolve() is None


async def test_pending_single_returns_none_when_album_is_none():
    ps = _pending_single()
    with patch(
        "streamrip.media.track.AlbumMetadata.from_track_resp", return_value=None
    ):
        result = await ps.resolve()
    assert result is None
    ps.db.set_failed.assert_called_once()


async def test_pending_single_returns_none_on_track_meta_exception():
    ps = _pending_single()
    album = MagicMock()
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp", return_value=album
        ),
        patch(
            "streamrip.media.track.TrackMetadata.from_resp",
            side_effect=ValueError("bad"),
        ),
    ):
        assert await ps.resolve() is None


async def test_pending_single_returns_none_when_track_meta_is_none():
    ps = _pending_single()
    album = MagicMock()
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp", return_value=album
        ),
        patch("streamrip.media.track.TrackMetadata.from_resp", return_value=None),
    ):
        result = await ps.resolve()
    assert result is None
    ps.db.set_failed.assert_called_once()


async def test_pending_single_returns_track_with_is_single():
    ps = _pending_single()
    album = MagicMock()
    album.info.quality = 2
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp", return_value=album
        ),
        patch(
            "streamrip.media.track.TrackMetadata.from_resp", return_value=MagicMock()
        ),
        patch(
            "streamrip.media.track.download_embed_cover",
            new=AsyncMock(return_value="/cover.jpg"),
        ),
        patch("streamrip.media.track.os.makedirs"),
    ):
        result = await ps.resolve()
    assert isinstance(result, Track)
    assert result.is_single is True


async def test_pending_single_does_not_fetch_cover_when_downloadable_fails():
    """An unstreamable single must not pull its cover.

    `rip repair` over hundreds of still-failing tracks used to download a cover
    for each one because the cover fetch ran concurrently with (and was not
    cancelled by) a failing get_downloadable.
    """
    ps = _pending_single()
    ps.client.get_downloadable = AsyncMock(side_effect=NonStreamableError("no url"))
    album = MagicMock()
    album.info.quality = 2
    cover = AsyncMock(return_value="/cover.jpg")
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp", return_value=album
        ),
        patch(
            "streamrip.media.track.TrackMetadata.from_resp", return_value=MagicMock()
        ),
        patch("streamrip.media.track.download_embed_cover", new=cover),
        patch("streamrip.media.track.os.makedirs"),
    ):
        result = await ps.resolve()
    assert result is None
    cover.assert_not_called()
    ps.db.set_failed.assert_called_once_with("deezer", "track", "1")


async def test_pending_single_uses_parent_folder_when_add_singles_to_folder_false():
    ps = _pending_single(add_singles_to_folder=False)
    album = MagicMock()
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp", return_value=album
        ),
        patch(
            "streamrip.media.track.TrackMetadata.from_resp", return_value=MagicMock()
        ),
        patch(
            "streamrip.media.track.download_embed_cover",
            new=AsyncMock(return_value=None),
        ),
        patch("streamrip.media.track.os.makedirs"),
    ):
        result = await ps.resolve()
    assert result.folder == "/dl"


async def test_pending_single_uses_format_folder_when_add_singles_to_folder():
    ps = _pending_single(add_singles_to_folder=True)
    album = MagicMock()
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp", return_value=album
        ),
        patch(
            "streamrip.media.track.TrackMetadata.from_resp", return_value=MagicMock()
        ),
        patch(
            "streamrip.media.track.download_embed_cover",
            new=AsyncMock(return_value=None),
        ),
        patch("streamrip.media.track.os.makedirs"),
        patch.object(ps, "_format_folder", return_value="/dl/Artist/Album") as mock_ff,
    ):
        result = await ps.resolve()
    mock_ff.assert_called_once_with(album)
    assert result.folder == "/dl/Artist/Album"


# ---------------------------------------------------------------------------
# PendingSingle._format_folder
# ---------------------------------------------------------------------------


def test_format_folder_no_source_subdirectory():
    ps = _pending_single()
    ps.config.session.downloads.folder = "/dl"
    ps.config.session.downloads.source_subdirectories = False
    ps.config.session.get_source.return_value.quality = 2

    meta = MagicMock()
    meta.info.quality = 2
    meta.format_folder_path = MagicMock(return_value="Artist/Album")

    result = ps._format_folder(meta)
    assert result == "/dl/Artist/Album"


def test_format_folder_with_source_subdirectory():
    ps = _pending_single(source="qobuz")
    ps.config.session.downloads.folder = "/dl"
    ps.config.session.downloads.source_subdirectories = True
    ps.config.session.get_source.return_value.quality = 3

    meta = MagicMock()
    meta.info.quality = 2
    meta.format_folder_path = MagicMock(return_value="Artist/Album")

    result = ps._format_folder(meta)
    assert result == "/dl/Qobuz/Artist/Album"


def test_format_folder_clips_quality_to_meta():
    ps = _pending_single()
    ps.config.session.downloads.folder = "/dl"
    ps.config.session.downloads.source_subdirectories = False
    ps.config.session.get_source.return_value.quality = 5

    meta = MagicMock()
    meta.info.quality = 1
    meta.format_folder_path = MagicMock(return_value="Artist/Album")

    ps._format_folder(meta)
    meta.format_folder_path.assert_called_once_with(
        ps.config.session.filepaths.folder_format, 1, None
    )


# ---------------------------------------------------------------------------
# Every failure is recorded, so `rip repair` can retry it
# ---------------------------------------------------------------------------


async def test_download_survives_a_failing_size_request():
    """size() may issue a HEAD; it only feeds the progress bar."""
    t = _track()
    t.downloadable.size = AsyncMock(side_effect=OSError("HEAD 503"))

    with (
        patch(
            "streamrip.media.track.global_download_semaphore",
            return_value=_async_cm(),
        ),
        patch(
            "streamrip.media.track.get_progress_callback", return_value=_sync_cm()
        ) as progress,
    ):
        await t.download()

    t.downloadable.download.assert_awaited_once()
    assert progress.call_args.args[1] == 0
    t.db.set_failed.assert_not_called()


@pytest.mark.parametrize("phase", ["preprocess", "postprocess"])
async def test_rip_records_unforeseen_failures(phase):
    t = _track()
    stats = DownloadStats()
    phases = {
        name: AsyncMock(side_effect=OSError("boom") if name == phase else None)
        for name in ("preprocess", "download", "postprocess")
    }

    with patch.multiple(Track, **phases):
        with pytest.raises(OSError, match="boom"):
            await t.rip(stats)

    t.db.set_failed.assert_called_once_with("deezer", "track", "track-42")
    t.db.set_downloaded.assert_not_called()
    assert stats.tracks_failed == 1


async def test_rip_records_a_tagging_failure():
    t = _track()

    with (
        patch.multiple(Track, preprocess=AsyncMock(), download=AsyncMock()),
        patch("streamrip.media.track.check_integrity", return_value=(True, "")),
        patch(
            "streamrip.media.track.tag_file",
            AsyncMock(side_effect=Exception("Cover art too big for FLAC")),
        ),
        pytest.raises(Exception, match="too big"),
    ):
        await t.rip()

    t.db.set_failed.assert_called_once_with("deezer", "track", "track-42")
    t.db.set_downloaded.assert_not_called()


@pytest.mark.parametrize("failing", ["get_metadata", "get_downloadable"])
@pytest.mark.parametrize("kind", ["album track", "single"])
async def test_resolve_records_network_errors(kind, failing):
    """Only NonStreamableError used to be recorded, not a dropped connection."""
    client = MagicMock(source="deezer")
    client.get_metadata = AsyncMock(return_value={})
    client.get_downloadable = AsyncMock(return_value=_downloadable())
    setattr(client, failing, AsyncMock(side_effect=OSError("connection reset")))
    config, db = _config(), _db()
    config.session.deezer.quality = 2
    pending = (
        PendingSingle("7", client, config, db)
        if kind == "single"
        else PendingTrack("7", MagicMock(), client, config, "/dl", db, None)
    )

    with (
        patch("streamrip.media.track.AlbumMetadata"),
        patch("streamrip.media.track.TrackMetadata"),
    ):
        assert await pending.resolve() is None

    db.set_failed.assert_called_once_with("deezer", "track", "7")


async def test_pending_single_records_a_folder_that_cannot_be_created():
    """It was only logged, so `rip repair` had nothing to retry."""
    ps = _pending_single()
    with (
        patch(
            "streamrip.media.track.AlbumMetadata.from_track_resp",
            return_value=MagicMock(),
        ),
        patch(
            "streamrip.media.track.TrackMetadata.from_resp", return_value=MagicMock()
        ),
        patch.object(PendingSingle, "_format_folder", return_value="/dl/album"),
        patch("streamrip.media.track.os.makedirs", side_effect=PermissionError),
    ):
        assert await ps.resolve() is None
    ps.db.set_failed.assert_called_once_with("deezer", "track", "1")
