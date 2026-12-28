"""Read-only audio verification for the :command:`rip verify` command."""

import asyncio
import base64
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mutagen
from mutagen.flac import FLAC, Picture

AUDIO_EXTENSIONS = frozenset(
    {".flac", ".mp3", ".m4a", ".mp4", ".aif", ".aiff", ".ogg", ".opus"}
)
REPORT_VERSION = 1
_PCM_CODECS = {8: "pcm_s8", 16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_s32le"}
_TAG_ALIASES = {
    "title": ("title", "tit2", "\xa9name"),
    "artist": ("artist", "tpe1", "\xa9art"),
    "album": ("album", "talb", "\xa9alb"),
    "date": ("date", "originaldate", "year", "tdrc", "\xa9day"),
    "tracknumber": ("tracknumber", "track", "trck", "trkn"),
}
_REQUIRED_TAGS = ("title", "artist", "album", "tracknumber")


class VerifyEnvironmentError(RuntimeError):
    """Verification cannot run because the environment or usage is invalid."""


@dataclass(slots=True)
class FileVerification:
    path: str
    format: str
    duration: float | None = None
    tags: dict[str, str | None] = field(
        default_factory=lambda: {name: None for name in _TAG_ALIASES}
    )
    missing_tags: list[str] = field(default_factory=list)
    covers: dict[str, Any] = field(
        default_factory=lambda: {"count": 0, "total_bytes": 0, "mime_types": []}
    )
    flac: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "format": self.format,
            "ok": self.ok,
            "duration": self.duration,
            "tags": self.tags,
            "missing_tags": self.missing_tags,
            "covers": self.covers,
            "flac": self.flac,
            "errors": self.errors,
            "warnings": self.warnings,
        }


@dataclass(slots=True)
class VerificationReport:
    root: str
    files: list[FileVerification]
    version: int = REPORT_VERSION

    @property
    def failed(self) -> int:
        return sum(not item.ok for item in self.files)

    def summary(self) -> dict[str, int]:
        failed = self.failed
        return {
            "total": len(self.files),
            "passed": len(self.files) - failed,
            "failed": failed,
            "files_with_warnings": sum(bool(item.warnings) for item in self.files),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "root": self.root,
            "summary": self.summary(),
            "files": [item.as_dict() for item in self.files],
        }


def _stringify_tag(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "text"):
        value = value.text
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        parts = [_stringify_tag(item) for item in value]
        return "; ".join(part for part in parts if part) or None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _read_tags(audio, easy_audio) -> dict[str, str | None]:
    tag_maps = []
    for candidate in (easy_audio, audio):
        tags = getattr(candidate, "tags", None)
        if tags:
            tag_maps.append({str(key).lower(): value for key, value in tags.items()})
    result: dict[str, str | None] = {}
    for field_name, aliases in _TAG_ALIASES.items():
        value = None
        for tags in tag_maps:
            for alias in aliases:
                if alias in tags:
                    value = _stringify_tag(tags[alias])
                    break
            if value is not None:
                break
        result[field_name] = value
    return result


def _read_covers(audio, warnings: list[str]) -> dict[str, Any]:
    covers: list[tuple[int, str]] = []

    def add(data: Any, mime: str | None) -> None:
        if data:
            covers.append((len(data), mime or "unknown"))

    try:
        pictures = list(getattr(audio, "pictures", None) or [])
        for picture in pictures:
            add(getattr(picture, "data", None), getattr(picture, "mime", None))

        tags = getattr(audio, "tags", None)
        if tags and not covers:
            for cover in tags.get("covr", []):
                image_format = getattr(cover, "imageformat", None)
                mime = {13: "image/jpeg", 14: "image/png"}.get(image_format, "unknown")
                add(bytes(cover), mime)
        if tags and not covers and hasattr(tags, "getall"):
            for picture in tags.getall("APIC"):
                add(getattr(picture, "data", None), getattr(picture, "mime", None))
        if tags and not covers:
            for encoded in tags.get("metadata_block_picture", []):
                picture = Picture(base64.b64decode(encoded))
                add(picture.data, picture.mime)
    except Exception as exc:
        warnings.append(f"could not read cover art: {exc}")

    return {
        "count": len(covers),
        "total_bytes": sum(size for size, _mime in covers),
        "mime_types": sorted({mime for _size, mime in covers}),
    }


def _inspect_metadata(path: str, relative_path: str) -> tuple[FileVerification, Any]:
    item = FileVerification(
        path=relative_path,
        format=Path(path).suffix.lower().lstrip(".").upper(),
    )
    try:
        audio = mutagen.File(path)
    except Exception as exc:
        item.errors.append(f"mutagen cannot open file: {exc}")
        return item, None
    if audio is None:
        item.errors.append("unknown audio format (mutagen returned None)")
        return item, None

    item.format = type(audio).__name__
    duration = getattr(getattr(audio, "info", None), "length", None)
    if duration is not None:
        item.duration = float(duration)
    if not duration or duration <= 0:
        item.errors.append("cannot determine track duration")

    try:
        easy_audio = mutagen.File(path, easy=True)
    except Exception:
        easy_audio = None
    item.tags = _read_tags(audio, easy_audio)
    item.missing_tags = [name for name, value in item.tags.items() if not value]
    missing_required = [name for name in _REQUIRED_TAGS if not item.tags[name]]
    if missing_required:
        item.warnings.append(f"missing tags: {', '.join(missing_required)}")
    item.covers = _read_covers(audio, item.warnings)
    if not item.covers["count"]:
        item.warnings.append("no embedded cover art")
    return item, audio


async def _decode_flac_md5(path: str, bits_per_sample: int, ffmpeg: str) -> str:
    """Decode a FLAC file completely and hash its samples.

    Args:
        path: FLAC file to decode.
        bits_per_sample: Bit depth from STREAMINFO. The hash is comparable with
            the STREAMINFO one only for the depths in ``_PCM_CODECS``: ffmpeg
            shifts the samples of any other depth to fill a larger one.
        ffmpeg: Path to the ffmpeg executable.

    Returns:
        The MD5 of the decoded samples, in lowercase hexadecimal.

    Raises:
        ValueError: When ffmpeg cannot decode the file.
    """
    codec = _PCM_CODECS.get(bits_per_sample)
    # Without a comparable MD5, the CRC of each frame is what detects damage;
    # ffmpeg ignores it by default.
    crc_check = () if codec else ("-err_detect", "crccheck+explode")
    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        *crc_check,
        "-i",
        path,
        "-map",
        "0:a:0",
        "-c:a",
        codec or "pcm_s32le",
        "-f",
        "md5",
        "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        process.kill()
        await process.communicate()
        raise
    if process.returncode:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"ffmpeg decode failed: {detail or 'unknown error'}")
    output = stdout.decode("ascii", errors="replace").strip()
    match = re.fullmatch(r"MD5=([0-9a-fA-F]{32})", output)
    if not match:
        raise ValueError(f"unexpected ffmpeg MD5 output: {output!r}")
    return match.group(1).lower()


def _relative_path(path: str, root: str) -> str:
    return Path(os.path.relpath(path, root)).as_posix()


async def verify_file(
    path: str, root: str, ffmpeg: str | None = None
) -> FileVerification:
    relative_path = await asyncio.to_thread(_relative_path, path, root)
    item, audio = await asyncio.to_thread(_inspect_metadata, path, relative_path)
    if audio is None:
        return item

    is_flac = isinstance(audio, FLAC)
    if Path(path).suffix.lower() == ".flac" and not is_flac:
        item.errors.append(f"expected FLAC data, found {item.format}")
    if not is_flac:
        return item

    info = audio.info
    signature = getattr(info, "md5_signature", 0)
    expected = f"{signature:032x}" if signature else None
    item.flac = {
        "bits_per_sample": info.bits_per_sample,
        "sample_rate": info.sample_rate,
        "channels": info.channels,
        "expected_md5": expected,
        "actual_md5": None,
        "md5_match": None,
    }
    if expected is None:
        item.warnings.append("FLAC STREAMINFO MD5 is not set")
    if ffmpeg is None:
        raise VerifyEnvironmentError("ffmpeg is required to verify FLAC files")
    try:
        actual = await _decode_flac_md5(path, info.bits_per_sample, ffmpeg)
        if info.bits_per_sample not in _PCM_CODECS:
            item.warnings.append(
                f"FLAC MD5 not compared: unsupported bit depth {info.bits_per_sample}"
            )
            return item
        item.flac["actual_md5"] = actual
        if expected is not None:
            matches = actual == expected
            item.flac["md5_match"] = matches
            if not matches:
                item.errors.append(
                    f"FLAC MD5 mismatch: expected {expected}, decoded {actual}"
                )
    except ValueError as exc:
        item.errors.append(str(exc))
    return item


def _audio_files(root: str) -> list[str]:
    paths = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for filename in sorted(filenames):
            path = os.path.join(directory, filename)
            if Path(filename).suffix.lower() in AUDIO_EXTENSIONS and not os.path.islink(
                path
            ):
                paths.append(path)
    return paths


def _scan_root(path: str) -> tuple[str, list[str]]:
    root = os.path.abspath(path)
    if not os.path.isdir(root):
        raise VerifyEnvironmentError(f"Not a readable directory: {path}")
    paths = _audio_files(root)
    if not paths:
        raise VerifyEnvironmentError(f"No supported audio files found under {root}")
    return root, paths


async def verify_directory(path: str, workers: int = 4) -> VerificationReport:
    """Verify all supported audio files below *path* without modifying them."""
    if workers < 1:
        raise VerifyEnvironmentError("workers must be at least 1")
    root, paths = await asyncio.to_thread(_scan_root, path)
    has_flac = any(pathname.lower().endswith(".flac") for pathname in paths)
    ffmpeg = await asyncio.to_thread(shutil.which, "ffmpeg") if has_flac else None
    if has_flac and ffmpeg is None:
        raise VerifyEnvironmentError("ffmpeg was not found on PATH")

    semaphore = asyncio.Semaphore(workers)

    async def bounded(pathname: str) -> FileVerification:
        async with semaphore:
            return await verify_file(pathname, root, ffmpeg)

    files = await asyncio.gather(*(bounded(pathname) for pathname in paths))
    return VerificationReport(root=root, files=files)


def write_json_report(report: VerificationReport, path: str) -> None:
    """Atomically write the explicit JSON report requested by the user."""
    destination = os.path.abspath(path)
    protected = {
        os.path.realpath(os.path.join(report.root, item.path)) for item in report.files
    }
    if os.path.realpath(destination) in protected:
        raise VerifyEnvironmentError(
            f"Refusing to overwrite a scanned audio file with the JSON report: {path}"
        )
    parent = os.path.dirname(destination)
    if not os.path.isdir(parent):
        raise VerifyEnvironmentError(f"Report directory does not exist: {parent}")
    fd, temporary = tempfile.mkstemp(prefix=".streamrip-verify-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(report.as_dict(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, destination)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise VerifyEnvironmentError(f"Cannot write JSON report {path}: {exc}") from exc
