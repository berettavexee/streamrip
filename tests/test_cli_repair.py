"""Tests for the `rip repair` command in streamrip/rip/cli.py."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from streamrip import db
from streamrip.media.repair import RepairTransaction
from streamrip.rip.cli import repair


@pytest.fixture(autouse=True)
def _no_logging_during_invoke():
    """Silence logging while these tests run, or CliRunner loses its output.

    `log_cli` is enabled project-wide, so pytest's live-log handler suspends
    and resumes global capture around every record it emits. That reassigns
    sys.stdout, dropping the last reference to the TextIOWrapper CliRunner
    installed over its BytesIO; the wrapper is then garbage-collected, closing
    the buffer before invoke() reads it back, and the call dies with
    "I/O operation on closed file".

    Every test here trips it: asyncio.run(), inside the `coro` decorator every
    async command is wrapped in, logs "Using selector: ..." at DEBUG on each
    invocation. click 8.2 reworked CliRunner and no longer breaks this way, but
    uv.lock pins 8.1, which is what CI installs.
    """
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


FAILED_ROWS = [
    ("deezer", "track", "1"),
    ("deezer", "track", "2"),
    ("qobuz", "track", "3"),
]


@pytest.fixture
def cfg():
    """A Config stand-in usable as the `with ctx.obj["config"] as cfg` target."""
    c = MagicMock()
    c.__enter__ = MagicMock(return_value=c)
    c.__exit__ = MagicMock(return_value=False)
    c.session.database.failed_downloads_path = "/db/failed.db"
    c.session.database.downloads_path = "/db/downloads.db"
    c.session.filepaths.add_singles_to_folder = False
    c.session.cli.dry_run = False
    return c


@pytest.fixture
def main():
    """An async-context-manager stand-in for Main."""
    instance = MagicMock()
    instance.failures = 0
    instance.add_all_by_id = AsyncMock()
    instance.resolve = AsyncMock()
    instance.rip = AsyncMock()
    instance.__aenter__ = AsyncMock(return_value=instance)
    instance.__aexit__ = AsyncMock(return_value=False)
    return instance


def _run(cfg, main, failed_rows, downloaded_ids, args=("--yes",)):
    """Invoke `rip repair` against fake databases.

    Args:
        cfg: The config fixture.
        main: The Main fixture.
        failed_rows: Rows the failed-downloads table starts with.
        downloaded_ids: Ids that succeed, i.e. whose failure the run clears.

    Returns:
        A ``(result, failed_db, downloads_db)`` tuple. ``result.printed`` holds
        everything the command sent to the rich console, which does not go
        through click's captured stdout.
    """
    failed_db = MagicMock()
    failed_db.all.return_value = list(failed_rows)
    failed_db.contains.side_effect = lambda source, media_type, id: (
        id not in downloaded_ids
    )
    downloads_db = MagicMock()
    downloads_db.contains.return_value = False
    console = MagicMock()

    with (
        patch("streamrip.rip.cli.db.Failed", return_value=failed_db),
        patch("streamrip.rip.cli.db.Downloads", return_value=downloads_db),
        patch("streamrip.rip.cli.Main", return_value=main),
        patch("streamrip.rip.cli.console", console),
    ):
        result = CliRunner().invoke(repair, list(args), obj={"config": cfg})

    result.printed = "\n".join(str(c.args[0]) for c in console.print.call_args_list)
    return result, failed_db, downloads_db


def test_repair_retries_every_failed_item(cfg, main):
    result, _, _ = _run(cfg, main, FAILED_ROWS, downloaded_ids=set())

    assert result.exit_code == 3
    main.add_all_by_id.assert_awaited_once_with(FAILED_ROWS)
    main.resolve.assert_awaited_once()
    main.rip.assert_awaited_once()


def test_repair_counts_only_the_items_that_succeeded(cfg, main):
    result, _, _ = _run(cfg, main, FAILED_ROWS, downloaded_ids={"1", "3"})

    assert result.exit_code == 3
    assert "Repaired 2/3" in result.printed
    assert "1 item(s) failed again" in result.printed


def test_repair_exits_with_a_code_when_a_track_of_a_repaired_album_fails(cfg, main):
    main.failures = 1
    result, _, _ = _run(cfg, main, FAILED_ROWS, downloaded_ids={"1", "2", "3"})
    assert result.exit_code == 3


def test_repair_reports_full_success_without_a_warning(cfg, main):
    result, _, _ = _run(cfg, main, FAILED_ROWS, downloaded_ids={"1", "2", "3"})

    assert "Repaired 3/3" in result.printed
    assert "failed again" not in result.printed


def test_repair_refuses_to_run_without_the_downloads_database(cfg, main):
    """`--no-db repair` removed rows from the real databases, recorded no
    success, and reported every item as failed."""
    cfg.session.database.downloads_enabled = False
    result, failed_db, downloads_db = _run(cfg, main, FAILED_ROWS, set())

    assert result.exit_code == 2
    assert "--no-db" in result.output
    main.add_all_by_id.assert_not_awaited()
    failed_db.remove.assert_not_called()
    downloads_db.remove.assert_not_called()


def test_repair_does_nothing_when_nothing_failed(cfg, main):
    result, failed_db, _ = _run(cfg, main, [], downloaded_ids=set())

    assert "No failed downloads to repair" in result.printed
    main.add_all_by_id.assert_not_awaited()
    failed_db.remove.assert_not_called()


def test_repair_puts_tracks_in_their_album_folder_by_default(cfg, main):
    """A repaired track is nearly always one missing from an otherwise
    complete album, so it has to rejoin that album's folder."""
    _run(cfg, main, FAILED_ROWS, downloaded_ids=set())

    assert cfg.session.filepaths.add_singles_to_folder is True


def test_repair_flat_leaves_the_folder_setting_alone(cfg, main):
    _run(cfg, main, FAILED_ROWS, downloaded_ids=set(), args=("--yes", "--flat"))

    assert cfg.session.filepaths.add_singles_to_folder is False


def test_repair_aborts_when_confirmation_is_declined(cfg, main):
    with patch("streamrip.rip.cli.Confirm.ask", return_value=False):
        result, failed_db, _ = _run(
            cfg, main, FAILED_ROWS, downloaded_ids=set(), args=()
        )

    assert "Repair aborted" in result.printed
    main.add_all_by_id.assert_not_awaited()
    failed_db.remove.assert_not_called()


def test_repair_proceeds_when_confirmation_is_accepted(cfg, main):
    with patch("streamrip.rip.cli.Confirm.ask", return_value=True):
        result, _, _ = _run(cfg, main, FAILED_ROWS, downloaded_ids=set(), args=())

    assert result.exit_code == 3
    main.add_all_by_id.assert_awaited_once()


def test_repair_returns_early_without_a_config(main):
    with patch("streamrip.rip.cli.Main", return_value=main):
        result = CliRunner().invoke(repair, ["--yes"], obj={"config": None})

    assert result.exit_code == 1
    main.add_all_by_id.assert_not_awaited()


# ---------------------------------------------------------------------------
# Against real sqlite tables
# ---------------------------------------------------------------------------


def test_repair_against_real_databases(tmp_path, cfg, main):
    """The full flow on real tables, including the stale-state case.

    Item "2" starts out recorded as both failed and downloaded -- the
    inconsistency older versions could produce. Repair must clear its downloads
    row so the retry isn't skipped, and, when it fails again, put it back: the
    file may be there from an earlier success.
    """
    failed_path = str(tmp_path / "failed.db")
    downloads_path = str(tmp_path / "downloads.db")
    cfg.session.database.failed_downloads_path = failed_path
    cfg.session.database.downloads_path = downloads_path

    failed_db = db.Failed(failed_path)
    for row in FAILED_ROWS:
        failed_db.add(row)
    # "2" with its source, "3" from before sources were stored.
    before = [("deezer", "2"), (db.UNKNOWN_SOURCE, "3")]
    for row in before:
        db.Downloads(downloads_path).add(row)

    async def fake_rip():
        """Only "1" and "3" download successfully this time."""
        database = db.Database(db.Downloads(downloads_path), db.Failed(failed_path))
        assert database.downloads.all() == []
        database.set_downloaded("deezer", "1")
        database.set_downloaded("qobuz", "3")

    main.rip = fake_rip

    with (
        patch("streamrip.rip.cli.Main", return_value=main),
        patch("streamrip.rip.cli.console"),
    ):
        result = CliRunner().invoke(repair, ["--yes"], obj={"config": cfg})

    assert result.exit_code == 3  # "2" is still failed
    assert [row[2] for row in db.Failed(failed_path).all()] == ["2"]
    assert db.Downloads(downloads_path).all() == [
        ("deezer", "1"),
        ("qobuz", "3"),
        ("deezer", "2"),  # restored because this repair failed again
        # The legacy global row for "3" is not restored after Qobuz succeeded:
        # it would make every other service skip the same numeric id.
    ]


def test_a_shared_legacy_mark_is_not_restored_after_any_success(tmp_path):
    """One legacy row can cover equal ids from two services.

    If only one repair succeeds, restoring the global row would make the other
    service skip that successful id on its next run. Its exact source row is
    sufficient; the still-failed service must remain retryable.
    """
    downloads = db.Downloads(str(tmp_path / "downloads.db"))
    failed = db.Failed(str(tmp_path / "failed.db"))
    failed.add(("deezer", "track", "7"))
    failed.add(("qobuz", "track", "7"))
    downloads.add((db.UNKNOWN_SOURCE, "7"))
    database = db.Database(downloads, failed)
    repairs = RepairTransaction(database)

    repairs.begin(failed.all())
    assert downloads.all() == []
    database.set_downloaded("deezer", "7")

    assert repairs.finish() == 1
    assert downloads.all() == [("deezer", "7")]
    assert failed.all() == [("qobuz", "track", "7")]


@pytest.mark.parametrize("child_succeeds", [True, False])
def test_a_legacy_mark_and_the_track_of_a_repaired_album(tmp_path, child_succeeds):
    """The track has no failure row of its own to tell that it succeeded."""
    downloads = db.Downloads(str(tmp_path / "downloads.db"))
    failed = db.Failed(str(tmp_path / "failed.db"))
    failed.add(("deezer", "track", "7"))
    failed.add(("qobuz", "album", "42"))
    downloads.add(("deezer", "7"))
    downloads.add((db.UNKNOWN_SOURCE, "7"))
    database = db.Database(downloads, failed)
    repairs = RepairTransaction(database)

    repairs.begin(failed.all())
    if child_succeeds:
        database.set_downloaded("qobuz", "7")
        database.clear_failed("qobuz", "album", "42")
    repairs.finish()

    assert database.downloaded("deezer", "7")
    assert database.downloaded("tidal", "7") is not child_succeeds


def test_an_interrupted_repair_keeps_the_downloads_table(tmp_path, cfg, main):
    failed_path = str(tmp_path / "failed.db")
    downloads_path = str(tmp_path / "downloads.db")
    cfg.session.database.failed_downloads_path = failed_path
    cfg.session.database.downloads_path = downloads_path
    db.Failed(failed_path).add(("deezer", "track", "2"))
    db.Downloads(downloads_path).add(("deezer", "2"))
    main.rip = AsyncMock(side_effect=KeyboardInterrupt)

    with (
        patch("streamrip.rip.cli.Main", return_value=main),
        patch("streamrip.rip.cli.console"),
    ):
        CliRunner().invoke(repair, ["--yes"], obj={"config": cfg})

    assert db.Downloads(downloads_path).contains(id="2")
    assert db.Failed(failed_path).contains(id="2")


def test_repair_counts_an_album_whose_failure_was_cleared(tmp_path, cfg, main):
    """Albums never enter the downloads table: resolving clears their row."""
    failed_path = str(tmp_path / "failed.db")
    cfg.session.database.failed_downloads_path = failed_path
    cfg.session.database.downloads_path = str(tmp_path / "downloads.db")
    db.Failed(failed_path).add(("deezer", "album", "42"))

    async def fake_resolve():
        db.Failed(failed_path).remove(id="42")

    main.resolve = fake_resolve
    console = MagicMock()
    with (
        patch("streamrip.rip.cli.Main", return_value=main),
        patch("streamrip.rip.cli.console", console),
    ):
        CliRunner().invoke(repair, ["--yes"], obj={"config": cfg})

    printed = "\n".join(str(c.args[0]) for c in console.print.call_args_list)
    assert "Repaired 1/1" in printed


@pytest.mark.parametrize(("failures", "exit_code"), [(0, 0), (1, 3)])
def test_a_dry_run_retries_without_touching_the_databases(
    tmp_path, cfg, main, failures, exit_code
):
    failed_path = str(tmp_path / "failed.db")
    downloads_path = str(tmp_path / "downloads.db")
    cfg.session.database.failed_downloads_path = failed_path
    cfg.session.database.downloads_path = downloads_path
    cfg.session.cli.dry_run = True
    db.Failed(failed_path).add(("deezer", "track", "2"))
    db.Downloads(downloads_path).add(("deezer", "2"))
    before = [(tmp_path / name).read_bytes() for name in ("failed.db", "downloads.db")]
    main.failures = failures

    async def fake_resolve():
        # Otherwise the retry would be skipped, and the dry run say nothing.
        assert not main.database.downloaded("deezer", "2")
        main.database.set_downloaded("deezer", "2")

    main.resolve = fake_resolve
    with (
        patch("streamrip.rip.cli.Main", return_value=main),
        patch("streamrip.rip.cli.console"),
    ):
        result = CliRunner().invoke(repair, ["--yes"], obj={"config": cfg})

    assert result.exit_code == exit_code
    after = [(tmp_path / name).read_bytes() for name in ("failed.db", "downloads.db")]
    assert after == before
