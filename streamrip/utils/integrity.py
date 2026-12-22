import logging
import os

import mutagen

logger = logging.getLogger("streamrip")

# There is deliberately no bitrate floor here. One used to compare
# size / duration against a minimum per quality tier, and it was wrong both
# ways: a complete FLAC of digital silence (10 s ≈ 10 KB, ~8 kbps) failed it,
# so a valid track was recorded as failed on every run, while a truncated FLAC
# only fell under it once cut to about a tenth of its size. Truncation is
# caught upstream instead: on a short body, requests raises
# ChunkedEncodingError and aiohttp ClientPayloadError, and the download is
# retried.


def _open_with_extension_hint(path: str, extension: str):
    """Open formats whose mutagen detection relies on the filename suffix."""
    extension = extension.lower().lstrip(".")
    if extension in ("aif", "aiff"):
        from mutagen.aiff import AIFF

        return AIFF(path)
    if extension == "flac":
        from mutagen.flac import FLAC

        return FLAC(path)
    if extension == "mp3":
        from mutagen.mp3 import MP3

        return MP3(path)
    if extension in ("m4a", "mp4"):
        from mutagen.mp4 import MP4

        return MP4(path)
    if extension == "ogg":
        from mutagen.oggvorbis import OggVorbis

        return OggVorbis(path)
    if extension == "opus":
        from mutagen.oggopus import OggOpus

        return OggOpus(path)
    return None


def check_integrity(path: str, extension: str | None = None) -> tuple[bool, str]:
    """Check that a downloaded file is audio streamrip can read.

    This catches what the transport cannot: an empty file, or a body that is
    not audio at all (an error page or a JSON message saved under an audio
    extension), which mutagen fails to parse or to give a duration for. It
    does not judge whether the audio is complete -- see the module comment.

    Args:
        path: Absolute path to the audio file on disk.
        extension: Original filename extension, used when a temporary name such
            as ``.part`` hides the suffix mutagen needs for format detection.

    Returns:
        A ``(ok, reason)`` tuple. ``ok`` is ``True`` when the file passes the
        check. When ``ok`` is ``False``, ``reason`` contains a human-readable
        explanation suitable for an ERROR log line.
    """
    try:
        size = os.path.getsize(path)
    except OSError as e:
        return False, f"cannot stat file: {e}"

    if size == 0:
        return False, "file is empty (0 bytes)"

    try:
        audio = mutagen.File(path)
        if audio is None and extension:
            audio = _open_with_extension_hint(path, extension)
    except Exception as e:
        return False, f"mutagen cannot open file: {e}"

    if audio is None:
        return False, "unknown audio format (mutagen returned None)"

    duration: float | None = getattr(audio.info, "length", None)
    if not duration or duration <= 0:
        return False, "cannot determine track duration"

    return True, ""
