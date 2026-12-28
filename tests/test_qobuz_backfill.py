"""Qobuz booklet backfill plans, atomic PDF writes and sidecar identity."""

import hashlib
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from click.testing import CliRunner

from streamrip.qobuz_backfill import (
    SIDECAR_NAME,
    BackfillError,
    BackfillPlan,
    build_backfill_plan,
    execute_plan,
    parse_qobuz_album_id,
    read_sidecar,
)
from streamrip.rip.cli import qobuz_backfill as backfill_command


@pytest.fixture(autouse=True)
def _no_logging_during_cli_invoke():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _response(goodies):
    with open("tests/qobuz_album_resp.json", encoding="utf-8") as handle:
        response = json.load(handle)
    response["goodies"] = goodies
    return response


def _client(response, session=None):
    client = MagicMock()
    client.source = "qobuz"
    client.session = session or MagicMock()
    client.get_metadata = AsyncMock(return_value=response)
    return client


def _write(path, data):
    Path(path).write_bytes(data)


def _read(path):
    return Path(path).read_bytes()


def _fingerprint(path):
    return hashlib.sha256(_read(path)).hexdigest(), Path(path).stat().st_mtime_ns


def test_parse_qobuz_album_id_from_bare_id_and_url():
    assert parse_qobuz_album_id("0603497941032") == "0603497941032"
    assert parse_qobuz_album_id("s72ps0jshvpwa") == "s72ps0jshvpwa"
    assert (
        parse_qobuz_album_id(
            "https://www.qobuz.com/us-en/album/rumours-fleetwood-mac/0603497941032"
        )
        == "0603497941032"
    )
    for invalid in (
        "not-an-id",
        "https://example.com/album/foo/123",
        "https://www.qobuz.com/us-en/artist/foo/123",
    ):
        with pytest.raises(BackfillError):
            parse_qobuz_album_id(invalid)


async def test_backfill_dry_run_prints_plan_without_writes(tmp_path):
    audio = tmp_path / "track.flac"
    _write(audio, b"audio")
    before = _fingerprint(audio)
    response = _response(
        [{"name": "Booklet", "url": "https://example.invalid/booklet.pdf"}]
    )
    client = _client(response)

    plan = await build_backfill_plan(client, str(tmp_path), "19512572", dry_run=True)
    result = await execute_plan(client, plan)

    assert plan.booklets[0].download is True
    assert plan.sidecar_action == "write"
    assert "Dry run: no booklets or sidecar will be written" in plan.lines()
    assert result.downloaded == []
    assert result.sidecar_written is False
    assert not (tmp_path / "Booklet.pdf").exists()
    assert not (tmp_path / SIDECAR_NAME).exists()
    assert _fingerprint(audio) == before


async def test_backfill_loopback_pdf_validation_collisions_and_sidecar(tmp_path):
    requests = []

    async def good(_request):
        requests.append("good")
        return web.Response(body=b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")

    async def bad(_request):
        requests.append("bad")
        return web.Response(body=b"<html>not a pdf</html>")

    app = web.Application()
    app.router.add_get("/good.pdf", good)
    app.router.add_get("/bad.pdf", bad)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    response = _response(
        [
            {"name": "Booklet", "url": f"{base}/good.pdf"},
            {"name": "Booklet", "url": f"{base}/bad.pdf"},
            {"name": "Existing", "url": f"{base}/good.pdf"},
        ]
    )
    audio = tmp_path / "track.flac"
    _write(audio, b"audio")
    existing = tmp_path / "Existing.pdf"
    _write(existing, b"keep me")
    before = _fingerprint(audio)
    try:
        async with aiohttp.ClientSession() as session:
            client = _client(response, session)
            plan = await build_backfill_plan(client, str(tmp_path), "19512572")

            assert [Path(action.path).name for action in plan.booklets] == [
                "Booklet.pdf",
                "Booklet-2.pdf",
                "Existing.pdf",
            ]
            assert [action.download for action in plan.booklets] == [True, True, False]
            result = await execute_plan(client, plan)

            assert [Path(path).name for path in result.downloaded] == ["Booklet.pdf"]
            assert len(result.errors) == 1
            assert "Booklet-2.pdf" in result.errors[0]
            assert "%PDF-" in result.errors[0]
            assert existing.read_bytes() == b"keep me"
            assert not (tmp_path / "Booklet-2.pdf").exists()
            assert _read(tmp_path / "Booklet.pdf").startswith(b"%PDF-")
            assert result.sidecar_written is True
            sidecar = read_sidecar(str(tmp_path))
            assert sidecar["album_id"] == "19512572"
            assert sidecar["album"] == "Rumours"
            assert _fingerprint(audio) == before
            assert not list(tmp_path.glob(".streamrip-booklet-*"))
            assert not list(tmp_path.glob(".streamrip-sidecar-*"))

            # Omitting ALBUM uses the sidecar identity. Existing files are
            # skipped, while the previously invalid PDF remains retryable.
            client.get_metadata.reset_mock()
            second = await build_backfill_plan(client, str(tmp_path), None)
            assert second.album_id == "19512572"
            client.get_metadata.assert_awaited_once_with("19512572", "album")
            assert [action.download for action in second.booklets] == [
                False,
                True,
                False,
            ]
            assert second.sidecar_action == "skip"
    finally:
        await runner.cleanup()

    assert requests == ["good", "bad"]


async def test_backfill_refuses_sidecar_for_different_album(tmp_path):
    sidecar = {
        "version": 1,
        "source": "qobuz",
        "album_id": "another-album",
        "album": "Other",
    }
    (tmp_path / SIDECAR_NAME).write_text(json.dumps(sidecar), encoding="utf-8")
    client = _client(_response([]))

    with pytest.raises(BackfillError, match="belongs to album"):
        await build_backfill_plan(client, str(tmp_path), "19512572")


async def test_backfill_requires_existing_folder_and_valid_sidecar(tmp_path):
    client = _client(_response([]))
    with pytest.raises(BackfillError, match="must already exist"):
        await build_backfill_plan(client, str(tmp_path / "missing"), "19512572")
    client.get_metadata.assert_not_awaited()

    (tmp_path / SIDECAR_NAME).write_text("not json", encoding="utf-8")
    with pytest.raises(BackfillError, match="Cannot read sidecar"):
        await build_backfill_plan(client, str(tmp_path), None)


def test_backfill_cli_dry_run_does_not_execute(tmp_path):
    cfg = MagicMock()
    cfg.__enter__.return_value = cfg
    cfg.__exit__.return_value = False
    cfg.session.downloads.folder = str(tmp_path)
    cfg.file.downloads.folder = str(tmp_path.parent)
    cfg.session.cli.dry_run = False
    main = MagicMock()
    main.__aenter__ = AsyncMock(return_value=main)
    main.__aexit__ = AsyncMock(return_value=None)
    client = MagicMock()
    main.get_logged_in_client = AsyncMock(return_value=client)
    plan = BackfillPlan(
        folder=str(tmp_path),
        album_id="19512572",
        album="Rumours",
        artist="Fleetwood Mac",
        sidecar_path=str(tmp_path / SIDECAR_NAME),
        sidecar_data={},
        sidecar_action="write",
        sidecar_reason="new",
        dry_run=True,
    )

    with (
        patch("streamrip.rip.cli.Main", return_value=main),
        patch(
            "streamrip.rip.cli.build_backfill_plan", new=AsyncMock(return_value=plan)
        ) as build,
        patch("streamrip.rip.cli.execute_plan", new=AsyncMock()) as execute,
        patch("streamrip.rip.cli.console", MagicMock()),
    ):
        result = CliRunner().invoke(
            backfill_command,
            ["--dry-run"],
            obj={"config": cfg},
        )

    assert result.exit_code == 0, result.output
    assert cfg.session.cli.dry_run is True
    build.assert_awaited_once_with(client, str(tmp_path), None, dry_run=True)
    execute.assert_not_awaited()


def test_backfill_cli_refuses_the_library_root(tmp_path):
    """Forgetting --folder must not write into the root of the library."""
    cfg = MagicMock()
    cfg.session.downloads.folder = str(tmp_path)
    cfg.file.downloads.folder = f"{tmp_path}/"

    with (
        patch("streamrip.rip.cli.Main") as main,
        patch("streamrip.rip.cli.console", MagicMock()) as console,
    ):
        result = CliRunner().invoke(
            backfill_command, ["0603497941032"], obj={"config": cfg}
        )

    assert result.exit_code == 1, result.output
    assert "--folder" in console.print.call_args.args[0]
    main.assert_not_called()
