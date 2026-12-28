"""Tests for streamrip/metadata/playlist.py."""

from unittest.mock import MagicMock, patch

import pytest

from streamrip.metadata.playlist import (
    PlaylistMetadata,
)

# ---------------------------------------------------------------------------
# PlaylistMetadata.from_deezer
# ---------------------------------------------------------------------------


def test_from_deezer_name_and_ids():
    resp = {
        "title": "Deezer Hits",
        "tracks": [{"id": 111}, {"id": 222}, {"id": 333}],
    }
    meta = PlaylistMetadata.from_deezer(resp)
    assert meta.name == "Deezer Hits"
    assert meta.tracks == ["111", "222", "333"]


def test_from_deezer_empty_tracks():
    resp = {"title": "Empty", "tracks": []}
    meta = PlaylistMetadata.from_deezer(resp)
    assert meta.name == "Empty"
    assert meta.tracks == []


# ---------------------------------------------------------------------------
# PlaylistMetadata.from_tidal
# ---------------------------------------------------------------------------


def test_from_tidal_name_and_ids():
    resp = {
        "title": "Tidal Mix",
        "tracks": [{"id": 10}, {"id": 20}],
    }
    meta = PlaylistMetadata.from_tidal(resp)
    assert meta.name == "Tidal Mix"
    assert meta.tracks == ["10", "20"]


def test_from_tidal_empty_tracks():
    resp = {"title": "Empty", "tracks": []}
    meta = PlaylistMetadata.from_tidal(resp)
    assert meta.tracks == []


# ---------------------------------------------------------------------------
# PlaylistMetadata.from_qobuz
# ---------------------------------------------------------------------------


def test_from_qobuz_builds_track_list():
    qobuz_track = {"album": {"id": "a1"}, "id": "t1"}
    resp = {"name": "Qobuz Picks", "tracks": {"items": [qobuz_track, qobuz_track]}}

    album_meta = MagicMock()
    track_meta = MagicMock()

    with (
        patch(
            "streamrip.metadata.playlist.AlbumMetadata.from_qobuz",
            return_value=album_meta,
        ),
        patch(
            "streamrip.metadata.playlist.TrackMetadata.from_qobuz",
            return_value=track_meta,
        ),
    ):
        meta = PlaylistMetadata.from_qobuz(resp)

    assert meta.name == "Qobuz Picks"
    assert meta.tracks == [track_meta, track_meta]


def test_from_qobuz_skips_unavailable_tracks(caplog):
    qobuz_track = {"album": {}, "id": "t1"}
    resp = {"name": "PL", "tracks": {"items": [qobuz_track]}}

    with (
        patch(
            "streamrip.metadata.playlist.AlbumMetadata.from_qobuz",
            return_value=MagicMock(),
        ),
        patch(
            "streamrip.metadata.playlist.TrackMetadata.from_qobuz", return_value=None
        ),
    ):
        meta = PlaylistMetadata.from_qobuz(resp)

    assert meta.tracks == []
    assert "not available for stream" in caplog.text


def test_from_qobuz_empty_items():
    resp = {"name": "Empty", "tracks": {"items": []}}
    with (
        patch("streamrip.metadata.playlist.AlbumMetadata.from_qobuz"),
        patch("streamrip.metadata.playlist.TrackMetadata.from_qobuz"),
    ):
        meta = PlaylistMetadata.from_qobuz(resp)
    assert meta.tracks == []


# ---------------------------------------------------------------------------
# PlaylistMetadata.from_resp dispatch
# ---------------------------------------------------------------------------


def test_from_resp_dispatches_deezer():
    resp = {"title": "D", "tracks": [{"id": 1}]}
    meta = PlaylistMetadata.from_resp(resp, "deezer")
    assert meta.name == "D"


def test_from_resp_dispatches_tidal():
    resp = {"title": "T", "tracks": [{"id": 2}]}
    meta = PlaylistMetadata.from_resp(resp, "tidal")
    assert meta.name == "T"


def test_from_qobuz_falls_back_to_track_ids():
    """playlist/get returns an always-empty tracks.items since July 2026, with
    the ids under the track_ids extra (upstream #1012). It used to resolve to
    0 tracks and exit without an error."""
    resp = {"name": "PL", "tracks": {"items": []}, "track_ids": [5, 6, 7]}
    meta = PlaylistMetadata.from_qobuz(resp)
    assert meta.ids() == ["5", "6", "7"]


def test_from_qobuz_without_tracks_or_ids_is_empty():
    meta = PlaylistMetadata.from_qobuz({"name": "PL"})
    assert meta.tracks == []


def test_from_resp_dispatches_qobuz():
    resp = {"name": "Q", "tracks": {"items": []}}
    with (
        patch("streamrip.metadata.playlist.AlbumMetadata.from_qobuz"),
        patch("streamrip.metadata.playlist.TrackMetadata.from_qobuz"),
    ):
        meta = PlaylistMetadata.from_resp(resp, "qobuz")
    assert meta.name == "Q"


def test_from_resp_raises_on_unknown_source():
    with pytest.raises(NotImplementedError):
        PlaylistMetadata.from_resp({}, "unknown")


# ---------------------------------------------------------------------------
# PlaylistMetadata.ids
# ---------------------------------------------------------------------------


def test_ids_empty():
    assert PlaylistMetadata("PL", []).ids() == []


def test_ids_string_tracks():
    meta = PlaylistMetadata("PL", ["1", "2", "3"])
    assert meta.ids() == ["1", "2", "3"]


def test_ids_track_metadata_objects():
    t1, t2 = MagicMock(), MagicMock()
    t1.info.id = "aaa"
    t2.info.id = "bbb"
    meta = PlaylistMetadata("PL", [t1, t2])
    assert meta.ids() == ["aaa", "bbb"]
