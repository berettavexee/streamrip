"""Regression tests for resumable, atomically published downloads."""

import asyncio
import gzip
import http.server
import random
import threading
from pathlib import Path
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import web
from Cryptodome.Cipher import Blowfish

import streamrip.client.downloadable as downloadable_module
from streamrip.client.downloadable import (
    BasicDownloadable,
    DeezerDownloadable,
    SoundcloudDownloadable,
    TidalDownloadable,
    _resume_offset,
    _validate_downloaded_size,
    _write_resume_metadata,
    fast_async_download,
)
from streamrip.exceptions import NonStreamableError

# What identifies a representation: without it, nothing is resumed.
VALIDATORS = {"ETag": '"v1"'}


class _RangeServer:
    """Small HTTP server with scripted Range responses."""

    def __init__(self, payload: bytes, mode: str, validators=None):
        self.payload = payload
        self.validators = VALIDATORS if validators is None else validators
        self.mode = mode
        self.validators_on_416 = False
        self.ranges: list[str | None] = []
        self.if_ranges: list[str | None] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                range_header = self.headers.get("Range")
                outer.ranges.append(range_header)
                outer.if_ranges.append(self.headers.get("If-Range"))
                if outer.mode == "complete" and range_header:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(outer.payload)}")
                    if outer.validators_on_416:
                        for name, value in outer.validators.items():
                            self.send_header(name, value)
                    self.end_headers()
                    return
                if range_header and outer.mode == "resume":
                    offset = int(range_header.removeprefix("bytes=").removesuffix("-"))
                    body = outer.payload[offset:]
                    self.send_response(206)
                    self.send_header(
                        "Content-Range",
                        f"bytes {offset}-{len(outer.payload) - 1}/{len(outer.payload)}",
                    )
                elif range_header and outer.mode == "wrong-offset":
                    body = outer.payload
                    self.send_response(206)
                    self.send_header(
                        "Content-Range",
                        f"bytes 0-{len(outer.payload) - 1}/{len(outer.payload)}",
                    )
                else:
                    body = outer.payload
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                for name, value in outer.validators.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/audio"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def payload():
    return b"0123456789abcdef"


def _seed_part(part: Path, data: bytes, url: str, total: int, headers=None):
    """Create a partial and its identity outside async file-operation lint rules."""
    part.write_bytes(data)
    _write_resume_metadata(
        str(part), url, total, VALIDATORS if headers is None else headers
    )


async def test_requests_resume_appends_only_after_valid_content_range(
    tmp_path, payload
):
    server = _RangeServer(payload, "resume")
    part = tmp_path / "track.flac.part"
    _seed_part(part, payload[:5], server.url, len(payload))
    try:
        await fast_async_download(
            str(part), server.url, {}, lambda _n: None, resume=True
        )
    finally:
        server.close()

    assert server.ranges == ["bytes=5-"]
    assert part.read_bytes() == payload


async def test_requests_restarts_when_server_ignores_range(tmp_path, payload):
    server = _RangeServer(payload, "ignore")
    part = tmp_path / "track.flac.part"
    _seed_part(part, b"old", server.url, len(payload))
    try:
        await fast_async_download(
            str(part), server.url, {}, lambda _n: None, resume=True
        )
    finally:
        server.close()

    assert server.ranges == ["bytes=3-"]
    assert part.read_bytes() == payload


async def test_requests_retries_without_range_after_wrong_offset(tmp_path, payload):
    server = _RangeServer(payload, "wrong-offset")
    part = tmp_path / "track.flac.part"
    _seed_part(part, payload[:5], server.url, len(payload))
    try:
        await fast_async_download(
            str(part), server.url, {}, lambda _n: None, resume=True
        )
    finally:
        server.close()

    assert server.ranges == ["bytes=5-", None]
    assert part.read_bytes() == payload


async def test_requests_accepts_already_complete_part_on_416(tmp_path, payload):
    server = _RangeServer(payload, "complete")
    part = tmp_path / "track.flac.part"
    _seed_part(part, payload, server.url, len(payload))
    try:
        await fast_async_download(
            str(part), server.url, {}, lambda _n: None, resume=True
        )
    finally:
        server.close()

    assert server.ranges == [f"bytes={len(payload)}-"]
    assert part.read_bytes() == payload


async def _download(url: str, part: Path, use_aiohttp: bool) -> None:
    """Resume *part* with either of the two download implementations."""
    if not use_aiohttp:
        await fast_async_download(str(part), url, {}, lambda _n: None, resume=True)
        return
    async with aiohttp.ClientSession() as session:
        downloadable = DeezerDownloadable(
            session, {"id": 1, "url": url, "quality": 2, "quality_to_size": [0] * 3}
        )
        downloadable.resume = True
        await downloadable._download(str(part), lambda _n: None)


@pytest.mark.parametrize("use_aiohttp", [False, True])
async def test_a_complete_part_of_another_file_is_downloaded_again(
    tmp_path, use_aiohttp
):
    """Same size, but the 416 says the file is not the one the part came from."""
    new = b"N" * 30_000
    dates = {"old": "Mon, 01 Jan 2024 00:00:00 GMT", "new": "x"}
    server = _RangeServer(
        new, "complete", {"ETag": 'W/"2"', "Last-Modified": dates["new"]}
    )
    server.validators_on_416 = True
    part = tmp_path / "track.flac.part"
    _seed_part(
        part,
        b"O" * len(new),
        server.url,
        len(new),
        {"ETag": 'W/"1"', "Last-Modified": dates["old"]},
    )
    try:
        await _download(server.url, part, use_aiohttp)
    finally:
        server.close()

    assert part.read_bytes() == new
    # A weak ETag is not allowed in If-Range: the date is sent instead.
    assert server.if_ranges == [dates["old"], None]


async def test_atomic_download_preserves_destination_and_part_on_network_error(
    tmp_path, monkeypatch
):
    async def fail(path, _url, _headers, _callback, resume=False):
        assert resume is True
        await asyncio.to_thread(Path(path).write_bytes, b"partial")

    monkeypatch.setattr(downloadable_module, "fast_async_download", fail)
    destination = tmp_path / "track.flac"
    destination.write_bytes(b"known-good")
    downloadable = BasicDownloadable(MagicMock(), "https://example.invalid/a", "flac")
    downloadable.resume = True

    # The fake raises after writing the partial.
    async def fail_after_write(path, _url, _headers, _callback, resume=False):
        await fail(path, _url, _headers, _callback, resume)
        raise OSError("connection lost")

    monkeypatch.setattr(downloadable_module, "fast_async_download", fail_after_write)
    with pytest.raises(OSError, match="connection lost"):
        await downloadable.download(str(destination), lambda _n: None)

    assert destination.read_bytes() == b"known-good"
    assert (tmp_path / "track.flac.part").read_bytes() == b"partial"


async def test_atomic_download_validates_before_replacing(tmp_path, monkeypatch):
    fixture = await asyncio.to_thread(Path("tests/silence_10s.flac").read_bytes)

    async def write_audio(path, url, _headers, _callback, resume=False):
        await asyncio.to_thread(Path(path).write_bytes, fixture)
        _write_resume_metadata(path, url, len(fixture), {})

    monkeypatch.setattr(downloadable_module, "fast_async_download", write_audio)
    destination = tmp_path / "track.flac"
    downloadable = BasicDownloadable(MagicMock(), "https://example.invalid/a", "flac")
    downloadable.resume = True
    downloadable.validate_audio = True
    real_check = downloadable_module.check_integrity
    extensions = []

    def check_with_extension(path, extension):
        extensions.append(extension)
        return real_check(path, extension)

    monkeypatch.setattr(downloadable_module, "check_integrity", check_with_extension)
    await downloadable.download(str(destination), lambda _n: None)

    assert extensions == ["flac"]
    assert destination.read_bytes() == fixture
    assert not (tmp_path / "track.flac.part").exists()
    assert not (tmp_path / "track.flac.part.meta").exists()


async def test_atomic_download_rejects_invalid_audio_without_touching_destination(
    tmp_path, monkeypatch
):
    async def write_invalid(path, _url, _headers, _callback, resume=False):
        await asyncio.to_thread(Path(path).write_bytes, b"not audio")

    monkeypatch.setattr(downloadable_module, "fast_async_download", write_invalid)
    destination = tmp_path / "track.flac"
    destination.write_bytes(b"known-good")
    downloadable = BasicDownloadable(MagicMock(), "https://example.invalid/a", "flac")
    downloadable.resume = True
    downloadable.validate_audio = True

    with pytest.raises(NonStreamableError, match="integrity"):
        await downloadable.download(str(destination), lambda _n: None)

    assert destination.read_bytes() == b"known-good"
    assert not (tmp_path / "track.flac.part").exists()


def test_encrypted_resume_requires_complete_blowfish_segment(tmp_path):
    part = tmp_path / "track.flac.part"
    part.write_bytes(b"x" * 6143)
    assert _resume_offset(str(part), True, alignment=6144) == 0
    part.write_bytes(b"x" * 6144)
    assert _resume_offset(str(part), True, alignment=6144) == 6144


def _encrypt_deezer_payload(key: bytes, payload: bytes) -> bytes:
    """Encrypt the same independent blocks that DeezerDownloadable decrypts."""
    iv = b"\x00\x01\x02\x03\x04\x05\x06\x07"
    output = bytearray()
    for start in range(0, len(payload), 6144):
        block = payload[start : start + 6144]
        if len(block) >= 2048:
            output += Blowfish.new(key, Blowfish.MODE_CBC, iv).encrypt(block[:2048])
            output += block[2048:]
        else:
            output += block
    return bytes(output)


def _decrypt_deezer_payload(
    downloadable: DeezerDownloadable, key: bytes, payload: bytes
) -> bytes:
    full = len(payload) - (len(payload) % 6144)
    output = bytearray(downloadable._decrypt_stream_segments(key, payload[:full]))
    carry = payload[full:]
    if len(carry) >= 2048:
        output += downloadable._decrypt_chunk(key, carry[:2048]) + carry[2048:]
    else:
        output += carry
    return bytes(output)


async def test_deezer_encrypted_resume_at_segment_boundary(tmp_path):
    track_id = "12345"
    key = DeezerDownloadable._generate_blowfish_key(track_id)
    plain = bytes(range(256)) * 60  # 15360 bytes: two segments plus a short tail
    encrypted = _encrypt_deezer_payload(key, plain)
    expected = _decrypt_deezer_payload(
        DeezerDownloadable(
            MagicMock(), {"id": track_id, "url": "https://x/media/a.flac", "quality": 2}
        ),
        key,
        encrypted,
    )
    assert expected == plain

    async def handler(request):
        offset = int(request.headers["Range"].removeprefix("bytes=").removesuffix("-"))
        body = encrypted[offset:]
        return web.Response(
            status=206,
            body=body,
            headers={
                "Content-Range": f"bytes {offset}-{len(encrypted) - 1}/{len(encrypted)}",
                "Content-Length": str(len(body)),
                **VALIDATORS,
            },
        )

    app = web.Application()
    app.router.add_get("/media/track.flac", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/media/track.flac"
    part = tmp_path / "track.flac.part"
    _seed_part(part, plain[:6144], url, len(encrypted))
    try:
        async with aiohttp.ClientSession() as session:
            downloadable = DeezerDownloadable(
                session,
                {
                    "id": track_id,
                    "url": url,
                    "quality": 2,
                    "quality_to_size": [0, 0, len(encrypted)],
                },
            )
            downloadable.resume = True
            await downloadable._download(str(part), lambda _n: None)
    finally:
        await runner.cleanup()

    assert part.read_bytes() == plain


async def test_requests_restarts_when_part_url_identity_differs(tmp_path, payload):
    server = _RangeServer(payload, "resume")
    part = tmp_path / "track.flac.part"
    _seed_part(part, payload[:5], "https://example.invalid/other", len(payload))
    try:
        await fast_async_download(
            str(part), server.url, {}, lambda _n: None, resume=True
        )
    finally:
        server.close()

    assert server.ranges == [None]
    assert part.read_bytes() == payload


async def test_requests_restarts_when_resource_version_changed(tmp_path):
    old = b"old-version-payload"
    new = b"new-version-payload-with-different-size"
    server = _RangeServer(new, "resume")
    part = tmp_path / "track.flac.part"
    _seed_part(part, old[:5], server.url, len(old))
    try:
        await fast_async_download(
            str(part), server.url, {}, lambda _n: None, resume=True
        )
    finally:
        server.close()

    assert server.ranges == ["bytes=5-", None]
    assert part.read_bytes() == new


@pytest.mark.parametrize(
    ("validators", "resumed"),
    [
        ({}, False),
        ({"ETag": 'W/"v1"'}, False),
        ({"ETag": '"v1"'}, True),
        # All that Deezer's CDN sends.
        ({"Last-Modified": "Fri, 02 Oct 2026 10:41:12 GMT"}, True),
    ],
)
async def test_a_part_is_resumed_only_when_it_can_be_identified(
    tmp_path, validators, resumed
):
    """Two bodies of the same size used to be spliced together."""
    old, new = b"OLD-version-payload-AAAA", b"NEW-version-payload-BBBB"
    server = _RangeServer(old if resumed else new, "resume", validators)
    part = tmp_path / "track.flac.part"
    _seed_part(part, old[:12], server.url, len(old), validators)
    try:
        await fast_async_download(
            str(part), server.url, {}, lambda _n: None, resume=True
        )
    finally:
        server.close()

    assert server.ranges == (["bytes=12-"] if resumed else [None])
    assert part.read_bytes() == (old if resumed else new)


def test_size_validation_preserves_short_part_but_removes_oversized_part(tmp_path):
    part = tmp_path / "track.flac.part"
    _seed_part(part, b"short", "https://example.invalid/a", 10)
    with pytest.raises(NonStreamableError, match="expected 10"):
        _validate_downloaded_size(str(part), 10)
    assert part.read_bytes() == b"short"
    assert Path(f"{part}.meta").exists()

    _seed_part(part, b"too long", "https://example.invalid/a", 3)
    with pytest.raises(NonStreamableError, match="expected 3"):
        _validate_downloaded_size(str(part), 3)
    assert not part.exists()
    assert not Path(f"{part}.meta").exists()


async def test_requests_cancellation_waits_for_worker_to_stop(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    class Response:
        status_code = 200

        def __init__(self):
            self.headers = {"Content-Length": "4"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            exited.set()

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield b"ab"
            started.set()
            release.wait(timeout=2)
            yield b"cd"

    monkeypatch.setattr(
        downloadable_module.requests, "get", lambda *_args, **_kwargs: Response()
    )
    part = tmp_path / "track.flac.part"
    task = asyncio.create_task(
        fast_async_download(
            str(part), "https://example.invalid/a", {}, lambda _n: None, resume=True
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0.05)
        finished_early = task.done()
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert not finished_early
    assert exited.is_set()
    assert await asyncio.to_thread(part.read_bytes) == b"ab"
    assert await asyncio.to_thread(Path(f"{part}.meta").exists)


async def test_tidal_mqa_resume_separates_encrypted_and_decrypted_parts(
    tmp_path, monkeypatch
):
    tidal = TidalDownloadable(
        MagicMock(), "https://example.invalid/a", "flac", "key", None
    )
    tidal.resume = True
    part = tmp_path / "track.flac.part"
    encrypted_path = Path(f"{part}.encrypted")

    async def fake_download(path, _callback):
        assert path == str(encrypted_path)
        await asyncio.to_thread(Path(path).write_bytes, b"encrypted")

    async def fake_decrypt(path, key):
        assert path == str(encrypted_path)
        assert key == "key"
        return b"plain"

    monkeypatch.setattr(tidal.downloadable, "_download", fake_download)
    monkeypatch.setattr(tidal, "_decrypt_mqa_file", fake_decrypt)
    await tidal._download(str(part), lambda _n: None)

    assert await asyncio.to_thread(part.read_bytes) == b"plain"
    assert not await asyncio.to_thread(encrypted_path.exists)


async def test_soundcloud_original_resume_separates_source_and_conversion(
    tmp_path, monkeypatch
):
    soundcloud = SoundcloudDownloadable(
        MagicMock(), {"type": "original", "url": "https://example.invalid/a"}
    )
    soundcloud.resume = True
    part = tmp_path / "track.flac.part"
    source_path = Path(f"{part}.source")

    async def fake_download(_self, path, _callback):
        assert path == str(source_path)
        await asyncio.to_thread(Path(path).write_bytes, b"encrypted")
        _write_resume_metadata(path, "https://example.invalid/a", 9, {})

    class FakeEngine:
        def __init__(self, filename):
            assert filename == str(source_path)

        async def convert(self, destination):
            assert destination == str(part)
            assert await asyncio.to_thread(source_path.read_bytes) == b"encrypted"
            await asyncio.to_thread(Path(destination).write_bytes, b"converted")

    monkeypatch.setattr(BasicDownloadable, "_download", fake_download)
    monkeypatch.setattr(downloadable_module.converter, "FLAC", FakeEngine)
    await soundcloud._download_original(str(part), lambda _n: None)

    assert await asyncio.to_thread(part.read_bytes) == b"converted"
    assert not await asyncio.to_thread(source_path.exists)
    assert not await asyncio.to_thread(Path(f"{source_path}.meta").exists)


@pytest.fixture
async def gzip_url():
    """URL of a server that compresses its body whatever the client accepts."""
    accepted = []

    async def handler(request):
        accepted.append(request.headers.get("Accept-Encoding"))
        return web.Response(
            body=gzip.compress(GZIP_PAYLOAD), headers={"Content-Encoding": "gzip"}
        )

    app = web.Application()
    app.router.add_get("/audio", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}/audio", accepted
    await runner.cleanup()


# Random, so that it stays above the size under which Deezer expects an error
GZIP_PAYLOAD = random.Random(0).randbytes(30_000) + bytes(30_000)


async def test_requests_accepts_a_compressed_body(tmp_path, gzip_url):
    url, accepted = gzip_url
    part = tmp_path / "track.flac.part"

    await fast_async_download(str(part), url, {}, lambda _n: None, resume=True)

    assert part.read_bytes() == GZIP_PAYLOAD
    assert [p.name for p in tmp_path.iterdir()] == [part.name]
    assert accepted == ["identity"]


async def test_deezer_accepts_a_compressed_body(tmp_path, gzip_url):
    url, accepted = gzip_url
    path = tmp_path / "track.flac"
    async with aiohttp.ClientSession() as session:
        downloadable = DeezerDownloadable(
            session, {"url": url, "quality": 2, "id": "1", "quality_to_size": [0] * 3}
        )
        downloadable.resume = True
        await downloadable.download(str(path), lambda _n: None)

    assert path.read_bytes() == GZIP_PAYLOAD
    assert accepted == ["identity"]
