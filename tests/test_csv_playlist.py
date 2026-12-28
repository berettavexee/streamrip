"""Matching the tracks of a CSV list: streamrip/media/csv_playlist.py."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from streamrip.db import Database, Dummy
from streamrip.media.csv_playlist import PendingCsvPlaylist
from streamrip.media.playlist import Playlist


def _client(source="deezer"):
    client = MagicMock(source=source)
    client.search = AsyncMock(return_value=[])
    return client


def _pending(fallback=None):
    config = MagicMock()
    config.session.cli.progress_bars = False
    config.session.cli.dry_run = False
    config.session.downloads.folder = "/dl"
    config.session.csv.min_score = 0.85
    return PendingCsvPlaylist("mix.csv", _client(), fallback, config, MagicMock())


async def test_make_query_found_on_primary():
    pl = _pending()
    page = {"data": [{"id": "track-42", "title": "Song"}]}
    pl.client.search = AsyncMock(return_value=[page])

    result_id = MagicMock()
    result_id.id = "track-42"
    result_id.name = "Song"
    result_id.artist = "Artist"
    result_id.duration = None
    s = PendingCsvPlaylist.Status(0, 0, 1)

    with patch("streamrip.media.csv_playlist.SearchResults.from_pages") as mock_sr:
        mock_sr.return_value.results = [result_id]
        track_id, from_fallback = await pl._make_query(
            "Song", "Artist", None, s, lambda: None
        )

    assert track_id == "track-42"
    assert from_fallback is False
    assert s.found == 1


async def test_make_query_not_found_no_fallback():
    pl = _pending(fallback=None)
    pl.client.search = AsyncMock(return_value=[])
    s = PendingCsvPlaylist.Status(0, 0, 1)

    track_id, _from_fallback = await pl._make_query(
        "Unknown Song", "Artist", None, s, lambda: None
    )

    assert track_id is None
    assert s.failed == 1


async def test_make_query_found_on_fallback():
    fallback = _client(source="qobuz")
    page = {"data": [{"id": "fb-99"}]}
    fallback.search = AsyncMock(return_value=[page])

    pl = _pending(fallback=fallback)
    pl.client.search = AsyncMock(return_value=[])

    result_id = MagicMock()
    result_id.id = "fb-99"
    result_id.name = "Song"
    result_id.artist = "Artist"
    result_id.duration = None
    s = PendingCsvPlaylist.Status(0, 0, 1)

    with patch("streamrip.media.csv_playlist.SearchResults.from_pages") as mock_sr:
        mock_sr.return_value.results = [result_id]
        track_id, from_fallback = await pl._make_query(
            "Song", "Artist", None, s, lambda: None
        )

    assert track_id == "fb-99"
    assert from_fallback is True
    assert s.found == 1


async def test_make_query_not_found_with_fallback():
    fallback = _client(source="qobuz")
    fallback.search = AsyncMock(return_value=[])

    pl = _pending(fallback=fallback)
    pl.client.search = AsyncMock(return_value=[])

    s = PendingCsvPlaylist.Status(0, 0, 1)
    track_id, _from_fallback = await pl._make_query(
        "Unknown", "Whoever", None, s, lambda: None
    )

    assert track_id is None
    assert s.failed == 1


async def test_make_query_callback_always_called():
    pl = _pending()
    pl.client.search = AsyncMock(return_value=[])
    called = []
    s = PendingCsvPlaylist.Status(0, 0, 1)

    await pl._make_query("anything", "Whoever", None, s, lambda: called.append(True))

    assert called == [True]


async def test_resolve_returns_playlist():
    pl = _pending()
    titles_artists = [("Song A", "Artist A", None), ("Song B", "Artist B", None)]

    parsed = "Top Tracks", titles_artists

    async def fake_query(title, artist, duration, s, cb):
        s.found += 1
        cb()
        return "track-1", False

    with (
        patch("streamrip.media.csv_playlist.parse_csv", return_value=parsed),
        patch.object(pl, "_make_query", side_effect=fake_query),
        patch("streamrip.media.csv_playlist.clean_filepath", side_effect=lambda x: x),
        patch("streamrip.media.csv_playlist.clean_filename", side_effect=lambda x: x),
    ):
        result = await pl.resolve()

    assert isinstance(result, Playlist)
    assert result.name == "Top Tracks"
    assert len(result.tracks) == 2


async def test_resolve_reports_the_unmatched_tracks(tmp_path):
    pl = _pending()
    pl.config.session.downloads.folder = str(tmp_path)
    parsed = (
        "Playlist",
        [("Found Song", "Artist A", None), ("Lost Song", "Artist B", None)],
    )

    async def fake_query(title, artist, duration, s, cb):
        cb()
        return ("id-1" if title == "Found Song" else None), False

    with (
        patch("streamrip.media.csv_playlist.parse_csv", return_value=parsed),
        patch.object(pl, "_make_query", side_effect=fake_query),
    ):
        result = await pl.resolve()

    assert [track.id for track in result.tracks] == ["id-1"]
    report = await asyncio.to_thread(
        (tmp_path / "Playlist" / "unmatched.txt").read_text, encoding="utf-8"
    )
    assert report == "Lost Song — Artist B\n"
    # The run is not a full success: the exit code must tell.
    pl.db.record_error.assert_called_once_with(
        "CSV", "unmatched", "2. Artist B - Lost Song"
    )


async def test_resolve_uses_fallback_client():
    fallback = _client(source="qobuz")
    pl = _pending(fallback=fallback)

    parsed = ("PL", [("Song", "Artist", None)])

    async def fake_query(title, artist, duration, s, cb):
        cb()
        return "id-1", True  # from_fallback=True

    with (
        patch("streamrip.media.csv_playlist.parse_csv", return_value=parsed),
        patch.object(pl, "_make_query", side_effect=fake_query),
        patch("streamrip.media.csv_playlist.clean_filepath", side_effect=lambda x: x),
        patch("streamrip.media.csv_playlist.clean_filename", side_effect=lambda x: x),
    ):
        result = await pl.resolve()

    assert result.tracks[0].client is fallback


async def test_resolve_with_progress_bars():
    pl = _pending()
    pl.config.session.cli.progress_bars = True

    parsed = ("PL", [("Song", "Artist", None)])

    async def fake_query(title, artist, duration, s, cb):
        s.found += 1
        cb()
        return "id-1", False

    mock_prog = MagicMock()
    mock_prog.__enter__ = MagicMock(return_value=mock_prog)
    mock_prog.__exit__ = MagicMock(return_value=False)
    mock_prog.add_task = MagicMock(return_value=0)

    with (
        patch("streamrip.media.csv_playlist.parse_csv", return_value=parsed),
        patch.object(pl, "_make_query", side_effect=fake_query),
        patch("streamrip.media.csv_playlist.clean_filepath", side_effect=lambda x: x),
        patch("streamrip.media.csv_playlist.clean_filename", side_effect=lambda x: x),
        patch("streamrip.media.csv_playlist.Progress", return_value=mock_prog),
    ):
        result = await pl.resolve()

    assert isinstance(result, Playlist)
    assert result.name == "PL"


async def test_make_query_pages_returned_but_no_results():
    """_best_id returns None when SearchResults yields an empty list."""
    pl = _pending(fallback=None)
    page = {"data": [{"id": "track-1"}]}
    pl.client.search = AsyncMock(return_value=[page])
    s = PendingCsvPlaylist.Status(0, 0, 1)

    with patch("streamrip.media.csv_playlist.SearchResults.from_pages") as mock_sr:
        mock_sr.return_value.results = []
        track_id, _from_fallback = await pl._make_query(
            "Song", "Artist", None, s, lambda: None
        )

    assert track_id is None
    assert s.failed == 1


async def test_make_query_score_below_threshold(caplog):
    """_best_id rejects a low-scoring candidate and logs a WARNING."""
    pl = _pending(fallback=None)
    pl.config.session.csv.min_score = 0.95

    page = {"data": [{"id": "id-1"}]}
    pl.client.search = AsyncMock(return_value=[page])

    result = MagicMock()
    result.id = "id-1"
    result.name = "Completely Different Song"
    result.artist = "Wrong Artist"
    result.duration = None
    s = PendingCsvPlaylist.Status(0, 0, 1)

    with patch("streamrip.media.csv_playlist.SearchResults.from_pages") as mock_sr:
        mock_sr.return_value.results = [result]
        with patch("streamrip.media.csv_playlist.score_similarity", return_value=0.20):
            with caplog.at_level(logging.WARNING, logger="streamrip"):
                track_id, _from_fallback = await pl._make_query(
                    "Song", "Artist", None, s, lambda: None
                )

    assert track_id is None
    assert s.failed == 1
    assert any("Rejecting match" in r.message for r in caplog.records)


def _match(track_id, title):
    match = MagicMock(id=track_id, artist="Artist", duration=None)
    match.name = title
    return match


async def test_a_failed_search_only_loses_its_own_track(tmp_path):
    fallback = _client(source="qobuz")
    fallback.search.side_effect = RuntimeError("HTTP 500")
    pl = _pending(fallback)
    pl.config.session.downloads.folder = str(tmp_path)

    async def search(_kind, query, limit):
        if query.startswith("Bad"):
            raise RuntimeError("HTTP 503")
        return [query]

    pl.client.search = search
    parsed = ("PL", [("Good", "Artist", None), ("Bad", "Artist", None)])
    with (
        patch("streamrip.media.csv_playlist.parse_csv", return_value=parsed),
        patch("streamrip.media.csv_playlist.SearchResults.from_pages") as results,
    ):
        results.return_value.results = [_match("1", "Good")]
        playlist = await pl.resolve()

    assert [track.id for track in playlist.tracks] == ["1"]
    pl.db.record_error.assert_called_once_with("CSV", "unmatched", "2. Artist - Bad")


async def test_the_fallback_is_tried_after_a_failed_search():
    pl = _pending(_client(source="qobuz"))
    pl.client.search.side_effect = RuntimeError("HTTP 503")
    pl.fallback_client.search.return_value = ["page"]
    status = PendingCsvPlaylist.Status(0, 0, 1)

    with patch("streamrip.media.csv_playlist.SearchResults.from_pages") as results:
        results.return_value.results = [_match("9", "Song")]
        found = await pl._make_query("Song", "Artist", None, status, lambda: None)

    assert found == ("9", True)
    assert (status.found, status.failed) == (1, 0)


async def test_searches_are_bounded():
    pl = _pending()
    active = most = 0

    async def search(_kind, _query, limit):
        nonlocal active, most
        active += 1
        most = max(most, active)
        await asyncio.sleep(0)
        active -= 1
        return []

    pl.client.search = search
    status = PendingCsvPlaylist.Status(0, 0, 100)
    await pl._match_all([("T", "A", None)] * 100, status, lambda: None)

    assert most == 20
    assert status.failed == 100


async def test_every_unmatched_line_counts(tmp_path):
    """Two lines can give the same "artist - title", or simply be the same."""
    pl = _pending()
    pl.config.session.downloads.folder = str(tmp_path)
    pl.db = Database(Dummy(), Dummy())
    lines = [
        ("Live - Title", "Artist", None),
        ("Title", "Artist - Live", None),
        ("Title", "Artist - Live", None),
    ]

    with patch("streamrip.media.csv_playlist.parse_csv", return_value=("PL", lines)):
        await pl.resolve()

    assert len(pl.db.session_failures) == 3
