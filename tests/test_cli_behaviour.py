"""What a whole run does: duplicates, dry runs, exit codes."""

import asyncio
import logging
import os
import sqlite3
import ssl
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from click.testing import CliRunner

from streamrip import db
from streamrip.client import Client
from streamrip.config import Config, set_user_defaults
from streamrip.exceptions import NonStreamableError
from streamrip.media import (
    Album,
    Artist,
    Label,
    Media,
    PendingAlbum,
    PendingPlaylist,
    PendingPlaylistTrack,
    PendingSingle,
    PendingTrack,
    Playlist,
    Track,
    UserFavorites,
)
from streamrip.media.destinations import DestinationAllocator
from streamrip.media.media import ItemOutcome
from streamrip.metadata import AlbumMetadata, Covers, TrackMetadata
from streamrip.rip import cli
from streamrip.rip.main import Main


@pytest.fixture
def _quiet():
    """See the identical fixture in test_cli_repair.py."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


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


def _named_track(config, folder, item_id, title, extension="flac", destinations=None):
    """Build a track whose formatted filename is exactly *title*."""
    meta = MagicMock(artist="A", title=title)
    meta.info.id = item_id
    meta.format_track_path.return_value = title
    downloadable = MagicMock(source="deezer", extension=extension)
    return Track(
        meta,
        downloadable,
        config,
        str(folder),
        None,
        MagicMock(),
        destinations=destinations or DestinationAllocator(),
    )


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
    allocator = DestinationAllocator()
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
        return Track(
            meta,
            MagicMock(source="deezer"),
            config,
            "",
            None,
            database,
            destinations=allocator,
        )

    await asyncio.gather(track().rip(), track().rip())

    once = ["download", "tag", "done"]
    assert events == (once if use_db else once * 2)
    assert not allocator._locks  # nothing is kept afterwards


async def test_different_tracks_with_the_same_name_are_both_kept(config, tmp_path):
    """The second used to replace the first, and both counted as downloaded."""
    allocator = DestinationAllocator()

    def track(item_id, extension):
        meta = MagicMock(artist="A", title="Song")
        meta.info.id = item_id
        meta.format_track_path.return_value = "é" * 200
        downloadable = MagicMock(source="deezer", extension=extension)
        return Track(
            meta,
            downloadable,
            config,
            str(tmp_path),
            None,
            MagicMock(),
            destinations=allocator,
        )

    first, same, other = track("1", "flac"), track("1", "flac"), track("2", "mp3")
    for t in (first, same, other):
        await t.preprocess()

    assert same.download_path == first.download_path
    assert other.download_path.endswith("é [2].mp3")
    assert len(os.path.basename(other.download_path).encode()) < 255 - 25

    # A fallback to another quality computes the path again.
    other._set_download_path()
    assert other.download_path.endswith("é [2].mp3")


async def test_a_collision_suffix_cannot_reuse_another_tracks_name(config, tmp_path):
    """A natural ``Song [2]`` title must not be overwritten by a suffix."""
    allocator = DestinationAllocator()
    first = _named_track(config, tmp_path, "1", "Song", destinations=allocator)
    natural = _named_track(config, tmp_path, "9", "Song [2]", destinations=allocator)
    collision = _named_track(config, tmp_path, "2", "Song", destinations=allocator)

    for track in (first, natural, collision):
        await track.preprocess()

    assert collision.download_path != natural.download_path
    assert first.download_path.endswith("Song.flac")


async def test_a_long_collision_id_still_fits_the_filename_limit(config, tmp_path):
    """The id suffix must be shortened instead of making a negative room."""
    allocator = DestinationAllocator()
    first = _named_track(config, tmp_path, "1", "Song", destinations=allocator)
    collision = _named_track(
        config, tmp_path, "x" * 300, "Song", destinations=allocator
    )

    await first.preprocess()
    await collision.preprocess()

    assert len(os.path.basename(collision.download_path).encode()) <= 255
    assert collision._name_suffix.endswith("]")


async def test_destination_lock_canonicalizes_path_aliases(tmp_path):
    """Two spellings of one destination must not get independent locks."""
    alias = tmp_path / "album" / ".." / "shared.flac"
    canonical = tmp_path / "shared.mp3"

    allocator = DestinationAllocator()
    assert allocator.lock(str(alias)) is allocator.lock(str(canonical))


def test_destination_allocators_are_session_local(tmp_path):
    """Two sessions can reuse a name without sharing ownership state."""
    path = str(tmp_path / "Song.flac")
    alias = str(tmp_path / "album" / ".." / "Song.mp3")
    first = DestinationAllocator()
    second = DestinationAllocator()

    assert first.claim(path, ("deezer", "1"))
    assert first.claim(alias, ("deezer", "1"))
    assert not first.claim(alias, ("qobuz", "2"))
    assert second.claim(alias, ("qobuz", "2"))


async def test_tracks_that_a_conversion_brings_together_share_a_lock():
    """song.flac and song.mp3 both become song.mp3."""
    allocator = DestinationAllocator()
    lock = allocator.lock("/dl/1.5 Song.flac")
    assert allocator.lock("/dl/1.5 Song.mp3") is lock
    assert allocator.lock("/dl/1.5 Song 2.flac") is not lock


def _collections(config, items) -> list[Media]:
    """One collection of each type, holding *items*."""
    client = _client()
    return [
        Album(MagicMock(), items, config, "", MagicMock()),
        Playlist("P", config, client, items),
        Artist("A", items, client, config),
        Label("L", items, client, config),
        UserFavorites(items, "tracks"),
    ]


@pytest.mark.parametrize("index", range(5))
@pytest.mark.parametrize("repeats", [False, True])
async def test_collections_share_their_destinations(config, index, repeats):
    """Without them, two tracks with the same name overwrite each other."""
    config.session.qobuz_filters.repeats = repeats  # artists resolve differently
    media = [MagicMock(rip=AsyncMock()) for _ in range(2)]
    for m in media:
        m.meta.album = f"Album {id(m)}"
    items = [MagicMock(resolve=AsyncMock(return_value=m)) for m in media]
    collection = _collections(config, items)[index]

    await collection.download()

    for m in media:
        m.rip.assert_awaited_once()
        assert m.destinations is collection.destinations


async def test_main_shares_its_destinations(config):
    main = Main(config)
    media = [MagicMock(), MagicMock()]
    main.pending = [MagicMock(resolve=AsyncMock(return_value=m)) for m in media]

    await main.resolve()

    assert [m.destinations for m in main.media] == [main.destinations] * 2


def test_items_are_only_resolved_through_resolve_pending():
    """A new collection calling resolve() itself would lose the destinations."""
    package = Path(cli.__file__).parents[1]
    files = [*(package / "media").glob("*.py"), package / "rip" / "main.py"]
    calls = [
        f"{file.name}: {line.strip()}"
        for file in files
        for line in file.read_text(encoding="utf-8").splitlines()
        if ".resolve()" in line
    ]
    assert calls == ["media.py: media = await pending.resolve()"]


# ── Failures of older versions ───────────────────────────────────────────────


@pytest.mark.parametrize("error", [None, OSError("disk full")])
async def test_a_playlist_only_clears_its_failure_once_processed(config, error):
    main = Main(config)
    client = _client()
    main.database.set_failed("deezer", "playlist", "1")
    main.pending = [PendingPlaylist("1", client, config, main.database)]
    media = Playlist("P", config, client, [])
    with patch.object(PendingPlaylist, "resolve", AsyncMock(return_value=media)):
        await main.resolve()
    row = ("deezer", "playlist", "1")
    assert main.database.get_failed_downloads() == [row]

    main.database.session_failures.clear()
    with patch.object(Playlist, "download", AsyncMock(side_effect=error)):
        await main.rip()

    assert main.database.get_failed_downloads() == ([] if error is None else [row])
    assert main.failures == (0 if error is None else 1)


async def test_a_playlist_that_cannot_be_fetched_is_kept_for_repair(config):
    main = Main(config)
    client = _client(get_metadata=AsyncMock(side_effect=OSError("network")))
    main.pending = [PendingPlaylist("1", client, config, main.database)]

    await main.resolve()

    assert main.database.get_failed_downloads() == [("deezer", "playlist", "1")]
    assert main.failures == 1


@pytest.mark.usefixtures("_quiet")
@pytest.mark.parametrize(("available", "exit_code"), [(True, 0), (False, 3)])
def test_dry_run_repair_tells_whether_the_items_resolve(config, available, exit_code):
    """Nothing is downloaded, so the failures stay recorded either way."""
    config.session.cli.dry_run = True
    downloads = db.Downloads(config.session.database.downloads_path)
    failed = db.Failed(config.session.database.failed_downloads_path)
    downloads.add(("deezer", "2"))
    failed.add(("deezer", "track", "2"))

    async def add_all_by_id(self, _info):
        client = _client(get_metadata=AsyncMock(side_effect=NonStreamableError("geo")))
        self.pending.append(PendingSingle("2", client, self.config, self.database))

    async def resolve(self):
        return _named_track(self.config, "", self.id, "Song")

    with (
        patch.object(Main, "add_all_by_id", add_all_by_id),
        patch.object(
            PendingSingle, "resolve", resolve if available else PendingSingle.resolve
        ),
        patch.object(cli, "console", MagicMock()),
        patch("streamrip.rip.main.console", MagicMock()),
    ):
        result = CliRunner().invoke(cli.repair, ["--yes"], obj={"config": config})

    assert result.exit_code == exit_code
    assert failed.all() == [("deezer", "track", "2")]
    assert downloads.all() == [("deezer", "2")]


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


async def test_a_failure_after_success_restores_the_persistent_retry_row(config):
    """Recording the success clears the row; an error after that needs it back."""
    database = Main(config).database
    database.set_failed("deezer", "track", "7")
    track = _named_track(config, "", "7", "Song")
    track.db = database

    async def postprocess(self):
        self.db.set_downloaded("deezer", "7")
        raise RuntimeError("failure after the success was recorded")

    with (
        patch.object(Track, "preprocess", AsyncMock()),
        patch.object(Track, "download", AsyncMock()),
        patch.object(Track, "postprocess", postprocess),
        pytest.raises(RuntimeError),
    ):
        await track.rip()

    assert database.get_failed_downloads() == [("deezer", "track", "7")]


@pytest.mark.parametrize("error", [None, OSError("network")])
async def test_an_outcome_that_cannot_be_recorded_is_still_counted(config, error):
    """A locked database used to give a run without errors, and exit code 0."""
    main = Main(config)
    locked = sqlite3.OperationalError("database is locked")
    main.database.failed = MagicMock(
        add=MagicMock(side_effect=locked), remove=MagicMock(side_effect=locked)
    )
    playlist = Playlist("P", config, _client(), [])
    playlist.outcome = ItemOutcome(main.database, "deezer", "playlist", "1")
    main.media = [playlist]

    with patch.object(Playlist, "download", AsyncMock(side_effect=error)):
        await main.rip()

    assert main.failures == 1


async def test_a_rip_that_does_not_record_its_failure_is_counted(config):
    main = Main(config)
    outcome = ItemOutcome(main.database, "deezer", "album", "1")
    main.media = [MagicMock(rip=AsyncMock(side_effect=OSError), outcome=outcome)]
    await main.rip()
    assert main.failures == 1


@pytest.mark.parametrize("collection", ["album", "playlist"])
async def test_an_unforeseen_error_on_a_track_is_kept_for_repair(config, collection):
    """The collection only logged it, and the track disappeared without a trace."""
    database = Main(config).database
    if collection == "album":
        track = PendingTrack("5", MagicMock(), _client(), config, "", database, None)
        media = Album(MagicMock(), [track], config, "", database)
    else:
        track = PendingPlaylistTrack("5", _client(), config, "", "P", 1, database)
        media = Playlist("P", config, _client(), [track])

    with patch.object(type(track), "resolve", AsyncMock(side_effect=RuntimeError)):
        await media.download()

    assert database.get_failed_downloads() == [("deezer", "track", "5")]
    assert len(database.session_failures) == 1


async def test_a_cancelled_playlist_stops_its_downloads(config):
    """They went on while the session was closing its connections."""
    running = set()
    all_running = asyncio.Event()

    async def rip(_stats):
        running.add(asyncio.current_task())
        if len(running) == 20:
            all_running.set()
        await asyncio.Event().wait()

    async def never():
        await asyncio.Event().wait()

    tracks = [
        MagicMock(resolve=AsyncMock(return_value=MagicMock(rip=rip))) for _ in range(20)
    ]
    tracks.append(MagicMock(resolve=never))  # the second batch
    download = asyncio.create_task(Playlist("P", config, _client(), tracks).download())
    await all_running.wait()

    download.cancel()
    with pytest.raises(asyncio.CancelledError):
        await download

    assert all(task.done() for task in running)
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_a_connection_that_cannot_be_closed_does_not_keep_the_others(config):
    main = Main(config)
    broken, other = main.clients["qobuz"], main.clients["tidal"]
    broken.session = MagicMock(close=AsyncMock(side_effect=OSError("reset")))
    other.session = MagicMock(close=AsyncMock())

    with pytest.raises(ValueError, match="the real error"):
        async with main:
            raise ValueError("the real error")

    other.session.close.assert_awaited_once()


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


@pytest.mark.usefixtures("_quiet")
@pytest.mark.parametrize(
    ("command", "args"),
    [
        (cli.url, ["https://www.deezer.com/track/1"]),
        (cli.file, ["LIST"]),
        (cli.search, ["deezer", "track", "x"]),
        (cli.csv, ["LIST"]),
        (cli.id, ["deezer", "track", "1"]),
        (cli.repair, ["--yes"]),
        (cli.qobuz_backfill, ["1"]),
    ],
)
def test_every_command_explains_a_certificate_error(
    config, monkeypatch, tmp_path, command, args
):
    """Only `url` and `file` did; the others ended in a traceback."""
    path = tmp_path / "list.txt"
    path.write_text("https://www.deezer.com/track/1")
    config.session.misc.check_for_updates = False
    config.session.downloads.folder = str(tmp_path / "album")
    db.Failed(config.session.database.failed_downloads_path).add(
        ("deezer", "track", "1")
    )
    error = aiohttp.ClientConnectorCertificateError(MagicMock(), ssl.SSLError("bad"))
    login = AsyncMock(side_effect=error)
    monkeypatch.setattr(Main, "get_logged_in_client", login)
    console = MagicMock()
    monkeypatch.setattr(cli, "console", console)
    args = [str(path) if arg == "LIST" else arg for arg in args]

    result = CliRunner().invoke(command, args, obj={"config": config})

    login.assert_awaited()
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # not a traceback
    assert "--no-ssl-verify" in result.output
    assert "SSL Certificate" in console.print.call_args.args[0]


async def test_the_failures_of_a_removed_service_do_not_block_the_others(config):
    """`rip repair` retries what older versions recorded, SoundCloud included."""
    main = Main(config)
    main.get_logged_in_client = AsyncMock(return_value=_client())

    await main.add_all_by_id([("soundcloud", "track", "1"), ("deezer", "track", "2")])

    assert [p.id for p in main.pending] == ["2"]
    main.get_logged_in_client.assert_awaited_once_with("deezer")
    assert main.failures == 1


@pytest.mark.usefixtures("_quiet")
@pytest.mark.parametrize(
    ("command", "args"),
    [
        (cli.id, ["soundcloud", "track", "1"]),
        (cli.search, ["soundcloud", "track", "x"]),
    ],
)
def test_an_unknown_service_is_explained(config, command, args):
    result = CliRunner().invoke(command, args, obj={"config": config})
    assert result.exit_code == 2
    assert "soundcloud is not supported. Choose one of: qobuz" in result.output


@pytest.mark.usefixtures("_quiet")
@pytest.mark.parametrize("latest", ["999.0.0", "0.0.1"])
def test_an_update_is_announced_even_when_an_item_fails(config, monkeypatch, latest):
    """After the summary, and before the exit code ends the command."""
    config.session.misc.check_for_updates = True
    console = MagicMock()
    monkeypatch.setattr("streamrip.rip.main.console", console)
    monkeypatch.setattr("streamrip.rip.update_check.console", console)
    check = AsyncMock(return_value=(latest, "notes"))
    monkeypatch.setattr(cli, "latest_streamrip_version", check)

    result = CliRunner().invoke(cli.url, ["not-a-url"], obj={"config": config})

    assert result.exit_code == 3
    printed = [str(c.args[0]) for c in console.print.call_args_list]
    announced = [i for i, text in enumerate(printed) if "is available" in text]
    summary = next(i for i, text in enumerate(printed) if "1 errors" in text)
    assert announced == ([summary + 1] if latest == "999.0.0" else [])


@pytest.mark.parametrize(
    "args", [["https://www.last.fm/x"], ["-s", "deezer", "https://www.last.fm/x"], []]
)
def test_lastfm_points_to_csv(args):
    """An old command line gets the way out, not "no such command"."""
    result = CliRunner().invoke(cli.lastfm, args)

    assert result.exit_code == 1
    assert "rip csv" in result.output
