"""Tidal hi-res tracks: a DASH manifest, then segments joined into one file."""

import asyncio
import base64
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from mutagen.flac import FLAC

from streamrip.client.downloadable import TidalDashDownloadable
from streamrip.client.tidal import TidalClient
from streamrip.config import Config
from streamrip.exceptions import NonStreamableError

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

MANIFEST = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>
<Representation id="0" codecs="flac" bandwidth="1">
<SegmentTemplate timescale="96000" {attributes}>
<SegmentTimeline>{timeline}</SegmentTimeline>
</SegmentTemplate></Representation></AdaptationSet></Period></MPD>"""
ATTRIBUTES = 'initialization="u/init?t=1" media="u/$Number$?t=1" startNumber="1"'


def _encode(attributes=ATTRIBUTES, timeline='<S d="9" r="2"/><S d="4"/>'):
    xml = MANIFEST.format(attributes=attributes, timeline=timeline)
    return base64.b64encode(xml.encode()).decode()


def _client():
    client = TidalClient(Config.defaults())
    client.session = MagicMock()
    return client


def _ffmpeg(*args):
    cmd = ["ffmpeg", "-y", "-loglevel", "error", *map(str, args)]
    return subprocess.run(cmd, check=True, capture_output=True).stdout


def _audio_md5(path):
    return _ffmpeg("-i", path, "-c:a", "pcm_s32le", "-f", "md5", "-")


# ── Manifest ─────────────────────────────────────────────────────────────────


def test_manifest_lists_the_initialization_segment_then_all_the_others():
    manifest = _client()._parse_dash_manifest(_encode())
    assert manifest["codecs"] == "flac"
    assert manifest["urls"] == ["u/init?t=1"] + [f"u/{i}?t=1" for i in range(1, 5)]


@pytest.mark.parametrize(
    "bad",
    [
        {"attributes": 'media="u/$Number$"'},
        {"timeline": '<S d="9" r="-1"/>'},
        {"timeline": ""},
    ],
)
def test_a_manifest_that_would_give_a_truncated_track_is_refused(bad):
    with pytest.raises(Exception, match="DASH manifest"):
        _client()._parse_dash_manifest(_encode(**bad))


async def test_get_downloadable_keeps_every_segment(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/ffmpeg")
    client = _client()
    client._api_request = AsyncMock(
        return_value={"manifest": _encode(), "manifestMimeType": "application/dash+xml"}
    )
    downloadable = await client.get_downloadable("1", 3)
    assert isinstance(downloadable, TidalDashDownloadable)
    assert len(downloadable.urls) == 5
    assert downloadable.extension == "flac"


async def test_without_ffmpeg_the_cd_quality_is_used(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    bts = base64.b64encode(b'{"urls": ["u/cd.flac"], "codecs": "flac"}').decode()
    client = _client()
    client._api_request = AsyncMock(
        side_effect=[
            {"manifest": _encode(), "manifestMimeType": "application/dash+xml"},
            {"manifest": bts, "manifestMimeType": "application/vnd.tidal.bts"},
        ]
    )
    downloadable = await client.get_downloadable("1", 3)
    assert downloadable.url == "u/cd.flac"
    assert client._api_request.await_args.args[1]["audioquality"] == "LOSSLESS"


# ── Download ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def segments(tmp_path_factory):
    """A 24-bit FLAC cut into segments, its header blanked as in a live stream."""
    folder = tmp_path_factory.mktemp("dash")
    source = folder / "source.flac"
    _ffmpeg(
        *("-f", "lavfi", "-i", "sine=sample_rate=96000:duration=6"),
        *("-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"),
        source,
    )
    _ffmpeg(
        *("-i", source, "-c", "copy", "-strict", "-2", "-f", "dash"),
        *("-seg_duration", "1", "-use_template", "1", "-use_timeline", "1"),
        *("-init_seg_name", "0.mp4", "-media_seg_name", "$Number$.mp4"),
        folder / "m.mpd",
    )
    init = bytearray((folder / "0.mp4").read_bytes())
    # dfLa: 4 bytes of version, 4 of block header, then STREAMINFO, which ends
    # with a 36-bit sample count and a 16-byte MD5.
    info = init.index(b"dfLa") + 12
    init[info + 13] &= 0xF0
    init[info + 14 : info + 34] = bytes(20)
    count = len(list(folder.glob("*.mp4")))
    assert count > 3
    media = [(folder / f"{i}.mp4").read_bytes() for i in range(1, count)]
    return source, [bytes(init), *media]


@pytest.fixture
async def cdn():
    """Serve ``cdn.bodies[i]`` at /i, or a 404 when it is None."""
    state = MagicMock(bodies=[])

    async def handle(request):
        body = state.bodies[int(request.match_info["i"])]
        if body == "hang":
            await asyncio.sleep(30)
        return web.Response(body=body, status=404 if body is None else 200)

    app = web.Application()
    app.router.add_get("/{i}", handle)
    srv = TestServer(app)
    await srv.start_server()
    async with aiohttp.ClientSession() as session:

        def downloadable(bodies):
            state.bodies = bodies
            urls = [str(srv.make_url(f"/{i}")) for i in range(len(bodies))]
            result = TidalDashDownloadable(session, urls, "flac")
            result.resume = result.validate_audio = True  # as Track does
            return result

        yield downloadable
    await srv.close()


@needs_ffmpeg
async def test_the_whole_track_is_written_with_a_valid_header(tmp_path, segments, cdn):
    source, bodies = segments
    path = tmp_path / "a: track.flac"
    received = []

    await cdn(bodies).download(str(path), received.append)

    info = FLAC(path).info
    assert info.length == pytest.approx(6)
    assert (info.sample_rate, info.bits_per_sample) == (96000, 24)
    assert info.md5_signature == FLAC(source).info.md5_signature != 0
    assert _audio_md5(path) == _audio_md5(source)
    assert sum(received) == sum(map(len, bodies))
    assert list(tmp_path.iterdir()) == [path]


@needs_ffmpeg
@pytest.mark.parametrize("broken", [None, b"not audio"])
async def test_a_broken_stream_leaves_no_file(tmp_path, segments, cdn, broken):
    bodies = list(segments[1])
    if broken is None:
        bodies[2] = None
    else:
        bodies = [broken] * 3
    with pytest.raises((aiohttp.ClientResponseError, NonStreamableError)):
        await cdn(bodies).download(str(tmp_path / "a.flac"), lambda _: None)
    assert list(tmp_path.iterdir()) == []


@needs_ffmpeg
async def test_a_cancelled_download_leaves_no_file(tmp_path, segments, cdn):
    bodies = [*segments[1][:2], "hang"]
    task = asyncio.create_task(
        cdn(bodies).download(str(tmp_path / "a.flac"), lambda _: None)
    )
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(tmp_path.iterdir()) == []


async def test_a_missing_ffmpeg_is_reported_before_downloading(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    session = MagicMock()
    with pytest.raises(NonStreamableError, match="FFmpeg"):
        await TidalDashDownloadable(session, ["u"], "flac").download(
            str(tmp_path / "a.flac"), lambda _: None
        )
    session.get.assert_not_called()
