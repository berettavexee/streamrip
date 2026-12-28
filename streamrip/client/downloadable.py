import asyncio
import base64
import functools
import hashlib
import itertools
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Optional

import aiofiles
import aiohttp
import m3u8
import requests
from Cryptodome.Cipher import AES, Blowfish
from Cryptodome.Util import Counter

from .. import converter
from ..exceptions import NonStreamableError
from ..utils.integrity import check_integrity

logger = logging.getLogger("streamrip")

# Timeouts for the sessions that download audio. aiohttp's default gives a
# request 300 s in total, body included: a FLAC that takes longer to arrive --
# a slow link, or six downloads sharing one -- failed every time, and the retry
# started over under the same limit. A stalled connection is what must be cut,
# not a slow one: no total, 30 s without receiving anything.
SESSION_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=30)

# requests (the plain downloads) has no timeout unless given one, so a stalled
# connection hung the worker thread forever. (connect, read): read is the
# longest wait for the next bytes, not for the whole file.
REQUESTS_TIMEOUT = (15, 60)


BLOWFISH_SECRET = "g4el58wc0zvf9na1"


def generate_temp_path(url: str):
    return os.path.join(
        tempfile.gettempdir(),
        f"__streamrip_{hash(url)}_{time.time()}.download",
    )


def discard_partial_file(path: str) -> None:
    """Delete a partially written download so no truncated file is left behind.

    A half-written file that survives a failed download can be picked up by the
    tagging and integrity stages and end up recorded as a successful download.
    Every download path must therefore clean up after itself on error.

    Args:
        path: Path to the file being written when the download failed.
    """
    try:
        os.remove(path)
    except OSError:
        pass


def _content_range_total(value: str | None) -> int | None:
    """Return the total size in Content-Range, including ``bytes */N``."""
    match = re.search(r"/(\d+|\*)$", value or "")
    if not match or match.group(1) == "*":
        return None
    return int(match.group(1))


def _canonical_url(url: str) -> str:
    """Remove short-lived query signatures and fragments from a resource URL."""
    return url.split("#", 1)[0].split("?", 1)[0]


def _has_validator(metadata: dict) -> bool:
    """Tell whether resume metadata can identify the representation it describes.

    The URL and the size are not enough: a file replaced by another one of the
    same size would be resumed, and the result would mix both. A weak ETag only
    promises an equivalent body, not the same bytes. Last-Modified is accepted
    because some CDNs, Deezer's among them, send nothing else.

    Args:
        metadata: The contents of a ``.meta`` sidecar.

    Returns:
        True with a strong ETag or a Last-Modified date.
    """
    etag = metadata.get("etag")
    return bool((etag and not etag.startswith("W/")) or metadata.get("last_modified"))


def _if_range(metadata: dict) -> str:
    """Return the ``If-Range`` value that makes a resume safe.

    With it, a server whose file has changed answers with the whole new file
    instead of a range of it. A weak ETag is not allowed there, so the date is
    used instead.

    Args:
        metadata: Resume metadata with a validator (see :func:`_has_validator`).

    Returns:
        The strong ETag, or the Last-Modified date without one.
    """
    etag = metadata.get("etag")
    if etag and not etag.startswith("W/"):
        return etag
    return metadata["last_modified"]


def _is_complete(metadata: dict, offset: int, headers) -> bool:
    """Tell whether a ``416`` answer means the partial file is the whole file.

    Args:
        metadata: The partial file's resume metadata.
        offset: Its size.
        headers: The headers of the response.

    Returns:
        True when the server's file has that size and no other identity. Servers
        often leave the validators out of a 416; ``If-Range`` then vouches for
        the file, since they answer 200 when it does not match.
    """
    if _content_range_total(headers.get("Content-Range")) != offset:
        return False
    return offset == metadata["total"] and all(
        headers.get(header) in (None, metadata.get(key))
        for key, header in (("etag", "ETag"), ("last_modified", "Last-Modified"))
    )


def _read_resume_metadata(path: str, url: str) -> dict | None:
    """Return the identity stored for a partial file, if it allows a resume.

    Args:
        path: The partial file; its sidecar is ``<path>.meta``.
        url: The URL about to be requested.

    Returns:
        The stored metadata, or ``None`` when it is missing, malformed, about
        another URL, or without a validator (see :func:`_has_validator`).
    """
    try:
        with open(f"{path}.meta", encoding="utf-8") as handle:
            metadata = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(metadata, dict) or metadata.get("url") != _canonical_url(url):
        return None
    if not isinstance(metadata.get("total"), int) or metadata["total"] < 0:
        return None
    return metadata if _has_validator(metadata) else None


def _write_resume_metadata(path: str, url: str, total: int | None, headers) -> None:
    """Atomically record the identity needed to resume *path* safely."""
    meta_path = f"{path}.meta"
    if total is None:
        discard_partial_file(meta_path)
        return
    metadata = {
        "url": _canonical_url(url),
        "total": total,
        "etag": headers.get("ETag"),
        "last_modified": headers.get("Last-Modified"),
    }
    directory = os.path.dirname(path) or "."
    fd, temporary = tempfile.mkstemp(prefix=".streamrip-resume-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(metadata, handle)
        os.replace(temporary, meta_path)
    except BaseException:
        discard_partial_file(temporary)
        raise


def _remove_resume_metadata(path: str) -> None:
    discard_partial_file(f"{path}.meta")


def _resume_metadata_matches(
    metadata: dict | None, url: str, total: int | None, headers
) -> bool:
    if metadata is None or total is None or metadata.get("url") != _canonical_url(url):
        return False
    if metadata.get("total") != total:
        return False
    # When a validator was stored, the partial response must prove the same
    # representation. If-Range normally guarantees this; check it explicitly too.
    for key, header in (("etag", "ETag"), ("last_modified", "Last-Modified")):
        expected = metadata.get(key)
        if expected and headers.get(header) != expected:
            return False
    return True


def _partial_response_total(headers, offset: int) -> int | None:
    """Validate a 206 Content-Range/Content-Length pair and return its total."""
    value = headers.get("Content-Range") or ""
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", value)
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    if start != offset or end < start or match.group(3) == "*":
        return None
    total = int(match.group(3))
    if end >= total:
        return None
    expected_length = end - start + 1
    content_length = headers.get("Content-Length")
    if content_length is not None:
        try:
            if int(content_length) != expected_length:
                return None
        except (TypeError, ValueError):
            return None
    return total


def _is_content_encoded(headers) -> bool:
    """Tell whether the body is compressed in transit.

    Content-Length and Content-Range then count compressed bytes, while the
    HTTP client hands over decompressed ones: they say nothing about the size
    of the file being written, and no offset in it can be resumed.
    """
    encoding = (headers.get("Content-Encoding") or "").strip().lower()
    return encoding not in ("", "identity")


def _validate_downloaded_size(path: str, total: int | None) -> None:
    """Ensure EOF produced exactly the advertised resource size."""
    if total is None:
        return
    actual = os.path.getsize(path)
    if actual == total:
        return
    if actual > total:
        discard_partial_file(path)
        _remove_resume_metadata(path)
    raise NonStreamableError(
        f"Download ended at {actual} bytes; expected {total} bytes"
    )


def _resume_offset(
    path: str,
    enabled: bool,
    alignment: int = 1,
    url: str | None = None,
) -> int:
    """Return a safe resume offset, or zero when the partial must be replaced."""
    if not enabled or not os.path.isfile(path):
        return 0
    size = os.path.getsize(path)
    if size <= 0 or size % alignment:
        return 0
    if url is not None:
        metadata = _read_resume_metadata(path, url)
        if metadata is None or size > metadata["total"]:
            return 0
    return size


async def fast_async_download(path, url, headers, callback, resume: bool = False):
    """Download a file in a worker thread, optionally resuming a ``.part`` file.

    A resume is appended only after a ``206`` response whose Content-Range
    starts at the expected offset and whose identity matches the sidecar. A
    server answering with the complete body is written from scratch instead.
    On ``416``, an already complete partial is accepted; any other
    unsatisfiable range is retried without Range.

    When ``resume`` is false, the historical behaviour is preserved: errors
    and cancellation remove the partial file. When it is true, the partial is
    kept so a later attempt or process can continue it.
    """
    chunk_size: int = 2**17  # 131 KB
    stop = threading.Event()

    def _sync_download():
        offset = _resume_offset(path, resume, url=url)
        metadata = _read_resume_metadata(path, url) if offset else None
        for _attempt in range(2):
            # Audio does not compress, and sizes are only comparable without it.
            request_headers = {**headers, "Accept-Encoding": "identity"}
            if offset and metadata is not None:
                request_headers["Range"] = f"bytes={offset}-"
                request_headers["If-Range"] = _if_range(metadata)
            with requests.get(
                url,
                headers=request_headers,
                allow_redirects=True,
                stream=True,
                timeout=REQUESTS_TIMEOUT,
            ) as resp:
                if offset and resp.status_code == 416:
                    if metadata is not None and _is_complete(
                        metadata, offset, resp.headers
                    ):
                        return
                    offset = 0
                    metadata = None
                    continue
                resp.raise_for_status()

                total: int | None = None
                if resp.status_code == 206:
                    if not _is_content_encoded(resp.headers):
                        total = _partial_response_total(resp.headers, offset)
                    if total is None:
                        if offset:
                            offset = 0
                            metadata = None
                            continue
                        raise NonStreamableError(
                            "Invalid Content-Range in partial response"
                        )
                    if offset and not _resume_metadata_matches(
                        metadata, url, total, resp.headers
                    ):
                        offset = 0
                        metadata = None
                        continue
                elif offset:
                    # A 200 response to a Range request is a complete, new
                    # representation. It is safe only by replacing the part.
                    offset = 0
                    metadata = None

                if resp.status_code != 206 and not _is_content_encoded(resp.headers):
                    content_length = resp.headers.get("Content-Length")
                    try:
                        total = (
                            int(content_length) if content_length is not None else None
                        )
                    except (TypeError, ValueError):
                        total = None

                if not offset:
                    # Invalidate the old identity before truncating its bytes.
                    # Otherwise cancellation between those two operations could
                    # pair an old prefix with the new representation's metadata.
                    _remove_resume_metadata(path)
                if offset:
                    callback(offset)
                with open(path, "ab" if offset else "wb") as file:
                    if resume:
                        # Identity precedes body bytes, but follows any truncate.
                        # Unknown totals disable resume on the next attempt.
                        _write_resume_metadata(path, url, total, resp.headers)
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        if stop.is_set():
                            break
                        file.write(chunk)
                        callback(len(chunk))
                if stop.is_set():
                    return
                if resume:
                    _validate_downloaded_size(path, total)
                return
        raise NonStreamableError("Server did not honor the download Range request")

    worker = asyncio.ensure_future(asyncio.to_thread(_sync_download))
    try:
        # Shield the thread task: cancelling the await must not abandon a thread
        # that is still writing while another attempt starts on the same path.
        await asyncio.shield(worker)
    except BaseException:
        stop.set()
        if not worker.done():
            try:
                await worker
            except (Exception, asyncio.CancelledError):
                pass
        if not resume:
            discard_partial_file(path)
            _remove_resume_metadata(path)
        raise


@dataclass
class Downloadable(ABC):
    session: aiohttp.ClientSession
    url: str
    extension: str
    source: str = "Unknown"
    _size: Optional[int] = None

    # Opt-in per instance by Track.download. Direct users of Downloadable keep
    # the historical behaviour unless they explicitly enable resumable downloads.
    resume: ClassVar[bool] = False
    validate_audio: ClassVar[bool] = False
    _RESUME_LOCKS: ClassVar[dict[str, asyncio.Lock]] = {}

    async def download(self, path: str, callback: Callable[[int], Any]):
        if not self.resume:
            await self._download(path, callback)
            return

        # A stable .part name allows resume across processes. Serialising one
        # destination also prevents duplicate URLs from writing the same part.
        lock_path = await asyncio.to_thread(os.path.abspath, path)
        lock = self._RESUME_LOCKS.setdefault(lock_path, asyncio.Lock())
        async with lock:
            part_path = f"{path}.part"
            await self._download(part_path, callback)
            if not await asyncio.to_thread(os.path.isfile, part_path):
                raise NonStreamableError(
                    "Download finished without creating an output file"
                )
            if self.validate_audio:
                ok, reason = await asyncio.to_thread(
                    check_integrity, part_path, self.extension
                )
                if not ok:
                    # Never resume or publish a body that is not valid audio.
                    discard_partial_file(part_path)
                    _remove_resume_metadata(part_path)
                    raise NonStreamableError(
                        f"Downloaded file failed its integrity check: {reason}"
                    )
            await asyncio.to_thread(os.replace, part_path, path)
            _remove_resume_metadata(part_path)

    async def size(self) -> int:
        if self._size is not None:
            return self._size

        async with self.session.head(self.url) as response:
            response.raise_for_status()
            content_length = response.headers.get("Content-Length", 0)
            self._size = int(content_length)
            return self._size

    @abstractmethod
    async def _download(self, path: str, callback: Callable[[int], None]):
        raise NotImplementedError


class BasicDownloadable(Downloadable):
    """Just downloads a URL."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        extension: str,
        source: str | None = None,
    ):
        self.session = session
        self.url = url
        self.extension = extension
        self._size = None
        self.source: str = source or "Unknown"

    async def _download(self, path: str, callback):
        await fast_async_download(
            path,
            self.url,
            self.session.headers,
            callback,
            resume=self.resume,
        )


class DeezerDownloadable(Downloadable):
    is_encrypted = re.compile(r"/m(?:obile|edia)/")

    def __init__(self, session: aiohttp.ClientSession, info: dict):
        logger.debug("Deezer info for downloadable: %s", info)
        self.session = session
        self.url = info["url"]
        self.source: str = "deezer"

        # The quality resolved by DeezerClient._resolve_quality is the source of
        # truth for what the URL serves. FILESIZE_* must NOT override it: those
        # values are frequently zero for a format that is nonetheless available,
        # and clipping on them used to relabel a FLAC stream as .mp3 (whenever
        # FILESIZE_FLAC was 0), writing a FLAC bitstream into an MP3/ID3 container
        # — an unplayable file whose embedded artwork the player can't find.
        self.quality = info["quality"]

        # Choose the extension from the actual container. The CDN URL carries it
        # (…/<md5>.flac?hdnea=…); the quality fallback below only covers URLs
        # that don't. The one such shape streamrip used to produce — the legacy
        # /mobile/ CDN — is gone (DeezerClient no longer builds those URLs, and
        # Deezer retired the hosts), so this branch is now purely defensive.
        url_name = self.url.split("?", 1)[0].rsplit("/", 1)[-1]
        url_ext = url_name.rsplit(".", 1)[-1].lower() if "." in url_name else ""
        if url_ext in ("flac", "mp3"):
            self.extension = url_ext
        else:
            self.extension = "flac" if self.quality >= 2 else "mp3"

        # _size feeds the progress bar only. Use the resolved quality's FILESIZE
        # when present, otherwise None → the real count is read from
        # Content-Length in _download().
        sizes = info.get("quality_to_size") or []
        self._size = (
            sizes[self.quality]
            if 0 <= self.quality < len(sizes) and sizes[self.quality] > 0
            else None
        )
        self.id = str(info["id"])

    async def size(self) -> int:
        # Deezer streams the real byte count in the GET Content-Length header read
        # by _download(); a HEAD on the CDN URL (carrying an hdnea token) is both
        # unnecessary and not reliably supported, so never issue one here. When the
        # GW metadata lacked FILESIZE_* (_size is None), report 0 — the progress bar
        # simply runs without a known total for those old-catalog tracks.
        return self._size or 0

    async def _download(
        self,
        path: str,
        callback,
        _resume: bool | None = None,
        _restart: bool = False,
    ):
        resume_enabled = self.resume if _resume is None else _resume
        encrypted = self.is_encrypted.search(self.url) is not None
        encrypt_chunk_size = 3 * 2048
        # Blowfish segments are independent, but only complete segments can be
        # appended safely. A partial segment is restarted from byte zero.
        offset = (
            0
            if _restart
            else _resume_offset(
                path,
                resume_enabled,
                alignment=encrypt_chunk_size if encrypted else 1,
                url=self.url,
            )
        )
        metadata = _read_resume_metadata(path, self.url) if offset else None
        # Audio does not compress, and sizes are only comparable without it.
        headers = {"Accept-Encoding": "identity"}
        request_kwargs: dict[str, Any] = {"allow_redirects": True, "headers": headers}
        if offset and metadata is not None:
            headers["Range"] = f"bytes={offset}-"
            headers["If-Range"] = _if_range(metadata)

        async with self.session.get(self.url, **request_kwargs) as resp:
            if offset and resp.status == 416:
                if metadata is not None and _is_complete(
                    metadata, offset, resp.headers
                ):
                    return
                return await self._download(
                    path, callback, _resume=resume_enabled, _restart=True
                )
            resp.raise_for_status()

            total: int | None = None
            if resp.status == 206:
                if not _is_content_encoded(resp.headers):
                    total = _partial_response_total(resp.headers, offset)
                if total is None:
                    if offset:
                        return await self._download(
                            path, callback, _resume=resume_enabled, _restart=True
                        )
                    raise NonStreamableError(
                        "Invalid Content-Range in partial response"
                    )
                if offset and not _resume_metadata_matches(
                    metadata, self.url, total, resp.headers
                ):
                    return await self._download(
                        path, callback, _resume=resume_enabled, _restart=True
                    )
            elif offset:
                # The server ignored Range and sent a complete new body.
                offset = 0
                metadata = None

            if resp.status != 206 and not _is_content_encoded(resp.headers):
                content_length = resp.headers.get("Content-Length")
                try:
                    total = int(content_length) if content_length is not None else None
                except (TypeError, ValueError):
                    total = None
            self._size = total
            if (
                offset == 0
                and self._size is not None
                and self._size < 20000
                and not self.url.endswith(".jpg")
            ):
                try:
                    info = await resp.json()
                    try:
                        # The CDN returned a short JSON error body instead of audio.
                        raise NonStreamableError(f"{info['error']} - {info['message']}")
                    except KeyError:
                        raise NonStreamableError(info)

                except json.JSONDecodeError:
                    raise NonStreamableError("File not found.")

            if not offset:
                _remove_resume_metadata(path)
            if offset:
                callback(offset)
            mode = "ab" if offset else "wb"
            if not encrypted:
                logger.debug(f"Deezer file at {self.url} not encrypted.")
                try:
                    async with aiofiles.open(path, mode) as audio:
                        if resume_enabled:
                            _write_resume_metadata(path, self.url, total, resp.headers)
                        async for chunk in resp.content.iter_chunked(2**17):
                            await audio.write(chunk)
                            callback(len(chunk))
                except BaseException:  # CancelledError too: see fast_async_download
                    if not resume_enabled:
                        discard_partial_file(path)
                        _remove_resume_metadata(path)
                    raise
            else:
                blowfish_key = self._generate_blowfish_key(self.id)
                logger.debug(
                    "Deezer file (id %s) at %s is encrypted. Decrypting with %s",
                    self.id,
                    self.url,
                    blowfish_key,
                )

                # Deezer encryption is block-independent: the file is cut into
                # 6144-byte (3 x 2048) segments, and only the first 2048-byte
                # block of each segment is Blowfish-encrypted. Each segment can
                # therefore be decrypted on its own, so we stream: keep a small
                # carry of the bytes that don't yet complete a 6144-byte segment,
                # decrypt and write full segments as they arrive, and handle the
                # final short segment with the same >= 2048 rule as a batch pass.
                carry = bytearray()
                try:
                    async with aiofiles.open(path, mode) as audio:
                        if resume_enabled:
                            _write_resume_metadata(path, self.url, total, resp.headers)
                        async for data, _ in resp.content.iter_chunks():
                            carry += data
                            callback(len(data))
                            full = len(carry) - (len(carry) % encrypt_chunk_size)
                            if full:
                                await audio.write(
                                    self._decrypt_stream_segments(
                                        blowfish_key, memoryview(carry)[:full]
                                    )
                                )
                                del carry[:full]
                        if carry:
                            if len(carry) >= 2048:
                                await audio.write(
                                    self._decrypt_chunk(
                                        blowfish_key, bytes(carry[:2048])
                                    )
                                    + bytes(carry[2048:])
                                )
                            else:
                                await audio.write(bytes(carry))
                except BaseException:  # CancelledError too: see fast_async_download
                    if not resume_enabled:
                        discard_partial_file(path)
                        _remove_resume_metadata(path)
                    raise

            if resume_enabled:
                _validate_downloaded_size(path, total)

    @staticmethod
    def _decrypt_chunk(key, data):
        """Decrypt a chunk of a Deezer stream.

        :param key:
        :param data:
        """
        return Blowfish.new(
            key,
            Blowfish.MODE_CBC,
            b"\x00\x01\x02\x03\x04\x05\x06\x07",
        ).decrypt(data)

    @classmethod
    def _decrypt_stream_segments(cls, key: bytes, data) -> bytes:
        """Decrypt a run of whole 6144-byte Deezer segments.

        Only the first 2048-byte block of each 6144-byte (3 x 2048) segment is
        Blowfish-encrypted; the remaining 4096 bytes are plaintext. ``data`` must
        be an exact multiple of 6144 bytes (the streaming caller guarantees this
        by carrying over any trailing partial segment).

        Args:
            key: The per-track Blowfish key from :meth:`_generate_blowfish_key`.
            data: A bytes-like object whose length is a multiple of 6144.

        Returns:
            The decrypted bytes, same length as ``data``.
        """
        segment = 3 * 2048
        out = bytearray()
        for i in range(0, len(data), segment):
            block = data[i : i + segment]
            out += cls._decrypt_chunk(key, bytes(block[:2048])) + bytes(block[2048:])
        return bytes(out)

    @staticmethod
    def _generate_blowfish_key(track_id: str) -> bytes:
        """Generate the blowfish key for Deezer downloads.

        :param track_id:
        :type track_id: str
        """
        md5_hash = hashlib.md5(track_id.encode()).hexdigest()
        # good luck :)
        return "".join(
            chr(functools.reduce(lambda x, y: x ^ y, map(ord, t)))
            for t in zip(md5_hash[:16], md5_hash[16:], BLOWFISH_SECRET)
        ).encode()


class TidalDownloadable(Downloadable):
    """A wrapper around BasicDownloadable that includes Tidal-specific
    error messages.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str | None,
        codec: str,
        encryption_key: str | None,
        restrictions,
    ):
        self.session = session
        self.source = "tidal"
        codec = codec.lower()
        if codec in ("flac", "mqa"):
            self.extension = "flac"
        else:
            self.extension = "m4a"

        if url is None:
            # Turn CamelCase code into a readable sentence
            if restrictions:
                words = re.findall(r"([A-Z][a-z]+)", restrictions[0]["code"])
                raise NonStreamableError(
                    words[0] + " " + " ".join(map(str.lower, words[1:])),
                )
            raise NonStreamableError(
                f"Tidal download: dl_info = {url, codec, encryption_key}"
            )
        self.url = url
        self.enc_key = encryption_key
        self.downloadable = BasicDownloadable(session, url, self.extension, "tidal")

    async def _download(self, path: str, callback):
        self.downloadable.resume = self.resume
        if self.enc_key is None or not self.resume:
            await self.downloadable._download(path, callback)
            if self.enc_key is not None:
                dec_bytes = await self._decrypt_mqa_file(path, self.enc_key)
                async with aiofiles.open(path, "wb") as audio:
                    await audio.write(dec_bytes)
            return

        # Legacy MQA decryption rewrites the downloaded bytes in place. Keep the
        # resumable encrypted representation separate so an interrupted decrypt
        # can never be mistaken for a prefix of the encrypted CDN resource.
        encrypted_path = f"{path}.encrypted"
        await self.downloadable._download(encrypted_path, callback)
        dec_bytes = await self._decrypt_mqa_file(encrypted_path, self.enc_key)
        async with aiofiles.open(path, "wb") as audio:
            await audio.write(dec_bytes)
        discard_partial_file(encrypted_path)
        _remove_resume_metadata(encrypted_path)

    @property
    def _size(self):
        return self.downloadable._size

    @_size.setter
    def _size(self, v):
        self.downloadable._size = v

    @staticmethod
    async def _decrypt_mqa_file(in_path, encryption_key):
        """Decrypt an MQA file.

        :param in_path:
        :param out_path:
        :param encryption_key:
        """

        # Do not change this
        master_key = "UIlTTEMmmLfGowo/UC60x2H45W6MdGgTRfo/umg4754="

        # Decode the base64 strings to ascii strings
        master_key = base64.b64decode(master_key)
        security_token = base64.b64decode(encryption_key)

        # Get the IV from the first 16 bytes of the securityToken
        iv = security_token[:16]
        encrypted_st = security_token[16:]

        # Initialize decryptor
        decryptor = AES.new(master_key, AES.MODE_CBC, iv)

        # Decrypt the security token
        decrypted_st = decryptor.decrypt(encrypted_st)

        # Get the audio stream decryption key and nonce from the decrypted security token
        key = decrypted_st[:16]
        nonce = decrypted_st[16:24]

        counter = Counter.new(64, prefix=nonce, initial_value=0)
        decryptor = AES.new(key, AES.MODE_CTR, counter=counter)

        async with aiofiles.open(in_path, "rb") as enc_file:
            dec_bytes = decryptor.decrypt(await enc_file.read())
            return dec_bytes


class TidalDashDownloadable(Downloadable):
    """A Tidal stream split into fragmented MP4 segments (hi-res FLAC).

    Args:
        session: The client's HTTP session.
        urls: Every segment URL in order, the initialization segment first.
        codec: The codec named by the manifest.
    """

    def __init__(self, session: aiohttp.ClientSession, urls: list[str], codec: str):
        self.session = session
        self.source = "tidal"
        self.urls = urls
        self.url = urls[0]
        self.extension = "flac" if codec.lower() == "flac" else "m4a"

    async def size(self) -> int:
        # The manifest gives no size, and a HEAD per segment is not worth it for
        # a progress bar.
        return 0

    async def _download(self, path: str, callback):
        if shutil.which("ffmpeg") is None:
            raise NonStreamableError("FFmpeg is needed to download Tidal hi-res audio")

        # Segments are only playable once joined, and a partial set cannot be
        # resumed safely: an interrupted download starts over.
        segments_path = f"{path}.segments"
        try:
            async with aiofiles.open(segments_path, "wb") as file:
                for url in self.urls:
                    async with self.session.get(url) as resp:
                        resp.raise_for_status()
                        async for chunk in resp.content.iter_chunked(2**17):
                            await file.write(chunk)
                            callback(len(chunk))
            await self._extract_audio(segments_path, path)
        except BaseException:  # CancelledError too: see fast_async_download
            discard_partial_file(path)
            raise
        finally:
            discard_partial_file(segments_path)

    async def _extract_audio(self, source: str, destination: str) -> None:
        """Move the audio from the MP4 container to the final one.

        FLAC is encoded again, which is lossless: a stream copy would keep the
        header made for streaming, whose sample count and MD5 may be zero. Such
        a file has no known duration and cannot be verified.
        """
        if self.extension == "flac":
            output = ("-c:a", "flac", "-f", "flac")
        else:
            output = ("-c:a", "copy", "-f", "ipod")
        # "file:" keeps a ":" in a relative path from being read as a protocol.
        proc = await asyncio.create_subprocess_exec(
            *("ffmpeg", "-y", "-loglevel", "error", "-xerror"),
            *("-i", f"file:{source}", "-map", "0:a:0"),
            *output,
            f"file:{destination}",
            stdin=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await proc.communicate()
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode != 0:
            raise NonStreamableError(
                f"FFmpeg could not read the Tidal stream: "
                f"{stderr.decode(errors='replace').strip()}"
            )


class SoundcloudDownloadable(Downloadable):
    def __init__(self, session, info: dict):
        self.session = session
        self.file_type = info["type"]
        self.source = "soundcloud"
        if self.file_type in ("mp3", "progressive"):
            self.extension = "mp3"
        elif self.file_type == "original":
            self.extension = "flac"
        else:
            raise Exception(f"Invalid file type: {self.file_type}")
        self.url = info["url"]
        self._segments = None

    async def _get_segments(self):
        if self._segments is None:
            async with self.session.get(self.url) as resp:
                resp.raise_for_status()
                content = await resp.text("utf-8")
            segments = m3u8.loads(content).segments
            if not segments:
                raise NonStreamableError("SoundCloud stream has no audio segments")
            self._segments = segments
            self._size = len(self._segments)
        return self._segments

    async def _download(self, path, callback):
        if self.file_type == "mp3":
            await self._download_mp3(path, callback)
        elif self.file_type == "progressive":
            downloader = BasicDownloadable(
                self.session, self.url, "mp3", source="soundcloud"
            )
            downloader.resume = self.resume
            await downloader._download(path, callback)
        else:
            await self._download_original(path, callback)

    async def _download_original(self, path: str, callback):
        downloader = BasicDownloadable(
            self.session, self.url, "flac", source="soundcloud"
        )
        downloader.resume = self.resume
        if not self.resume:
            await downloader._download(path, callback)
            self._size = downloader._size
            engine = converter.FLAC(path)
            await engine.convert(path)
            return

        # As with legacy Tidal MQA, conversion creates a new representation.
        # Keep the resumable CDN source separate until conversion succeeds.
        source_path = f"{path}.source"
        await downloader._download(source_path, callback)
        self._size = downloader._size
        engine = converter.FLAC(source_path)
        await engine.convert(path)
        discard_partial_file(source_path)
        _remove_resume_metadata(source_path)

    async def _download_mp3(self, path: str, callback):
        # TODO: make progress bar reflect bytes
        segments = await self._get_segments()
        segment_count = len(segments)
        tasks = [
            asyncio.create_task(self._download_segment(i, segment.uri))
            for i, segment in enumerate(segments)
        ]

        segment_paths: dict[int, str] = {}
        for coro in asyncio.as_completed(tasks):
            index, downloaded_path = await coro
            segment_paths[index] = downloaded_path
            callback(1)

        ordered_paths = [segment_paths[i] for i in range(segment_count)]
        await concat_audio_files(ordered_paths, path, "mp3")

    async def _download_segment(self, index: int, segment_uri: str) -> tuple[int, str]:
        tmp = generate_temp_path(segment_uri)
        async with self.session.get(segment_uri) as resp:
            resp.raise_for_status()
            async with aiofiles.open(tmp, "wb") as file:
                content = await resp.content.read()
                await file.write(content)
        return index, tmp

    async def size(self) -> int:
        if self.file_type == "mp3":
            await self._get_segments()
        return await super().size()


async def concat_audio_files(paths: list[str], out: str, ext: str, max_files_open=128):
    """Concatenate audio files using FFmpeg. Batched by max files open.

    Recurses log_{max_file_open}(len(paths)) times.
    """
    if shutil.which("ffmpeg") is None:
        raise Exception("FFmpeg must be installed.")

    if not paths:
        raise ValueError("No audio files to concatenate")

    # Base case
    if len(paths) == 1:
        shutil.move(paths[0], out)
        return

    it = iter(paths)
    num_batches = len(paths) // max_files_open + (
        1 if len(paths) % max_files_open != 0 else 0
    )
    tempdir = tempfile.gettempdir()
    outpaths = [
        os.path.join(
            tempdir,
            f"__streamrip_ffmpeg_{hash(paths[i * max_files_open])}.{ext}",
        )
        for i in range(num_batches)
    ]

    for p in outpaths:
        try:
            os.remove(p)  # in case of failure
        except FileNotFoundError:
            pass

    proc_futures = []
    for i in range(num_batches):
        command = (
            "ffmpeg",
            "-i",
            f"concat:{'|'.join(itertools.islice(it, max_files_open))}",
            "-acodec",
            "copy",
            "-loglevel",
            "warning",
            outpaths[i],
        )
        fut = asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        proc_futures.append(fut)

    # Create all processes concurrently
    processes = await asyncio.gather(*proc_futures)

    # wait for all of them to finish and capture output for error reporting
    outputs = await asyncio.gather(*[p.communicate() for p in processes])
    for proc, (stdout, stderr) in zip(processes, outputs):
        if proc.returncode != 0:
            stderr_text = stderr.decode(errors="replace") if stderr else ""
            raise Exception(
                f"FFmpeg exited with status {proc.returncode}: {stderr_text}",
            )

    # Recurse on remaining batches
    await concat_audio_files(outpaths, out, ext)
