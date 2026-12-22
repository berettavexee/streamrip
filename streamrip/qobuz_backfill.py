"""Qobuz album sidecars and booklet backfill, shared by media and CLI."""

import asyncio
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

import aiofiles

from .filepath_utils import clean_filename, truncate_str
from .metadata import AlbumMetadata

SIDECAR_NAME = ".streamrip-qobuz.json"
SIDECAR_VERSION = 1


class BackfillError(RuntimeError):
    """A backfill plan is unsafe or cannot be completed."""


@dataclass(slots=True)
class BookletAction:
    url: str
    path: str
    download: bool
    reason: str = ""


@dataclass(slots=True)
class BackfillPlan:
    folder: str
    album_id: str
    album: str
    artist: str
    sidecar_path: str
    sidecar_data: dict
    sidecar_action: str
    sidecar_reason: str
    booklets: list[BookletAction] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    def lines(self) -> list[str]:
        lines = [
            f"Album: {self.artist} — {self.album} [{self.album_id}]",
            f"Sidecar {self.sidecar_action}: {self.sidecar_path} "
            f"({self.sidecar_reason})",
        ]
        for action in self.booklets:
            verb = "Download" if action.download else "Skip"
            reason = f" ({action.reason})" if action.reason else ""
            lines.append(f"{verb}: {action.path}{reason}")
        lines.extend(f"Warning: {warning}" for warning in self.warnings)
        if self.dry_run:
            lines.append("Dry run: no booklets or sidecar will be written")
        return lines


@dataclass(slots=True)
class BackfillResult:
    downloaded: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sidecar_written: bool = False


def parse_qobuz_album_id(value: str) -> str:
    """Return an album ID from a bare ID or a Qobuz album URL."""
    value = value.strip()
    if re.fullmatch(r"[A-Za-z0-9]+", value):
        return value
    parsed = urlparse(value)
    hostname = parsed.hostname or ""
    if parsed.scheme not in ("http", "https") or not (
        hostname == "qobuz.com" or hostname.endswith(".qobuz.com")
    ):
        raise BackfillError(f"Not a Qobuz album URL or bare album ID: {value}")
    parts = [part for part in parsed.path.split("/") if part]
    try:
        album_index = parts.index("album")
    except ValueError as exc:
        raise BackfillError(f"Not a Qobuz album URL: {value}") from exc
    if album_index + 1 >= len(parts):
        raise BackfillError(f"Qobuz album URL has no album ID: {value}")
    album_id = parts[-1]
    if not re.fullmatch(r"[A-Za-z0-9]+", album_id):
        raise BackfillError(f"Invalid Qobuz album ID in URL: {value}")
    return album_id


def _sidecar_path(folder: str) -> str:
    return os.path.join(folder, SIDECAR_NAME)


def read_sidecar(folder: str) -> dict | None:
    path = _sidecar_path(folder)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise BackfillError(f"Cannot read sidecar {path}: {exc}") from exc
    if (
        not isinstance(data, dict)
        or data.get("version") != SIDECAR_VERSION
        or data.get("source") != "qobuz"
        or not isinstance(data.get("album_id"), str)
        or not data["album_id"]
    ):
        raise BackfillError(f"Unsupported or invalid Qobuz sidecar: {path}")
    return data


def _temporary_path(directory: str, kind: str) -> str:
    """Name a temporary file to publish into an album folder.

    Not mkstemp: its files are readable by their owner only, and published ones
    would stay so. A media server sharing the library could not read them.
    """
    return os.path.join(directory, f".streamrip-{kind}-{uuid.uuid4().hex}")


def _publish_new_file(temporary: str, destination: str) -> None:
    """Move a finished file to ``destination`` without overwriting anything.

    Raises:
        FileExistsError: If the destination already exists.
    """
    try:
        # A hard link publishes the complete temporary file atomically and,
        # unlike os.replace, refuses to overwrite a destination created while
        # the network request was running.
        os.link(temporary, destination)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # no hard links here (exFAT, some network shares)

    # Claim the name first, which fails if it is taken, then replace the claim.
    with open(destination, "xb"):
        pass
    try:
        os.replace(temporary, destination)
    except BaseException:
        os.unlink(destination)
        raise


def _atomic_json_write(path: str, data: dict) -> None:
    directory = os.path.dirname(path)
    temporary = _temporary_path(directory, "sidecar")
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _require_existing_folder(folder: str) -> str:
    root = os.path.abspath(folder)
    if not os.path.isdir(root):
        raise BackfillError(
            f"Backfill folder must already exist: {folder}. "
            "Choose an existing album folder with --folder."
        )
    return root


def _sidecar_data(resp: dict, meta: AlbumMetadata) -> dict:
    return {
        "version": SIDECAR_VERSION,
        "source": "qobuz",
        "album_id": str(meta.info.id),
        "album": meta.album,
        "albumartist": meta.albumartist,
        "year": meta.year,
        "url": resp.get("url"),
    }


def _booklet_name(goodie: dict, index: int) -> str:
    raw = goodie.get("name") or goodie.get("title") or f"booklet-{index}"
    name = clean_filename(str(raw)).strip() or f"booklet-{index}"
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    name = truncate_str(name[:120], 240).rstrip(" .") or f"booklet-{index}"
    return f"{name}.pdf"


def _booklet_actions(
    folder: str, meta: AlbumMetadata
) -> tuple[list[BookletAction], list[str]]:
    actions = []
    warnings = []
    used_names = set()
    for index, goodie in enumerate(meta.info.booklets or [], start=1):
        if not isinstance(goodie, dict):
            warnings.append(f"Ignoring invalid booklet entry {index}")
            continue
        url = goodie.get("url")
        if not isinstance(url, str) or urlparse(url).scheme not in ("http", "https"):
            warnings.append(f"Ignoring booklet {index} without a valid HTTP URL")
            continue
        base = _booklet_name(goodie, index)
        stem = base[:-4]
        name = base
        suffix = 2
        while name.casefold() in used_names:
            name = f"{stem}-{suffix}.pdf"
            suffix += 1
        used_names.add(name.casefold())
        path = os.path.join(folder, name)
        exists = os.path.exists(path)
        actions.append(
            BookletAction(
                url=url,
                path=path,
                download=not exists,
                reason="already exists" if exists else "",
            )
        )
    return actions, warnings


def _make_plan(
    folder: str,
    resp: dict,
    meta: AlbumMetadata,
    requested_id: str,
    existing_sidecar: dict | None,
    include_booklets: bool,
    strict_sidecar: bool,
    dry_run: bool,
) -> BackfillPlan:
    canonical_ids = {
        str(value)
        for value in (
            requested_id,
            meta.info.id,
            resp.get("id"),
            resp.get("qobuz_id"),
        )
        if value is not None and str(value) != "None"
    }
    sidecar_path = _sidecar_path(folder)
    sidecar_data = _sidecar_data(resp, meta)
    warnings = []
    sidecar_mismatch = False
    sidecar_action = "write"
    sidecar_reason = "new or updated metadata"
    if existing_sidecar is not None:
        existing_id = existing_sidecar["album_id"]
        if existing_id not in canonical_ids:
            message = (
                f"Sidecar belongs to album {existing_id}, not {meta.info.id}; "
                "leaving it untouched"
            )
            if strict_sidecar:
                raise BackfillError(message)
            sidecar_mismatch = True
            sidecar_action = "skip"
            sidecar_reason = message
            warnings.append(message)
        elif existing_sidecar == sidecar_data:
            sidecar_action = "skip"
            sidecar_reason = "unchanged"
        else:
            sidecar_reason = "updated metadata"

    booklets, booklet_warnings = (
        _booklet_actions(folder, meta)
        if include_booklets and not sidecar_mismatch
        else ([], [])
    )
    warnings.extend(booklet_warnings)
    return BackfillPlan(
        folder=folder,
        album_id=str(meta.info.id),
        album=meta.album,
        artist=meta.albumartist,
        sidecar_path=sidecar_path,
        sidecar_data=sidecar_data,
        sidecar_action=sidecar_action,
        sidecar_reason=sidecar_reason,
        booklets=booklets,
        warnings=warnings,
        dry_run=dry_run,
    )


async def plan_from_metadata(
    folder: str,
    resp: dict,
    meta: AlbumMetadata,
    requested_id: str,
    *,
    include_booklets: bool = True,
    strict_sidecar: bool = True,
    dry_run: bool = False,
) -> BackfillPlan:
    """Build a plan from an already fetched Qobuz album response."""
    root = await asyncio.to_thread(_require_existing_folder, folder)
    existing = await asyncio.to_thread(read_sidecar, root)
    return await asyncio.to_thread(
        _make_plan,
        root,
        resp,
        meta,
        requested_id,
        existing,
        include_booklets,
        strict_sidecar,
        dry_run,
    )


async def build_backfill_plan(
    client,
    folder: str,
    album: str | None,
    *,
    dry_run: bool = False,
) -> BackfillPlan:
    """Fetch an explicit album or sidecar identity and build a safe plan."""
    root = await asyncio.to_thread(_require_existing_folder, folder)
    existing = await asyncio.to_thread(read_sidecar, root)
    if album is None:
        if existing is None:
            raise BackfillError(
                f"No album specified and no {SIDECAR_NAME} found in {root}"
            )
        requested_id = existing["album_id"]
    else:
        requested_id = parse_qobuz_album_id(album)
    try:
        resp = await client.get_metadata(requested_id, "album")
        meta = AlbumMetadata.from_qobuz(resp)
    except BackfillError:
        raise
    except Exception as exc:
        raise BackfillError(f"Cannot fetch Qobuz album {requested_id}: {exc}") from exc
    return await asyncio.to_thread(
        _make_plan,
        root,
        resp,
        meta,
        requested_id,
        existing,
        True,
        True,
        dry_run,
    )


async def _download_pdf(session, url: str, destination: str) -> bool:
    """Download and validate one PDF; return False if destination appeared first."""
    directory = os.path.dirname(destination)
    temporary = _temporary_path(directory, "booklet")
    try:
        async with session.get(url, allow_redirects=True) as resp:
            resp.raise_for_status()
            prefix = bytearray()
            async with aiofiles.open(temporary, "xb") as handle:
                async for chunk in resp.content.iter_chunked(65536):
                    if len(prefix) < 5:
                        prefix.extend(chunk[: 5 - len(prefix)])
                    await handle.write(chunk)
                    if len(prefix) >= 5 and prefix != b"%PDF-":
                        raise BackfillError("response does not have a %PDF- header")
        if prefix != b"%PDF-":
            raise BackfillError("response does not have a %PDF- header")
        try:
            await asyncio.to_thread(_publish_new_file, temporary, destination)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            await asyncio.to_thread(os.unlink, temporary)
        except FileNotFoundError:
            pass


async def execute_plan(client, plan: BackfillPlan) -> BackfillResult:
    """Execute a plan; PDF failures are collected without touching other files."""
    result = BackfillResult(warnings=list(plan.warnings))
    if plan.dry_run:
        result.skipped.extend(action.path for action in plan.booklets)
        return result
    if plan.sidecar_action == "write":
        try:
            await asyncio.to_thread(
                _atomic_json_write, plan.sidecar_path, plan.sidecar_data
            )
            result.sidecar_written = True
        except OSError as exc:
            raise BackfillError(
                f"Cannot write sidecar {plan.sidecar_path}: {exc}"
            ) from exc
    else:
        result.skipped.append(plan.sidecar_path)

    for action in plan.booklets:
        if not action.download:
            result.skipped.append(action.path)
            continue
        try:
            published = await _download_pdf(client.session, action.url, action.path)
            if published:
                result.downloaded.append(action.path)
            else:
                result.skipped.append(action.path)
        except Exception as exc:
            result.errors.append(f"{action.path}: {exc}")
    return result


async def download_album_extras(
    client,
    folder: str,
    resp: dict,
    meta: AlbumMetadata,
    *,
    download_booklets: bool,
    dry_run: bool,
) -> BackfillResult:
    """Non-strict normal-album integration; audio resolution continues on error."""
    plan = await plan_from_metadata(
        folder,
        resp,
        meta,
        str(meta.info.id),
        include_booklets=download_booklets,
        strict_sidecar=False,
        dry_run=dry_run,
    )
    return await execute_plan(client, plan)
