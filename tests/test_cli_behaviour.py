"""What a whole run does: duplicates, dry runs, exit codes."""

import asyncio
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from streamrip import db
from streamrip.client import Client
from streamrip.config import Config, set_user_defaults
from streamrip.exceptions import NonStreamableError
from streamrip.media import PendingAlbum, PendingPlaylist, PendingSingle, Track
from streamrip.media import track as track_module
from streamrip.metadata import AlbumMetadata, Covers, TrackMetadata
from streamrip.rip import cli
from streamrip.rip.main import Main


@pytest.fixture
def config(tmp_path):
    """A real config whose folders and databases are in tmp_path."""
    path = tmp_path / "config.toml"
    set_user_defaults(str(path))
    c = Config(str(path))
    c.session.downloads.folder = str(tmp_path / "music")
    c.session.database.downloads_path = str(tmp_path / "downloads.db")
    c.session.database.failed_downloads_path = str(tmp_path / "failed.db")
    c.session.cli.progress_bars = False
    return c


def _client(**methods) -> MagicMock:
    client = MagicMock(spec=Client, source="deezer", logged_in=True)
    client.session = MagicMock(close=AsyncMock())
    for name, value in methods.items():
        setattr(client, name, value)
    return client


# ── Duplicates ───────────────────────────────────────────────────────────────


async def test_an_item_given_twice_is_resolved_once(config):
    main = Main(config)
    client = _client()
    main.pending = [
        PendingSingle("1", client, config, main.database),
        PendingSingle("1", client, config, main.database),
        PendingAlbum("1", client, config, main.database),  # same id, another item
        PendingSingle("2", client, config, main.database),
    ]
    resolved = []

    async def resolve(self):
        resolved.append((type(self).__name__, self.id))

    with (
        patch.object(PendingSingle, "resolve", resolve),
        patch.object(PendingAlbum, "resolve", resolve),
    ):
        await main.resolve()

    assert resolved == [
        ("PendingSingle", "1"),
        ("PendingAlbum", "1"),
        ("PendingSingle", "2"),
    ]


@pytest.mark.parametrize("use_db", [True, False])
async def test_tracks_sharing_a_file_are_handled_one_at_a_time(
    config, tmp_path, monkeypatch, use_db
):
    """The second download used to replace the file while the first was tagged."""
    config.session.database.downloads_enabled = use_db
    database = Main(config).database
    events = []

    async def preprocess(self):
        self.download_path = str(tmp_path / "song.flac")

    async def download(self):
        events.append("download")
        await asyncio.sleep(0.01)

    async def postprocess(self):
        events.append("tag")
        await asyncio.sleep(0.01)
        events.append("done")
        self.db.set_downloaded("deezer", "1")

    monkeypatch.setattr(Track, "preprocess", preprocess)
    monkeypatch.setattr(Track, "download", download)
    monkeypatch.setattr(Track, "postprocess", postprocess)

    def track():
        meta = MagicMock()
        meta.info.id = "1"
        return Track(meta, MagicMock(source="deezer"), config, "", None, database)

    await asyncio.gather(track().rip(), track().rip())

    once = ["download", "tag", "done"]
    assert events == (once if use_db else once * 2)
    assert not track_module._destination_locks  # nothing is kept afterwards


async def test_different_tracks_with_the_same_name_are_both_kept(config, tmp_path):
    """The second used to replace the first, and both counted as downloaded."""

    def track(item_id, extension):
        meta = MagicMock(artist="A", title="Song")
        meta.info.id = item_id
        meta.format_track_path.return_value = "é" * 200
        downloadable = MagicMock(source="deezer", extension=extension)
        return Track(meta, downloadable, config, str(tmp_path), None, MagicMock())

    first, same, other = track("1", "flac"), track("1", "flac"), track("2", "mp3")
    for t in (first, same, other):
        await t.preprocess()

    assert same.download_path == first.download_path
    assert other.download_path.endswith("é [2].mp3")
    assert len(os.path.basename(other.download_path).encode()) < 255 - 25

    # A fallback to another quality computes the path again.
    other._set_download_path()
    assert other.download_path.endswith("é [2].mp3")


async def test_tracks_that_a_conversion_brings_together_share_a_lock():
    """song.flac and song.mp3 both become song.mp3."""
    lock = track_module._destination_lock("/dl/1.5 Song.flac")
    assert track_module._destination_lock("/dl/1.5 Song.mp3") is lock
    assert track_module._destination_lock("/dl/1.5 Song 2.flac") is not lock


# ── Failures of older versions ───────────────────────────────────────────────


@pytest.mark.parametrize("error", [None, OSError("disk full")])
async def test_a_playlist_only_clears_its_failure_once_processed(config, error):
    main = Main(config)
    client = _client()
    main.database.set_failed("deezer", "playlist", "1")
    main.pending = [PendingPlaylist("1", client, config, main.database)]
    media = MagicMock(rip=AsyncMock(side_effect=error))
    with patch.object(PendingPlaylist, "resolve", AsyncMock(return_value=media)):
        await main.resolve()
    row = ("deezer", "playlist", "1")
    assert main.database.get_failed_downloads() == [row]

    main.database.session_failures.clear()
    await main.rip()

    assert main.database.get_failed_downloads() == ([] if error is None else [row])
    assert main.failures == (0 if error is None else 1)


# ── Dry runs ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("kind", ["track", "album"])
async def test_a_dry_run_leaves_the_disk_alone(config, tmp_path, dry_run, kind):
    config.session.cli.dry_run = dry_run
    main = Main(config)
    covers = Covers()
    covers.set_cover_url("large", "https://example.invalid/cover.jpg")
    album = MagicMock(spec=AlbumMetadata, covers=covers, album="Album", disctotal=1)
    album.info = MagicMock(quality=2, container="FLAC")
    album.format_folder_path.return_value = "Album"
    client = _client(
        get_metadata=AsyncMock(return_value={"tracks": [{"id": 1}]}),
        get_downloadable=AsyncMock(),
        max_account_quality=MagicMock(return_value=None),
    )
    cls = {"track": PendingSingle, "album": PendingAlbum}[kind]

    with (
        patch.object(AlbumMetadata, "from_track_resp", return_value=album),
        patch.object(AlbumMetadata, "from_album_resp", return_value=album),
        patch.object(TrackMetadata, "from_resp", return_value=MagicMock()),
        patch(
            "streamrip.media.artwork._download_cover", new=AsyncMock(return_value=False)
        ) as cover,
    ):
        assert await cls("1", client, config, main.database).resolve() is not None

    assert (tmp_path / "music").exists() is not dry_run
    assert (cover.await_count == 0) is dry_run


# ── Failures and exit codes ──────────────────────────────────────────────────


def test_failures_are_counted_once_and_forgotten_on_success(config):
    main = Main(config)
    main.database.set_failed("deezer", "track", "1")
    main.database.set_failed("deezer", "track", 1)
    main.database.record_error("deezer", "playlist", "9")
    assert main.failures == 2
    main.database.set_downloaded("deezer", "1")
    assert main.failures == 1
    assert db.Failed(config.session.database.failed_downloads_path).all() == []


@pytest.fixture
def _quiet():
    """See the identical fixture in test_cli_repair.py."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.usefixtures("_quiet")
@pytest.mark.parametrize(
    ("urls", "available", "code"),
    [
        (["https://www.deezer.com/track/1"], True, 0),
        (["https://www.deezer.com/track/1"], False, 3),
        (["https://www.deezer.com/track/1", "not-a-url"], True, 3),
        (["https://www.deezer.com/playlist/1"], False, 3),
    ],
)
def test_the_exit_code_tells_whether_everything_succeeded(
    config, monkeypatch, urls, available, code
):
    config.session.misc.check_for_updates = False
    console = MagicMock()
    monkeypatch.setattr(cli, "console", console)
    monkeypatch.setattr("streamrip.rip.main.console", console)
    client = _client(get_metadata=AsyncMock(side_effect=NonStreamableError("geo")))
    monkeypatch.setattr(Main, "get_logged_in_client", AsyncMock(return_value=client))
    if available:
        media = MagicMock(rip=AsyncMock())
        monkeypatch.setattr(PendingSingle, "resolve", AsyncMock(return_value=media))

    result = CliRunner().invoke(cli.url, urls, obj={"config": config})

    assert result.exit_code == code, result.output
    summary = str(console.print.call_args.args[0])
    assert ("1 errors" in summary) is (code == 3)
