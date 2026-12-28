"""Read-only audio verification and its CLI exit codes."""

import asyncio
import hashlib
import io
import json
import logging
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from mutagen.flac import FLAC, Picture
from rich.console import Console

from streamrip.rip.cli import verify as verify_command
from streamrip.rip.verify import (
    FileVerification,
    VerifyEnvironmentError,
    verify_directory,
    write_json_report,
)


@pytest.fixture(autouse=True)
def _no_logging_during_cli_invoke():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _read(path):
    return Path(path).read_bytes()


def _write(path, data):
    Path(path).write_bytes(data)


def _copy_fixture(folder, name="track.flac"):
    destination = Path(folder) / name
    shutil.copyfile("tests/silence_10s.flac", destination)
    return destination


def _fingerprint(path):
    stat = Path(path).stat()
    return hashlib.sha256(_read(path)).hexdigest(), stat.st_mtime_ns


def _wrong_signature(path):
    data = bytearray(_read(path))
    # STREAMINFO starts after fLaC and its four-byte metadata header. Its MD5
    # field is 18 bytes into that block and occupies the following 16 bytes.
    data[26:42] = b"\x01" * 16
    _write(path, data)


async def test_verify_flac_md5_json_and_read_only(tmp_path):
    path = _copy_fixture(tmp_path)
    before = _fingerprint(path)

    report = await verify_directory(str(tmp_path), workers=1)

    assert report.failed == 0
    item = report.files[0]
    assert item.ok, item.errors
    assert item.flac["md5_match"] is True
    assert item.flac["expected_md5"] == item.flac["actual_md5"]
    assert item.flac["bits_per_sample"] == 16
    assert _fingerprint(path) == before

    json_path = tmp_path / "report.json"
    await asyncio.to_thread(write_json_report, report, str(json_path))
    data = json.loads(await asyncio.to_thread(_read, json_path))
    assert data["version"] == 1
    assert data["summary"] == {
        "total": 1,
        "passed": 1,
        "failed": 0,
        "files_with_warnings": 1,
    }
    assert data["files"][0]["path"] == "track.flac"


async def test_verify_detects_wrong_streaminfo_md5_without_modifying_file(tmp_path):
    path = _copy_fixture(tmp_path)
    _wrong_signature(path)
    before = _fingerprint(path)

    report = await verify_directory(str(tmp_path))

    item = report.files[0]
    assert report.failed == 1
    assert item.flac["md5_match"] is False
    assert any("MD5 mismatch" in error for error in item.errors)
    assert _fingerprint(path) == before


async def test_verify_detects_truncated_flac_without_modifying_file(tmp_path):
    path = _copy_fixture(tmp_path)
    _write(path, _read(path)[:-100])
    before = _fingerprint(path)

    report = await verify_directory(str(tmp_path))

    item = report.files[0]
    assert report.failed == 1
    assert item.errors
    assert _fingerprint(path) == before


async def test_verify_summarizes_tags_and_embedded_cover(tmp_path):
    path = _copy_fixture(tmp_path)
    audio = FLAC(path)
    audio["title"] = "A title"
    audio["artist"] = "An artist"
    audio["album"] = "An album"
    audio["date"] = "2026"
    audio["tracknumber"] = "7"
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = _read("tests/1x1_pixel.jpg")
    audio.add_picture(picture)
    audio.save()

    report = await verify_directory(str(tmp_path))

    item = report.files[0]
    assert item.ok, item.errors
    assert item.tags == {
        "title": "A title",
        "artist": "An artist",
        "album": "An album",
        "date": "2026",
        "tracknumber": "7",
    }
    assert item.missing_tags == []
    assert item.covers == {
        "count": 1,
        "total_bytes": len(picture.data),
        "mime_types": ["image/jpeg"],
    }
    assert item.warnings == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_verify_24_bit_flac_uses_24_bit_pcm_md5(tmp_path):
    path = tmp_path / "24-bit.flac"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            "tests/silence_10s.flac",
            "-c:a",
            "flac",
            "-sample_fmt",
            "s32",
            "-bits_per_raw_sample",
            "24",
            str(path),
        ],
        check=True,
        capture_output=True,
    )

    report = await verify_directory(str(tmp_path))

    item = report.files[0]
    assert item.ok, item.errors
    assert item.flac["bits_per_sample"] == 24
    assert item.flac["md5_match"] is True


async def test_verify_rejects_invalid_audio_and_empty_directory(tmp_path):
    _write(tmp_path / "bad.mp3", b"not an mp3")
    report = await verify_directory(str(tmp_path))
    assert report.failed == 1
    assert report.files[0].errors

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(VerifyEnvironmentError, match="No supported audio files"):
        await verify_directory(str(empty))


async def test_verify_bounds_concurrent_workers(tmp_path):
    for index in range(6):
        _write(tmp_path / f"{index}.mp3", b"fixture")
    active = 0
    maximum = 0

    async def fake_verify(path, _root, _ffmpeg):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.02)
        active -= 1
        return FileVerification(path=Path(path).name, format="MP3")

    with patch("streamrip.rip.verify.verify_file", new=fake_verify):
        report = await verify_directory(str(tmp_path), workers=2)

    assert len(report.files) == 6
    assert maximum == 2


def _invoke_cli(path, *args):
    with patch("streamrip.rip.cli.console", MagicMock()):
        return CliRunner().invoke(
            verify_command,
            [str(path), *args],
            obj={"config": MagicMock()},
        )


def test_verify_cli_exit_codes_and_json(tmp_path):
    valid = tmp_path / "valid"
    valid.mkdir()
    _copy_fixture(valid)
    report_path = tmp_path / "cli-report.json"
    result = _invoke_cli(valid, "--json", str(report_path))
    assert result.exit_code == 0, result.output
    assert json.loads(_read(report_path))["summary"]["failed"] == 0

    audio_path = valid / "track.flac"
    before = _fingerprint(audio_path)
    overwrite = _invoke_cli(valid, "--json", str(audio_path))
    assert overwrite.exit_code == 2
    assert _fingerprint(audio_path) == before

    invalid = tmp_path / "invalid"
    invalid.mkdir()
    bad_path = _copy_fixture(invalid)
    _wrong_signature(bad_path)
    assert _invoke_cli(invalid).exit_code == 1

    with patch("streamrip.rip.verify.shutil.which", return_value=None):
        assert _invoke_cli(valid).exit_code == 2


def test_verify_cli_prints_brackets_literally(tmp_path):
    """File names are not Rich markup: "[remix]" must survive, "[/b]" not crash."""
    (tmp_path / "Bad [remix].flac").write_bytes(b"not audio")
    odd = tmp_path / "Odd ["
    odd.mkdir()
    (odd / "b].flac").write_bytes(b"not audio")
    output = io.StringIO()

    with patch("streamrip.rip.cli.console", Console(file=output, width=500)):
        result = CliRunner().invoke(
            verify_command, [str(tmp_path)], obj={"config": MagicMock()}
        )

    assert result.exit_code == 1, result.exception
    assert "Bad [remix].flac: " in output.getvalue()
    assert "Odd [/b].flac: " in output.getvalue()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
@pytest.mark.parametrize("bits", [8, 12, 20])
async def test_verify_accepts_uncommon_bit_depths(tmp_path, bits):
    shutil.copyfile(f"tests/tone_{bits}bit.flac", tmp_path / "tone.flac")

    item = (await verify_directory(str(tmp_path))).files[0]

    assert item.ok, item.errors
    assert item.flac["bits_per_sample"] == bits
    compared = bits == 8
    assert item.flac["md5_match"] is (True if compared else None)
    assert any("MD5 not compared" in w for w in item.warnings) is not compared


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_verify_detects_damage_without_a_comparable_md5(tmp_path):
    data = bytearray(_read("tests/tone_20bit.flac"))
    data[-200] ^= 0xFF
    _write(tmp_path / "tone.flac", data)

    item = (await verify_directory(str(tmp_path))).files[0]

    assert not item.ok
