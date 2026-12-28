"""Failures met on real systems: long names, odd filesystems, broken configs."""

import logging
import os
import stat
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from click.testing import CliRunner

from streamrip import config as config_module
from streamrip import qobuz_backfill
from streamrip.client.downloadable import SoundcloudDownloadable, concat_audio_files
from streamrip.client.qobuz import QobuzClient
from streamrip.config import Config, set_user_defaults
from streamrip.exceptions import NonStreamableError
from streamrip.filepath_utils import clean_filepath
from streamrip.media.track import Track
from streamrip.rip import cli

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")

# ── Long names ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("title", ["中" * 200, "a" * 400, "é" * 200])
def test_a_long_title_leaves_room_for_every_suffix(tmp_path, title):
    config = Config.defaults()
    config.session.filepaths.truncate_to = 0
    meta = MagicMock()
    meta.format_track_path.return_value = title
    track = Track(
        meta, MagicMock(extension="flac"), config, str(tmp_path), None, MagicMock()
    )
    track._set_download_path()

    for suffix in ("", ".part", ".part.meta", ".part.segments", ".part.encrypted.meta"):
        with open(track.download_path + suffix, "w"):
            pass


def test_each_folder_name_is_limited(tmp_path):
    path = clean_filepath("中" * 200 + "/" + "b" * 100)
    os.makedirs(tmp_path / path)
    assert path.endswith("/" + "b" * 100)


def test_two_long_folder_names_are_kept_whole():
    """pathvalidate raised on any path over 260 characters."""
    path = "a" * 200 + "/../" + "b?" * 80
    assert clean_filepath(path) == "a" * 200 + "/" + "b" * 80


def test_a_long_booklet_name_fits():
    name = qobuz_backfill._booklet_name({"name": "中" * 200}, 1)
    assert name.endswith(".pdf")
    assert len(name.encode()) <= 255


# ── Unreadable config ────────────────────────────────────────────────────────


@pytest.fixture
def _quiet():
    """See the identical fixture in test_cli_repair.py."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.usefixtures("_quiet")
@pytest.mark.parametrize(
    "command",
    [
        ["file", "PATH"],
        ["search", "qobuz", "album", "x"],
        ["id", "qobuz", "album", "1"],
        ["lastfm", "https://www.last.fm/x"],
        ["database", "browse", "downloads"],
    ],
)
def test_commands_stop_cleanly_when_the_config_is_unreadable(
    tmp_path, monkeypatch, command
):
    path = tmp_path / "config.toml"
    path.write_text("not = [valid")
    console = MagicMock()
    monkeypatch.setattr(cli, "console", console)
    monkeypatch.setattr("streamrip.rip.logging_setup.install", MagicMock())
    args = [str(path) if arg == "PATH" else arg for arg in command]

    result = CliRunner().invoke(cli.rip, ["--config-path", str(path), *args])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # not a traceback
    assert "Error loading config" in console.print.call_args.args[0]


# ── Config writes ────────────────────────────────────────────────────────────


@pytest.fixture
def user_config(tmp_path):
    path = tmp_path / "config.toml"
    set_user_defaults(str(path))
    return path


def _save_arl(path):
    with Config(str(path)) as c:
        c.file.deezer.arl = "new"
        c.file.set_modified()


def test_a_failed_config_write_keeps_the_old_one(user_config, monkeypatch):
    before = user_config.read_text()

    def disk_full(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config_module.os, "fsync", disk_full)
    with pytest.raises(OSError, match="No space"):
        _save_arl(user_config)

    assert user_config.read_text() == before
    assert os.listdir(user_config.parent) == ["config.toml"]


@posix
def test_a_symlinked_config_stays_a_symlink(user_config, tmp_path):
    link = tmp_path / "link.toml"
    link.symlink_to(user_config)
    _save_arl(link)
    assert link.is_symlink()
    assert Config(str(user_config)).session.deezer.arl == "new"


@pytest.mark.parametrize("function", ["replace", "mkstemp"])
def test_a_config_that_cannot_be_replaced_is_rewritten(
    user_config, monkeypatch, function
):
    """A single file mounted into a container (EBUSY), or a read-only folder."""
    module = config_module.os if function == "replace" else config_module.tempfile
    monkeypatch.setattr(module, function, MagicMock(side_effect=PermissionError))
    _save_arl(user_config)
    assert Config(str(user_config)).session.deezer.arl == "new"
    assert os.listdir(user_config.parent) == ["config.toml"]


# ── Booklets ─────────────────────────────────────────────────────────────────


@pytest.fixture
async def pdf_url():
    app = web.Application()

    async def handle(_request):
        return web.Response(body=b"%PDF-1.4 body")

    app.router.add_get("/", handle)
    srv = TestServer(app)
    await srv.start_server()
    yield str(srv.make_url("/"))
    await srv.close()


@posix
@pytest.mark.parametrize("hard_links", [True, False])
async def test_booklets_are_shared_and_work_without_hard_links(
    tmp_path, monkeypatch, pdf_url, hard_links
):
    import aiohttp

    if not hard_links:
        error = PermissionError(1, "Operation not permitted")  # exFAT
        monkeypatch.setattr(qobuz_backfill.os, "link", MagicMock(side_effect=error))
    destination = tmp_path / "booklet.pdf"
    old = os.umask(0o022)
    try:
        async with aiohttp.ClientSession() as session:
            args = (session, pdf_url, str(destination))
            assert await qobuz_backfill._download_pdf(*args) is True
            assert destination.read_bytes() == b"%PDF-1.4 body"
            assert stat.S_IMODE(destination.stat().st_mode) == 0o644

            destination.write_bytes(b"mine")
            assert await qobuz_backfill._download_pdf(*args) is False
    finally:
        os.umask(old)
    assert destination.read_bytes() == b"mine"
    assert os.listdir(tmp_path) == ["booklet.pdf"]


@posix
def test_the_sidecar_follows_the_umask(tmp_path):
    path = tmp_path / "sidecar.json"
    old = os.umask(0o022)
    try:
        qobuz_backfill._atomic_json_write(str(path), {})
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


# ── SoundCloud and Qobuz ─────────────────────────────────────────────────────


async def test_a_soundcloud_stream_without_segments_is_an_error():
    resp = MagicMock(text=AsyncMock(return_value="#EXTM3U\n#EXT-X-ENDLIST\n"))
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=resp)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    downloadable = SoundcloudDownloadable(session, {"type": "mp3", "url": "u"})
    with pytest.raises(NonStreamableError, match="no audio segments"):
        await downloadable._download("unused", lambda _: None)


async def test_concatenating_nothing_is_an_error(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "ffmpeg")
    with pytest.raises(ValueError, match="No audio files"):
        await concat_audio_files([], "out", "mp3")


async def test_every_qobuz_favorite_is_returned():
    client = QobuzClient(Config.defaults())
    library = [{"id": i} for i in range(1200)]

    async def api(_endpoint, params):
        offset, limit = params.get("offset", 0), params["limit"]
        listing = {
            "offset": offset,
            "limit": limit,
            "total": len(library),
            "items": library[offset : offset + limit],
        }
        return 200, {"user": {"id": 1}, params["type"]: listing}

    client._api_request = api
    ids = await client.get_user_favorite_ids("albums")
    assert ids == [str(i) for i in range(1200)]
