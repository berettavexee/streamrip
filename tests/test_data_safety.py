"""Failures that must not cost the user a file, a config or a cached request."""

import asyncio
import logging
import os
import stat
from unittest.mock import MagicMock

import pytest
import tomlkit
from click.testing import CliRunner

from streamrip import config as config_module
from streamrip import converter
from streamrip.client.deezer import DeezerClient, _TaskCache
from streamrip.config import (
    CURRENT_CONFIG_VERSION,
    Config,
    NewerConfigError,
    OutdatedConfigError,
    set_user_defaults,
)
from streamrip.rip import cli

# ── Conversion ───────────────────────────────────────────────────────────────


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    """Replace ffmpeg with something that writes its output file."""
    monkeypatch.setattr(converter.shutil, "which", lambda _: "/usr/bin/ffmpeg")

    class Process:
        returncode = 0

        async def communicate(self):
            return None, b""

    def write_output(path):
        with open(path, "wb") as f:
            f.write(b"converted")

    async def run(*args, **_kwargs):
        write_output(args[-1])
        return Process()

    monkeypatch.setattr(converter.asyncio, "create_subprocess_exec", run)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "01. Song.flac"
    path.write_bytes(b"original")
    return path


async def test_the_source_survives_a_conversion_that_cannot_be_published(
    fake_ffmpeg, source, monkeypatch
):
    """The source used to be removed first: a full disk lost the track."""
    disk_full = MagicMock(side_effect=OSError(28, "No space left on device"))
    monkeypatch.setattr(converter.os, "replace", disk_full)
    with pytest.raises(OSError, match="No space"):
        await converter.LAME(str(source), remove_source=True).convert()

    assert source.read_bytes() == b"original"
    assert os.listdir(source.parent) == [source.name]


async def test_a_successful_conversion_replaces_the_source(fake_ffmpeg, source):
    await converter.LAME(str(source), remove_source=True).convert()
    assert os.listdir(source.parent) == ["01. Song.mp3"]


async def test_converting_to_the_same_container_keeps_the_result(fake_ffmpeg, source):
    await converter.FLAC(str(source), remove_source=True).convert()
    assert source.read_bytes() == b"converted"


async def test_the_result_is_completed_before_it_replaces_the_source(
    fake_ffmpeg, source
):
    """Tags used to be written once the source was already gone."""

    async def fail(path):
        assert path.endswith(".mp3")
        assert source.exists()
        raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="No space"):
        await converter.LAME(str(source), remove_source=True).convert(finalize=fail)

    assert source.read_bytes() == b"original"
    assert os.listdir(source.parent) == [source.name]


async def test_a_title_of_maximum_length_can_be_converted(fake_ffmpeg, tmp_path):
    source = tmp_path / f"{'a' * 250}.flac"
    source.write_bytes(b"original")
    await converter.LAME(str(source), remove_source=True).convert()
    assert os.listdir(tmp_path) == [f"{'a' * 250}.mp3"]


# ── Config versions ──────────────────────────────────────────────────────────


@pytest.fixture
def user_config(tmp_path):
    path = tmp_path / "config.toml"
    set_user_defaults(str(path))
    return path


@pytest.fixture
def _quiet():
    """See the identical fixture in test_cli_repair.py."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _set_version(path, version):
    toml = tomlkit.parse(path.read_text())
    toml["misc"]["version"] = version
    toml["deezer"]["arl"] = "secret"
    path.write_text(tomlkit.dumps(toml))
    return path.read_text()


# 2.10 is newer than 2.2: versions are not compared as text.
@pytest.mark.usefixtures("_quiet")
@pytest.mark.parametrize("version", ["9.9.9", "2.10.0"])
def test_a_newer_config_is_left_alone(user_config, version, monkeypatch):
    before = _set_version(user_config, version)
    with pytest.raises(NewerConfigError):
        Config(str(user_config))
    with pytest.raises(NewerConfigError):
        Config.update_file(str(user_config))

    console = MagicMock()
    monkeypatch.setattr(cli, "console", console)
    monkeypatch.setattr("streamrip.rip.logging_setup.install", MagicMock())
    CliRunner().invoke(cli.rip, ["--config-path", str(user_config), "url", "x"])

    printed = " ".join(str(c.args[0]) for c in console.print.call_args_list)
    assert version in printed
    assert "config reset" not in printed
    assert user_config.read_text() == before


@pytest.mark.parametrize("version", ["2.0.6", "unknown"])
def test_an_older_config_is_backed_up_then_migrated(user_config, version):
    before = _set_version(user_config, version)
    with pytest.raises(OutdatedConfigError):
        Config(str(user_config))

    backup = Config.update_file(str(user_config))

    assert backup == f"{user_config}.v{version}.bak"
    with open(backup) as f:
        assert f.read() == before
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(backup).st_mode) == 0o600
    migrated = Config(str(user_config)).session
    assert migrated.misc.version == CURRENT_CONFIG_VERSION
    assert migrated.deezer.arl == "secret"


def test_a_failed_rewrite_in_place_restores_the_config(user_config, monkeypatch):
    before = user_config.read_text()
    real_fsync = os.fsync
    calls = []

    def fail_once(fd):
        calls.append(fd)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(config_module.os, "fsync", fail_once)
    with pytest.raises(OSError, match="No space"):
        config_module._write_config_in_place(str(user_config), "new")
    assert user_config.read_text() == before


def test_a_config_that_cannot_be_restored_is_saved_elsewhere(
    user_config, tmp_path, monkeypatch, caplog
):
    before = user_config.read_text()
    rescue = tmp_path / "rescue"
    rescue.mkdir()
    monkeypatch.setattr(config_module.tempfile, "tempdir", str(rescue))

    def damage(file, _data):
        file.write(b"x")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config_module, "_overwrite", damage)
    with pytest.raises(OSError, match="No space"):
        config_module._write_config_in_place(str(user_config), "new")

    (copy,) = rescue.iterdir()
    assert copy.read_text() == before
    assert str(copy) in caplog.text
    if os.name == "posix":
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600


def test_a_failed_backup_keeps_the_earlier_one(user_config, monkeypatch):
    _set_version(user_config, "2.0.6")
    backup = user_config.with_name("config.toml.v2.0.6.bak")
    backup.write_text("earlier")
    disk_full = MagicMock(side_effect=OSError(28, "No space left on device"))
    monkeypatch.setattr(config_module.os, "fsync", disk_full)

    assert config_module._backup_config(str(user_config), "new", "2.0.6") is None

    assert backup.read_text() == "earlier"
    assert len(os.listdir(user_config.parent)) == 2


# ── Shared requests ──────────────────────────────────────────────────────────


async def test_cancelling_one_caller_leaves_the_others_their_result():
    cache: _TaskCache[str, int] = _TaskCache()
    release = asyncio.Event()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await release.wait()
        return 7

    first = asyncio.create_task(cache.get_or_create("k", fetch))
    second = asyncio.create_task(cache.get_or_create("k", fetch))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    release.set()

    assert await second == 7
    assert first.cancelled()
    assert await cache.get_or_create("k", fetch) == 7
    assert calls == 1


async def test_a_failed_request_is_retried():
    cache: _TaskCache[str, int] = _TaskCache()
    outcomes = iter([OSError("network"), 7])

    async def fetch():
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with pytest.raises(OSError, match="network"):
        await cache.get_or_create("k", fetch)
    assert not cache.has_pending("k")
    assert await cache.get_or_create("k", fetch) == 7


async def test_cancelling_one_track_leaves_the_url_batch_to_the_others():
    client = DeezerClient(Config.defaults())
    runs = []

    async def resolve(fmt):
        runs.append(fmt)
        await asyncio.sleep(0.01)

    client._batch_resolve_urls = resolve
    first, second = (
        asyncio.create_task(client._ensure_url_batch("FLAC")) for _ in range(2)
    )
    await asyncio.sleep(0)
    first.cancel()

    await second
    await client._ensure_url_batch("FLAC")
    assert first.cancelled()
    assert runs == ["FLAC"]
