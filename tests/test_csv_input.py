"""CSV playlist parsing, matching integration and CLI wiring."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from streamrip.media.csv_playlist import PendingCsvPlaylist
from streamrip.media.destinations import DestinationAllocator
from streamrip.media.playlist import Playlist
from streamrip.rip.cli import csv as csv_command
from streamrip.rip.main import Main
from streamrip.utils.csv_input import CsvParseError, parse_csv


@pytest.fixture(autouse=True)
def _no_logging_during_cli_invoke():
    """Keep pytest's logging plugin from closing Click's captured stdout."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def test_parse_csv_bom_aliases_extra_columns_and_duration_ms(tmp_path):
    path = tmp_path / "My Mix.csv"
    path.write_text(
        "\ufeffTrack Title,Artist Name,Duration_ms,Ignored\n"
        "Song A,Artist A,183500,x\n"
        "Song B,Artist B,0,y\n",
        encoding="utf-8",
    )

    assert parse_csv(str(path)) == (
        "My Mix",
        [("Song A", "Artist A", 184), ("Song B", "Artist B", None)],
    )


@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
def test_parse_csv_supported_delimiters(tmp_path, delimiter):
    path = tmp_path / "mix.csv"
    path.write_text(
        delimiter.join(("title", "artist", "duration"))
        + "\n"
        + delimiter.join(("Song", "Artist", "123"))
        + "\n",
        encoding="utf-8",
    )

    assert parse_csv(str(path)) == ("mix", [("Song", "Artist", 123)])


def test_parse_csv_reports_physical_line_after_multiline_field(tmp_path):
    path = tmp_path / "mix.csv"
    path.write_text(
        'title,artist\n"Hello\nWorld",Artist\nMissing Artist,\n',
        encoding="utf-8",
    )

    with pytest.raises(CsvParseError, match=r"mix\.csv:4: title and artist"):
        parse_csv(str(path))


def test_parse_csv_rejects_bad_duration_with_line(tmp_path):
    path = tmp_path / "mix.csv"
    path.write_text("title,artist,duration\nSong,Artist,3:45\n", encoding="utf-8")

    with pytest.raises(CsvParseError, match=r"mix\.csv:2: duration"):
        parse_csv(str(path))


@pytest.mark.parametrize("header", ["Track,Title,Artist", "Track,Track Name,Artist"])
def test_parse_csv_track_number_next_to_title(tmp_path, header):
    path = tmp_path / "mix.csv"
    path.write_text(f"{header}\n1,Song,Band\n", encoding="utf-8")

    assert parse_csv(str(path)) == ("mix", [("Song", "Band", None)])


def test_parse_csv_track_alone_is_the_title(tmp_path):
    path = tmp_path / "mix.csv"
    path.write_text("Track,Artist\nSong,Band\n", encoding="utf-8")

    assert parse_csv(str(path)) == ("mix", [("Song", "Band", None)])


def test_parse_csv_rejects_duplicate_and_missing_headers(tmp_path):
    duplicate = tmp_path / "duplicate.csv"
    duplicate.write_text("title,Title,artist\nA,X,B\n", encoding="utf-8")
    with pytest.raises(CsvParseError, match="duplicate 'title' column"):
        parse_csv(str(duplicate))

    missing = tmp_path / "missing.csv"
    missing.write_text("title,duration\nA,120\n", encoding="utf-8")
    with pytest.raises(CsvParseError, match="expected a header"):
        parse_csv(str(missing))


def _config(folder, dry_run=False):
    cfg = MagicMock()
    cfg.session.cli.progress_bars = False
    cfg.session.cli.dry_run = dry_run
    cfg.session.downloads.folder = str(folder)
    cfg.session.csv.min_score = 0.85
    return cfg


def _client(source):
    client = MagicMock()
    client.source = source
    return client


async def test_csv_playlist_reuses_matching_and_fallback_client(tmp_path):
    path = tmp_path / "mix.csv"
    await asyncio.to_thread(
        path.write_text,
        "title,artist,duration\nSong A,Artist A,121\nSong B,Artist B,122\n",
        encoding="utf-8",
    )
    primary = _client("deezer")
    fallback = _client("qobuz")
    pending = PendingCsvPlaylist(
        str(path), primary, fallback, _config(tmp_path / "dl"), MagicMock()
    )
    queries = []

    async def fake_query(title, artist, duration, status, callback):
        queries.append((title, artist, duration))
        status.found += 1
        callback()
        return (f"id-{len(queries)}", len(queries) == 2)

    with patch.object(pending, "_make_query", side_effect=fake_query):
        result = await pending.resolve()

    assert isinstance(result, Playlist)
    assert result.name == "mix"
    assert queries == [("Song A", "Artist A", 121), ("Song B", "Artist B", 122)]
    assert result.tracks[0].client is primary
    assert result.tracks[1].client is fallback


async def test_csv_dry_run_does_not_write_unmatched_report(tmp_path):
    path = tmp_path / "mix.csv"
    await asyncio.to_thread(
        path.write_text, "title,artist\nLost Song,Lost Artist\n", encoding="utf-8"
    )
    download_folder = tmp_path / "dl"
    pending = PendingCsvPlaylist(
        str(path),
        _client("deezer"),
        None,
        _config(download_folder, dry_run=True),
        MagicMock(),
    )

    async def fake_query(_title, _artist, _duration, status, callback):
        status.failed += 1
        callback()
        return None, False

    with patch.object(pending, "_make_query", side_effect=fake_query):
        result = await pending.resolve()

    assert isinstance(result, Playlist)
    assert result.tracks == []
    assert not download_folder.exists()


async def test_csv_parse_error_is_not_silently_accepted(tmp_path):
    path = tmp_path / "bad.csv"
    await asyncio.to_thread(path.write_text, "not,a,valid,header\n", encoding="utf-8")
    pending = PendingCsvPlaylist(
        str(path),
        _client("deezer"),
        None,
        _config(tmp_path / "dl"),
        MagicMock(),
    )

    with pytest.raises(CsvParseError, match="expected a header"):
        await pending.resolve()


async def test_main_resolve_csv_logs_in_configured_sources():
    main = Main.__new__(Main)
    main.config = _config("/dl")
    main.config.session.csv.source = "deezer"
    main.config.session.csv.fallback_source = "qobuz"
    main.database = MagicMock()
    main.media = []
    main.destinations = DestinationAllocator()
    primary = _client("deezer")
    fallback = _client("qobuz")
    main.get_logged_in_client = AsyncMock(side_effect=[primary, fallback])
    playlist = MagicMock()

    with patch("streamrip.rip.main.PendingCsvPlaylist") as pending_class:
        pending_class.return_value.resolve = AsyncMock(return_value=playlist)
        await main.resolve_csv("/tmp/mix.csv")

    assert main.get_logged_in_client.await_args_list[0].args == ("deezer",)
    assert main.get_logged_in_client.await_args_list[1].args == ("qobuz",)
    assert pending_class.call_args.args[:3] == ("/tmp/mix.csv", primary, fallback)
    assert main.media == [playlist]


def test_csv_cli_options_and_rip_workflow(tmp_path):
    path = tmp_path / "mix.csv"
    path.write_text("title,artist\nSong,Artist\n", encoding="utf-8")
    cfg = _config(tmp_path / "dl")
    cfg.__enter__.return_value = cfg
    cfg.__exit__.return_value = False
    main = MagicMock()
    main.failures = 0
    main.__aenter__ = AsyncMock(return_value=main)
    main.__aexit__ = AsyncMock(return_value=None)
    main.resolve_csv = AsyncMock()
    main.resolve = AsyncMock()
    main.rip = AsyncMock()

    with patch("streamrip.rip.cli.Main", return_value=main):
        result = CliRunner().invoke(
            csv_command,
            [
                str(path),
                "--source",
                "qobuz",
                "--fallback-source",
                "deezer",
            ],
            obj={"config": cfg},
        )

    assert result.exit_code == 0, result.output
    assert cfg.session.csv.source == "qobuz"
    assert cfg.session.csv.fallback_source == "deezer"
    main.resolve_csv.assert_awaited_once_with(str(path))
    main.rip.assert_awaited_once_with()


def test_csv_cli_parse_error_exits_one_without_rip(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("bad,header\n", encoding="utf-8")
    cfg = _config(tmp_path / "dl")
    cfg.__enter__.return_value = cfg
    cfg.__exit__.return_value = False
    main = MagicMock()
    main.__aenter__ = AsyncMock(return_value=main)
    main.__aexit__ = AsyncMock(return_value=None)
    main.resolve_csv = AsyncMock(side_effect=CsvParseError("bad CSV"))
    main.rip = AsyncMock()

    with (
        patch("streamrip.rip.cli.Main", return_value=main),
        patch("streamrip.rip.cli.console", MagicMock()),
    ):
        result = CliRunner().invoke(csv_command, [str(path)], obj={"config": cfg})

    assert result.exit_code == 1
    main.rip.assert_not_awaited()
