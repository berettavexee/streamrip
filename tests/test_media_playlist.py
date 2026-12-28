"""Tests for streamrip/media/playlist.py."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from streamrip.exceptions import NonStreamableError
from streamrip.media.media import DownloadStats
from streamrip.media.playlist import (
    PendingPlaylist,
    PendingPlaylistTrack,
    Playlist,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _db(downloaded=False):
    db = MagicMock()
    db.downloaded.return_value = downloaded
    return db


def _client(source="deezer"):
    c = MagicMock()
    c.source = source
    c.session = MagicMock()
    c.get_track_for_playlist = AsyncMock(return_value={"id": "1", "title": "T"})

    # By default the served downloadable id matches the requested id (no geoblock
    # fallback), so resolve() doesn't take the metadata-refetch path.
    async def _mk_downloadable(item_id, _quality):
        d = MagicMock()
        d.id = str(item_id)
        return d

    c.get_downloadable = AsyncMock(side_effect=_mk_downloadable)
    c.get_metadata = AsyncMock(return_value={})
    c.search = AsyncMock(return_value=[])
    return c


def _config(renumber=False, set_to_album=False, progress_bars=False, max_tracks=0):
    cfg = MagicMock()
    cfg.session.metadata.renumber_playlist_tracks = renumber
    cfg.session.metadata.set_playlist_to_album = set_to_album
    cfg.session.cli.progress_bars = progress_bars
    cfg.session.cli.dry_run = False
    cfg.session.cli.max_tracks = max_tracks
    cfg.session.downloads.folder = "/dl"
    cfg.session.artwork = MagicMock()
    cfg.session.downloads.verify_ssl = True
    cfg.session.get_source.return_value.quality = 2
    return cfg


def _ppt(track_id="42", downloaded=False):
    return PendingPlaylistTrack(
        id=track_id,
        client=_client(),
        config=_config(),
        folder="/dl/playlist",
        playlist_name="My Playlist",
        position=1,
        db=_db(downloaded=downloaded),
    )


def _pending_track_mock(resolve_result=None):
    pt = MagicMock()
    pt.id = "x"
    pt.resolve = AsyncMock(return_value=resolve_result)
    return pt


def _track_mock():
    t = MagicMock()
    t.rip = AsyncMock()
    return t


def _playlist(tracks=None):
    return Playlist(
        name="Test Playlist",
        config=_config(),
        client=_client(),
        tracks=tracks or [],
    )


# ---------------------------------------------------------------------------
# Playlist.preprocess / postprocess
# ---------------------------------------------------------------------------


async def test_playlist_preprocess_adds_title(mocker):
    mock_add = mocker.patch("streamrip.media.playlist.progress.add_title")
    await _playlist().preprocess()
    mock_add.assert_called_once_with("Test Playlist")


async def test_playlist_postprocess_removes_title(mocker):
    mock_remove = mocker.patch("streamrip.media.playlist.progress.remove_title")
    await _playlist().postprocess()
    mock_remove.assert_called_once_with("Test Playlist")


# ---------------------------------------------------------------------------
# Playlist.download
# ---------------------------------------------------------------------------


async def test_playlist_download_empty_tracks():
    await _playlist([]).download()  # must not raise (early return)


async def test_playlist_download_rips_tracks():
    track = _track_mock()
    pt = _pending_track_mock(track)
    pl = _playlist([pt])
    await pl.download()
    track.rip.assert_awaited_once()


async def test_playlist_download_skips_none_resolved():
    pt = _pending_track_mock(None)
    pl = _playlist([pt])
    await pl.download()  # must not raise


async def test_playlist_download_catches_safe_resolve_exception(caplog):
    pt = MagicMock()
    pt.id = "bad"
    pt.resolve = AsyncMock(side_effect=RuntimeError("boom"))
    pl = _playlist([pt])
    await pl.download()
    assert "Error resolving track" in caplog.text


async def test_playlist_download_catches_rip_exception(caplog):
    track = _track_mock()
    track.rip = AsyncMock(side_effect=RuntimeError("disk full"))
    pt = _pending_track_mock(track)
    pl = _playlist([pt])
    await pl.download()
    assert "Error downloading track" in caplog.text


async def test_playlist_download_multiple_batches():
    """More than 20 tracks triggers multi-batch pipelining."""
    tracks = [_track_mock() for _ in range(25)]
    pts = [_pending_track_mock(t) for t in tracks]
    pl = _playlist(pts)
    await pl.download()
    for t in tracks:
        t.rip.assert_awaited_once()


async def test_playlist_download_passes_stats():
    track = _track_mock()
    stats = DownloadStats()
    pl = _playlist([_pending_track_mock(track)])
    await pl.download(stats)
    track.rip.assert_awaited_once_with(stats)


# ---------------------------------------------------------------------------
# PendingPlaylistTrack.resolve — skip if already downloaded
# ---------------------------------------------------------------------------


async def test_ppt_resolve_skips_if_downloaded():
    ppt = _ppt(downloaded=True)
    result = await ppt.resolve()
    assert result is None
    ppt.client.get_track_for_playlist.assert_not_called()


# ---------------------------------------------------------------------------
# PendingPlaylistTrack.resolve — error branches
# ---------------------------------------------------------------------------


async def test_ppt_resolve_returns_none_on_non_streamable():
    ppt = _ppt()
    ppt.client.get_track_for_playlist = AsyncMock(side_effect=NonStreamableError("geo"))
    result = await ppt.resolve()
    assert result is None


async def test_ppt_resolve_records_failure_on_non_streamable():
    """Nothing else records this track: no file, no downloads row. Without a
    failed row it disappears from the playlist with nothing left to retry."""
    ppt = _ppt()
    ppt.client.get_track_for_playlist = AsyncMock(side_effect=NonStreamableError("geo"))
    await ppt.resolve()
    ppt.db.set_failed.assert_called_once_with("deezer", "track", "42")


async def test_ppt_resolve_does_not_record_failure_when_already_downloaded():
    ppt = _ppt(downloaded=True)
    assert await ppt.resolve() is None
    ppt.db.set_failed.assert_not_called()


async def test_ppt_resolve_returns_none_when_album_is_none():
    ppt = _ppt()
    with patch(
        "streamrip.media.playlist.AlbumMetadata.from_track_resp", return_value=None
    ):
        result = await ppt.resolve()
    assert result is None
    ppt.db.set_failed.assert_called_once()


async def test_ppt_resolve_returns_none_when_track_meta_is_none():
    ppt = _ppt()
    with (
        patch(
            "streamrip.media.playlist.AlbumMetadata.from_track_resp",
            return_value=MagicMock(),
        ),
        patch("streamrip.media.playlist.TrackMetadata.from_resp", return_value=None),
    ):
        result = await ppt.resolve()
    assert result is None
    ppt.db.set_failed.assert_called_once()


async def test_ppt_resolve_returns_none_on_download_non_streamable():
    ppt = _ppt()
    album_meta = MagicMock()
    track_meta = MagicMock()
    with (
        patch(
            "streamrip.media.playlist.AlbumMetadata.from_track_resp",
            return_value=album_meta,
        ),
        patch(
            "streamrip.media.playlist.TrackMetadata.from_resp", return_value=track_meta
        ),
        patch(
            "streamrip.media.playlist.download_embed_cover", new=AsyncMock()
        ) as mock_cover,
    ):
        ppt.client.get_downloadable = AsyncMock(
            side_effect=NonStreamableError("no download")
        )
        result = await ppt.resolve()
    assert result is None
    ppt.db.set_failed.assert_called_once()
    mock_cover.assert_not_awaited()  # no cover for a track that will not download


# ---------------------------------------------------------------------------
# PendingPlaylistTrack.resolve — happy path + config flags
# ---------------------------------------------------------------------------


async def test_ppt_resolve_returns_track():
    ppt = _ppt()
    album_meta = MagicMock()
    track_meta = MagicMock()
    with (
        patch(
            "streamrip.media.playlist.AlbumMetadata.from_track_resp",
            return_value=album_meta,
        ),
        patch(
            "streamrip.media.playlist.TrackMetadata.from_resp", return_value=track_meta
        ),
        patch(
            "streamrip.media.playlist.download_embed_cover",
            new=AsyncMock(return_value="/cover.jpg"),
        ),
        patch("streamrip.media.playlist.Track") as mock_track,
    ):
        result = await ppt.resolve()

    assert result is mock_track.return_value


async def test_ppt_resolve_uses_fallback_metadata_on_geoblock():
    """When the served track id differs from the requested one (geoblock
    fallback), album/meta/cover are rebuilt from the served track — the requested
    track's cover is a placeholder for the geoblocked release."""
    client = _client()

    # get_downloadable returns a downloadable whose id is the fallback track.
    async def _served_fallback(_item_id, _quality):
        d = MagicMock()
        d.id = "999"  # differs from requested "42"
        return d

    client.get_downloadable = AsyncMock(side_effect=_served_fallback)

    orig_album, orig_meta = MagicMock(name="orig_album"), MagicMock(name="orig_meta")
    fb_album, fb_meta = MagicMock(name="fb_album"), MagicMock(name="fb_meta")
    album_by_resp = {"orig": orig_album, "fb": fb_album}

    # First get_track_for_playlist call = original ("42"), second = fallback ("999")
    client.get_track_for_playlist = AsyncMock(
        side_effect=[{"tag": "orig"}, {"tag": "fb"}]
    )

    ppt = PendingPlaylistTrack(
        id="42",
        client=client,
        config=_config(),
        folder="/dl",
        playlist_name="PL",
        position=1,
        db=_db(),
    )

    with (
        patch(
            "streamrip.media.playlist.AlbumMetadata.from_track_resp",
            side_effect=lambda resp, _src: album_by_resp[resp["tag"]],
        ),
        patch(
            "streamrip.media.playlist.TrackMetadata.from_resp",
            side_effect=lambda album, _src, resp: (
                fb_meta if album is fb_album else orig_meta
            ),
        ),
        patch(
            "streamrip.media.playlist.download_embed_cover",
            new=AsyncMock(return_value="/fb_cover.jpg"),
        ) as mock_cover,
        patch("streamrip.media.playlist.Track") as mock_track,
    ):
        await ppt.resolve()

    # The Track was built with the fallback metadata and fallback cover.
    args, _ = mock_track.call_args
    assert args[0] is fb_meta  # meta
    # ...but under the playlist entry's id: the databases and the "already
    # downloaded" check know that one, and every re-run re-downloaded it.
    assert fb_meta.info.id == "42"
    assert args[4] == "/fb_cover.jpg"  # embedded_cover_path
    # Fallback metadata was fetched for the served id.
    client.get_track_for_playlist.assert_any_await("999")
    # Only the served track's cover is fetched. The requested release's cover
    # -- Deezer's grey placeholder for a geoblocked or delisted release -- used
    # to be downloaded too, alongside get_downloadable, then discarded.
    assert mock_cover.await_count == 1
    assert mock_cover.await_args.args[2] is fb_album.covers


async def test_ppt_resolve_renumbers_track():
    cfg = _config(renumber=True)
    ppt = PendingPlaylistTrack(
        id="1",
        client=_client(),
        config=cfg,
        folder="/dl",
        playlist_name="PL",
        position=7,
        db=_db(),
    )
    track_meta = MagicMock()
    with (
        patch(
            "streamrip.media.playlist.AlbumMetadata.from_track_resp",
            return_value=MagicMock(),
        ),
        patch(
            "streamrip.media.playlist.TrackMetadata.from_resp", return_value=track_meta
        ),
        patch(
            "streamrip.media.playlist.download_embed_cover",
            new=AsyncMock(return_value=None),
        ),
        patch("streamrip.media.playlist.Track"),
    ):
        await ppt.resolve()

    assert track_meta.tracknumber == 7


async def test_ppt_resolve_sets_playlist_to_album():
    cfg = _config(set_to_album=True)
    ppt = PendingPlaylistTrack(
        id="1",
        client=_client(),
        config=cfg,
        folder="/dl",
        playlist_name="Best Of",
        position=1,
        db=_db(),
    )
    album_meta = MagicMock()
    with (
        patch(
            "streamrip.media.playlist.AlbumMetadata.from_track_resp",
            return_value=album_meta,
        ),
        patch(
            "streamrip.media.playlist.TrackMetadata.from_resp", return_value=MagicMock()
        ),
        patch(
            "streamrip.media.playlist.download_embed_cover",
            new=AsyncMock(return_value=None),
        ),
        patch("streamrip.media.playlist.Track"),
    ):
        await ppt.resolve()

    assert album_meta.album == "Best Of"


# ---------------------------------------------------------------------------
# PendingPlaylist.resolve
# ---------------------------------------------------------------------------


async def test_pending_playlist_resolve_returns_none_on_non_streamable():
    pp = PendingPlaylist(id="1", client=_client(), config=_config(), db=_db())
    pp.client.get_metadata = AsyncMock(side_effect=NonStreamableError("geo"))
    assert await pp.resolve() is None


async def test_pending_playlist_resolve_returns_none_on_meta_error():
    pp = PendingPlaylist(id="1", client=_client(), config=_config(), db=_db())
    with patch(
        "streamrip.media.playlist.PlaylistMetadata.from_resp",
        side_effect=ValueError("bad"),
    ):
        assert await pp.resolve() is None


async def test_pending_playlist_resolve_returns_playlist():
    pp = PendingPlaylist(id="1", client=_client(), config=_config(), db=_db())
    meta = MagicMock()
    meta.name = "Hot Tracks"
    meta.ids.return_value = ["t1", "t2"]
    with (
        patch("streamrip.media.playlist.PlaylistMetadata.from_resp", return_value=meta),
        patch("streamrip.media.playlist.clean_filepath", side_effect=lambda x: x),
        patch("streamrip.media.playlist.clean_filename", side_effect=lambda x: x),
    ):
        result = await pp.resolve()

    assert isinstance(result, Playlist)
    assert result.name == "Hot Tracks"
    assert len(result.tracks) == 2


async def _resolve_with(max_tracks, ids, name="Hot Tracks"):
    """Resolve a playlist of *ids* under a --max-tracks cap of *max_tracks*."""
    pp = PendingPlaylist(
        id="1", client=_client(), config=_config(max_tracks=max_tracks), db=_db()
    )
    meta = MagicMock()
    meta.name = name
    meta.ids.return_value = list(ids)
    with (
        patch("streamrip.media.playlist.PlaylistMetadata.from_resp", return_value=meta),
        patch("streamrip.media.playlist.clean_filepath", side_effect=lambda x: x),
        patch("streamrip.media.playlist.clean_filename", side_effect=lambda x: x),
    ):
        return await pp.resolve()


async def test_pending_playlist_caps_tracks_at_max_tracks():
    """Loved tracks and artist top tracks resolve as playlists too, so this
    single cap covers all three."""
    result = await _resolve_with(2, ["t1", "t2", "t3", "t4", "t5"])

    assert len(result.tracks) == 2
    assert [t.id for t in result.tracks] == ["t1", "t2"]


async def test_pending_playlist_max_tracks_keeps_positions_contiguous():
    """Positions number the kept tracks, not their rank in the full list."""
    result = await _resolve_with(3, ["t1", "t2", "t3", "t4"])

    assert [t.position for t in result.tracks] == [1, 2, 3]


async def test_pending_playlist_max_tracks_zero_means_no_limit():
    result = await _resolve_with(0, [f"t{i}" for i in range(120)])

    assert len(result.tracks) == 120


async def test_pending_playlist_max_tracks_above_length_keeps_everything():
    result = await _resolve_with(50, ["t1", "t2"])

    assert len(result.tracks) == 2


async def test_pending_playlist_max_tracks_logs_when_truncating(caplog):
    with caplog.at_level(logging.INFO, logger="streamrip"):
        await _resolve_with(2, ["t1", "t2", "t3"], name="Loved Tracks")

    assert any(
        "Limiting 'Loved Tracks' to the first 2 of 3 tracks" in r.message
        for r in caplog.records
    )


async def test_pending_playlist_max_tracks_silent_when_not_truncating(caplog):
    with caplog.at_level(logging.INFO, logger="streamrip"):
        await _resolve_with(50, ["t1", "t2"])

    assert not any("Limiting" in r.message for r in caplog.records)


@pytest.mark.parametrize("failing", ["fetch", "metadata", "downloadable"])
async def test_playlist_track_records_unexpected_errors(failing):
    """A network or parsing error must leave a trace for `rip repair`."""
    from streamrip.media.playlist import PendingPlaylistTrack

    error = OSError("connection reset")
    client = MagicMock(source="deezer")
    client.get_track_for_playlist = AsyncMock(
        return_value={}, side_effect=error if failing == "fetch" else None
    )
    client.get_downloadable = AsyncMock(side_effect=error)
    db = MagicMock()
    db.downloaded.return_value = False
    pending = PendingPlaylistTrack("7", client, MagicMock(), "/dl", "PL", 1, db)

    with (
        patch("streamrip.media.playlist.AlbumMetadata") as album,
        patch("streamrip.media.playlist.TrackMetadata"),
    ):
        if failing == "metadata":
            album.from_track_resp.side_effect = KeyError("title")
        assert await pending.resolve() is None

    db.set_failed.assert_called_once_with("deezer", "track", "7")
