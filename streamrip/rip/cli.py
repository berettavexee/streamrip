import asyncio
import json
import logging
import os
import shutil
import subprocess
from functools import wraps
from typing import Any

import aiofiles
import aiohttp
import click
from click_help_colors import HelpColorsGroup  # type: ignore
from rich.logging import RichHandler
from rich.markdown import Markdown
from rich.prompt import Confirm
from rich.traceback import install

from .. import __version__, db
from ..config import (
    DEFAULT_CONFIG_PATH,
    Config,
    NewerConfigError,
    OutdatedConfigError,
    set_user_defaults,
)
from ..console import console
from ..qobuz_backfill import BackfillError, build_backfill_plan, execute_plan
from ..utils.csv_input import CsvParseError
from ..utils.ssl_utils import get_aiohttp_connector_kwargs
from .main import Main
from .verify import VerifyEnvironmentError, verify_directory, write_json_report

logger = logging.getLogger("streamrip")


# PyPI's "streamrip" is the upstream project: upgrading from there would replace
# this fork, and lose its fixes. The right command depends on how it was installed.
FORK_UV_UPGRADE_COMMAND = "uv tool upgrade streamrip"
FORK_PIP_UPGRADE_COMMAND = (
    "pip3 install --upgrade git+https://github.com/berettavexee/streamrip.git@dev"
)


def _update_notice(latest_version: str) -> str:
    """Build the message announcing a newer upstream release.

    Args:
        latest_version: The upstream version published on PyPI.

    Returns:
        A Rich markup string.
    """
    return (
        f"\n[green]Upstream streamrip [cyan]v{latest_version}[/cyan] is available. "
        "This is a fork: to update it, run\n"
        f"  [white][bold]{FORK_UV_UPGRADE_COMMAND}[/bold][/white] "
        "if you installed it with uv, or\n"
        f"  [white][bold]{FORK_PIP_UPGRADE_COMMAND}[/bold][/white] "
        "if you installed it with pip.[/green]\n"
    )


# Exit code of a run that went to its end, but not every item succeeded. It is
# not 1, so that a script can tell it from a crash or an unusable config.
EXIT_ITEMS_FAILED = 3


def _exit_on_failures(ctx: click.Context, main: Main) -> None:
    """End the command with a non-zero code when an item failed.

    Args:
        ctx: The command's context.
        main: The finished session.

    Raises:
        click.exceptions.Exit: With ``EXIT_ITEMS_FAILED``, if anything failed.
    """
    if main.failures:
        ctx.exit(EXIT_ITEMS_FAILED)


def coro(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        return asyncio.run(f(*args, **kwargs))

    return wrapper


@click.group(
    cls=HelpColorsGroup,
    help_headers_color="yellow",
    help_options_color="green",
)
@click.version_option(version=__version__)
@click.option(
    "--config-path",
    default=DEFAULT_CONFIG_PATH,
    help="Path to the configuration file",
    type=click.Path(readable=True, writable=True),
)
@click.option(
    "-f",
    "--folder",
    help="The folder to download items into.",
    type=click.Path(file_okay=False, dir_okay=True),
)
@click.option(
    "-ndb",
    "--no-db",
    help="Download items even if they have been logged in the database",
    default=False,
    is_flag=True,
)
@click.option(
    "-q",
    "--quality",
    help="The maximum quality allowed to download",
    type=click.IntRange(min=0, max=4),
)
@click.option(
    "-c",
    "--codec",
    help="Convert the downloaded files to an audio codec (ALAC, FLAC, AIFF, MP3, AAC, OGG, or OPUS)",
)
@click.option(
    "--max-tracks",
    help="Stop after this many tracks from a playlist, a user's loved tracks, "
    "or an artist's top tracks. 0 (the default) means no limit.",
    type=click.IntRange(min=0),
)
@click.option(
    "--no-progress",
    help="Do not show progress bars",
    is_flag=True,
    default=False,
)
@click.option(
    "--no-ssl-verify",
    help="Disable SSL certificate verification (use if you encounter SSL errors)",
    is_flag=True,
    default=False,
)
@click.option(
    "-v",
    "--verbose",
    help="Enable verbose output (debug mode)",
    is_flag=True,
)
@click.option(
    "-l",
    "--log-file",
    help="Write all log messages (DEBUG level) to this file",
    type=click.Path(dir_okay=False, writable=True),
    default=None,
)
@click.option(
    "-n",
    "--dry-run",
    help="Resolve and match tracks but do not download anything",
    is_flag=True,
    default=False,
)
@click.pass_context
def rip(
    ctx,
    config_path,
    folder,
    no_db,
    quality,
    codec,
    max_tracks,
    no_progress,
    no_ssl_verify,
    verbose,
    log_file,
    dry_run,
):
    """Streamrip: the all in one music downloader."""
    global logger
    logging.basicConfig(
        level="INFO",
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler()],
    )
    logger = logging.getLogger("streamrip")
    if verbose:
        # No show_locals: a traceback is what people paste into bug reports,
        # and the locals of a failing frame routinely hold credentials -- the
        # ARL itself (`arl = '...'` in DeezerClient.login), and every Config
        # repr, which includes it. Masking by variable name could not catch
        # the reprs; the full stack and the DEBUG log stay available.
        install(
            console=console,
            suppress=[
                click,
            ],
        )
        logger.setLevel(logging.DEBUG)
        logger.debug("Showing all debug logs")
    else:
        install(console=console, suppress=[click, asyncio], max_frames=1)
        logger.setLevel(logging.INFO)

    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        # Attach to the root logger so all modules are captured, not just "streamrip"
        logging.getLogger().addHandler(fh)
        logging.getLogger().setLevel(logging.DEBUG)
        # Keep the terminal (Rich) handler at INFO — lowering the root logger to DEBUG
        # would otherwise let DEBUG messages bleed into the terminal output.
        for h in logging.getLogger().handlers:
            if isinstance(h, RichHandler):
                h.setLevel(logging.INFO)
        # The streamrip logger may be set to INFO (non-verbose mode); lower it to DEBUG
        # so its messages propagate to the file handler above.
        logger.setLevel(logging.DEBUG)
        logger.debug("Logging to file: %s", log_file)

    if not os.path.isfile(config_path):
        console.print(
            f"No file found at [bold cyan]{config_path}[/bold cyan], creating default config.",
        )
        set_user_defaults(config_path)

    # pass to subcommands
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path

    try:
        c = Config(config_path)
    except OutdatedConfigError as e:
        console.print(e)
        console.print("Auto-updating config file...")
        backup = Config.update_file(config_path)
        if backup is not None:
            console.print(f"Previous config saved to [bold cyan]{backup}[/bold cyan]")
        c = Config(config_path)
    except NewerConfigError as e:
        # Not the generic message below: resetting would lose the config.
        console.print(f"[red]{e}[/red]")
        ctx.obj["config"] = None
        return
    except Exception as e:
        console.print(
            f"Error loading config from [bold cyan]{config_path}[/bold cyan]: {e}\n"
            "Try running [bold]rip config reset[/bold]",
        )
        ctx.obj["config"] = None
        return

    # set session config values to command line args
    if no_db:
        c.session.database.downloads_enabled = False
    if folder is not None:
        c.session.downloads.folder = folder

    if quality is not None:
        c.session.qobuz.quality = quality
        c.session.tidal.quality = quality
        c.session.deezer.quality = quality
        c.session.soundcloud.quality = quality

    if codec is not None:
        c.session.conversion.enabled = True
        valid_codecs = ("ALAC", "FLAC", "AIFF", "OGG", "MP3", "AAC", "OPUS")
        if codec.upper() not in valid_codecs:
            raise click.BadParameter(
                f"codec must be one of {valid_codecs}", param_hint="'--codec'"
            )
        c.session.conversion.codec = codec.upper()

    if max_tracks is not None:
        c.session.cli.max_tracks = max_tracks

    if no_progress:
        c.session.cli.progress_bars = False

    if dry_run:
        c.session.cli.dry_run = True

    if no_ssl_verify:
        c.session.downloads.verify_ssl = False

    ctx.obj["config"] = c


@rip.command()
@click.argument("urls", nargs=-1, required=True)
@click.pass_context
@coro
async def url(ctx, urls):
    """Download content from URLs.

    Supported URL formats:

    \b
    Deezer:
      https://www.deezer.com/fr/track/123456
      https://www.deezer.com/fr/album/123456
      https://www.deezer.com/fr/playlist/123456
      https://www.deezer.com/fr/artist/123456
      https://www.deezer.com/fr/profile/USER_ID/loved   (liked tracks)

    \b
    Qobuz:
      https://www.qobuz.com/us-en/album/...
      https://www.qobuz.com/us-en/interpreter/...

    \b
    Tidal:
      https://tidal.com/browse/album/...
      https://tidal.com/browse/track/...

    \b
    SoundCloud:
      https://soundcloud.com/artist/track
    """
    if ctx.obj["config"] is None:
        ctx.exit(1)

    try:
        with ctx.obj["config"] as cfg:
            cfg: Config
            updates = cfg.session.misc.check_for_updates
            if updates:
                # Run in background
                version_coro = asyncio.create_task(
                    latest_streamrip_version(
                        verify_ssl=cfg.session.downloads.verify_ssl
                    )
                )
            else:
                version_coro = None

            async with Main(cfg) as main:
                await main.add_all(urls)
                await main.resolve()
                await main.rip()

            if version_coro is not None:
                latest_version, notes = await version_coro

                def _ver(v):
                    try:
                        return tuple(map(int, v.split(".")))
                    except (ValueError, AttributeError):
                        return (0, 0, 0)

                if _ver(latest_version) > _ver(__version__):
                    console.print(_update_notice(latest_version))

                    console.print(Markdown(notes))

            _exit_on_failures(ctx, main)

    except aiohttp.ClientConnectorCertificateError as e:
        from ..utils.ssl_utils import print_ssl_error_help

        console.print(f"[red]SSL Certificate verification error: {e}[/red]")
        print_ssl_error_help()
        ctx.exit(1)


@rip.command()
@click.argument(
    "path",
    required=True,
    type=click.Path(exists=True, readable=True, file_okay=True, dir_okay=False),
)
@click.pass_context
@coro
async def file(ctx, path):
    """Download content from URLs in a file.

    Example usage:

        rip file urls.txt
    """
    if ctx.obj["config"] is None:
        ctx.exit(1)
    try:
        with ctx.obj["config"] as cfg:
            async with Main(cfg) as main:
                async with aiofiles.open(path, "r") as f:
                    content = await f.read()
                    try:
                        items: Any = json.loads(content)
                        loaded = True
                    except json.JSONDecodeError:
                        items = content.split()
                        loaded = False
                if loaded:
                    console.print(
                        f"Detected json file. Loading [yellow]{len(items)}[/yellow] items"
                    )
                    await main.add_all_by_id(
                        [(i["source"], i["media_type"], i["id"]) for i in items]
                    )
                else:
                    s = set(items)
                    if len(s) < len(items):
                        console.print(
                            f"Found [orange]{len(items) - len(s)}[/orange] repeated URLs!"
                        )
                        items = list(s)
                    console.print(
                        f"Detected list of urls. Loading [yellow]{len(items)}[/yellow] items"
                    )
                    await main.add_all(items)

                await main.resolve()
                await main.rip()
            _exit_on_failures(ctx, main)
    except aiohttp.ClientConnectorCertificateError as e:
        from ..utils.ssl_utils import print_ssl_error_help

        console.print(f"[red]SSL Certificate verification error: {e}[/red]")
        print_ssl_error_help()
        ctx.exit(1)


@rip.command()
@click.argument(
    "path",
    required=True,
    type=click.Path(exists=True, readable=True, file_okay=False, dir_okay=True),
)
@click.option(
    "--json",
    "json_path",
    default=None,
    type=click.Path(dir_okay=False, writable=True),
    help="Write a versioned JSON report to this file.",
)
@click.option(
    "--workers",
    default=4,
    show_default=True,
    type=click.IntRange(min=1, max=32),
    help="Maximum number of files to verify concurrently.",
)
@click.pass_context
@coro
async def verify(ctx, path, json_path, workers):
    """Verify audio files recursively without modifying them.

    FLAC files are fully decoded and their decoded MD5 is compared with the
    STREAMINFO signature. Missing tags or covers are warnings, not corruption.
    Exit codes: 0 = no errors, 1 = verification failures, 2 = invalid environment.
    """
    if ctx.obj["config"] is None:
        ctx.exit(2)
    try:
        report = await verify_directory(path, workers=workers)
    except VerifyEnvironmentError as exc:
        console.print(str(exc), style="red", markup=False)
        ctx.exit(2)

    for item in report.files:
        for message in item.errors:
            console.print(f"{item.path}: {message}", style="red", markup=False)
        for message in item.warnings:
            console.print(f"{item.path}: {message}", style="yellow", markup=False)

    if json_path:
        try:
            await asyncio.to_thread(write_json_report, report, json_path)
        except VerifyEnvironmentError as exc:
            console.print(str(exc), style="red", markup=False)
            ctx.exit(2)
        console.print(f"JSON report written to {json_path}", style="cyan", markup=False)

    summary = report.summary()
    console.print(
        f"Verified {summary['total']} file(s): {summary['passed']} passed, "
        f"{summary['failed']} failed, "
        f"{summary['files_with_warnings']} with warnings.",
        style="red" if report.failed else "green",
    )
    if report.failed:
        ctx.exit(1)


@rip.command("qobuz-backfill")
@click.argument("album", required=False)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show the plan without downloading booklets or writing the sidecar.",
)
@click.pass_context
@coro
async def qobuz_backfill(ctx, album, dry_run):
    """Add Qobuz booklet PDFs and metadata to an existing album folder.

    ALBUM is a Qobuz album URL or bare ID. If omitted, the album ID is read
    from .streamrip-qobuz.json in the folder selected by the global --folder.
    Audio files are never renamed, retagged, converted or deleted.
    """
    config = ctx.obj["config"]
    if config is None:
        ctx.exit(1)
    # Without --folder this is the root of the library, where one album's
    # booklets and sidecar do not belong.
    folder, library = await asyncio.to_thread(
        lambda: [
            os.path.realpath(os.path.expanduser(c.downloads.folder))
            for c in (config.session, config.file)
        ]
    )
    if folder == library:
        console.print(
            f"{folder} is the root of the download folder, not an album. Select "
            'the album folder: rip --folder "/path/to/album" qobuz-backfill',
            style="red",
            markup=False,
        )
        ctx.exit(1)
    if dry_run:
        config.session.cli.dry_run = True
    with config as cfg:
        async with Main(cfg) as main:
            client = await main.get_logged_in_client("qobuz")
            try:
                plan = await build_backfill_plan(
                    client,
                    cfg.session.downloads.folder,
                    album,
                    dry_run=cfg.session.cli.dry_run,
                )
            except BackfillError as exc:
                console.print(str(exc), style="red", markup=False)
                ctx.exit(1)
            for line in plan.lines():
                console.print(line, markup=False)
            if plan.dry_run:
                return
            try:
                result = await execute_plan(client, plan)
            except BackfillError as exc:
                console.print(str(exc), style="red", markup=False)
                ctx.exit(1)
            for error in result.errors:
                console.print(error, style="red", markup=False)
            if result.sidecar_written:
                console.print(
                    f"Sidecar written: {plan.sidecar_path}", style="cyan", markup=False
                )
            console.print(
                f"Backfill complete: {len(result.downloaded)} booklet(s) downloaded, "
                f"{len(result.skipped)} item(s) skipped, "
                f"{len(result.errors)} error(s).",
                style="red" if result.errors else "green",
            )
            if result.errors:
                ctx.exit(1)


@rip.group()
def config():
    """Manage configuration files."""


@config.command("open")
@click.option("-v", "--vim", help="Open in (Neo)Vim", is_flag=True)
@click.pass_context
def config_open(ctx, vim):
    """Open the config file in a text editor."""
    config_path = ctx.obj["config_path"]

    console.print(f"Opening file at [bold cyan]{config_path}")
    if vim:
        if shutil.which("nvim") is not None:
            subprocess.run(["nvim", config_path])
        elif shutil.which("vim") is not None:
            subprocess.run(["vim", config_path])
        else:
            logger.error("Could not find nvim or vim. Using default launcher.")
            click.launch(config_path)
    else:
        click.launch(config_path)


@config.command("reset")
@click.option("-y", "--yes", help="Don't ask for confirmation.", is_flag=True)
@click.pass_context
def config_reset(ctx, yes):
    """Reset the config file."""
    config_path = ctx.obj["config_path"]
    if not yes:
        if not Confirm.ask(
            f"Are you sure you want to reset the config file at {config_path}?",
        ):
            console.print("[green]Reset aborted")
            return

    set_user_defaults(config_path)
    console.print(f"Reset the config file at [bold cyan]{config_path}!")


@config.command("path")
@click.pass_context
def config_path(ctx):
    """Display the path of the config file."""
    config_path = ctx.obj["config_path"]
    console.print(f"Config path: [bold cyan]'{config_path}'")


@rip.group()
def database():
    """View and modify the downloads and failed downloads databases."""


@database.command("browse")
@click.argument("table")
@click.pass_context
def database_browse(ctx, table):
    """Browse the contents of a table.

    Available tables:

        * Downloads

        * Failed
    """
    from rich.table import Table

    if ctx.obj["config"] is None:
        ctx.exit(1)
    cfg: Config = ctx.obj["config"]

    if table.lower() == "downloads":
        downloads = db.Downloads(cfg.session.database.downloads_path, read_only=True)
        t = Table(title="Downloads database")
        t.add_column("Row")
        t.add_column("Source")
        t.add_column("ID")
        for i, row in enumerate(downloads.all()):
            t.add_row(f"{i:02}", *row)
        console.print(t)

    elif table.lower() == "failed":
        failed = db.Failed(cfg.session.database.failed_downloads_path, read_only=True)
        t = Table(title="Failed downloads database")
        t.add_column("Row")
        t.add_column("Source")
        t.add_column("Media Type")
        t.add_column("ID")
        for i, row in enumerate(failed.all()):
            t.add_row(f"{i:02}", *row)
        console.print(t)

    else:
        console.print(
            f"[red]Invalid database[/red] [bold]{table}[/bold]. [red]Choose[/red] [bold]downloads "
            "[red]or[/red] failed[/bold].",
        )


@database.command("clear")
@click.argument(
    "table",
    type=click.Choice(["downloads", "failed", "all"], case_sensitive=False),
)
@click.option("-y", "--yes", is_flag=True, help="Don't ask for confirmation.")
@click.pass_context
def database_clear(ctx, table, yes):
    """Purge a database table.

    streamrip skips every track already in the downloads database, even after
    its file was deleted; and `rip repair` keeps retrying every failure logged
    in the failed-downloads database. Clearing a table forgets those entries.

    Tables:

        * downloads: the tracks streamrip has recorded as downloaded

        * failed: the failures kept for `rip repair`

        * all: both
    """
    if ctx.obj["config"] is None:
        ctx.exit(1)
    cfg: Config = ctx.obj["config"]

    choice = table.lower()
    dry_run = cfg.session.cli.dry_run
    c = cfg.session.database
    tables = []
    if choice in ("downloads", "all"):
        downloads = db.Downloads(c.downloads_path, read_only=dry_run)
        tables.append(("downloaded track(s)", downloads))
    if choice in ("failed", "all"):
        failed = db.Failed(c.failed_downloads_path, read_only=dry_run)
        tables.append(("failed download(s)", failed))

    counts = [len(t.all()) for _, t in tables]
    if sum(counts) == 0:
        console.print("[green]Nothing to clear.")
        return

    summary = " and ".join(
        f"[yellow]{n}[/yellow] {label}" for n, (label, _) in zip(counts, tables)
    )
    if dry_run:
        console.print(f"[dim]\\[DRY RUN][/dim] Would clear {summary}.")
        return
    if not yes and not Confirm.ask(f"Clear {summary}?"):
        console.print("[green]Clear aborted")
        return

    for _, table_db in tables:
        table_db.clear()
    console.print(f"[green]Cleared {summary}.")


@rip.command()
@click.option("-y", "--yes", help="Don't ask for confirmation.", is_flag=True)
@click.option(
    "--flat",
    help="Put repaired tracks straight in the download folder instead of "
    "their album folder.",
    is_flag=True,
)
@click.pass_context
@coro
async def repair(ctx, yes, flat):
    """Retry downloads that previously failed.

    Reads the failed downloads database, retries every item in it, and clears
    the ones that succeed. Items that fail again stay logged, so the command
    can simply be run again later.

    Failed tracks are retried one by one, but land in their album's folder so
    they rejoin the album they went missing from. Pass --flat to drop them in
    the download folder instead.
    """
    if ctx.obj["config"] is None:
        ctx.exit(1)

    if not ctx.obj["config"].session.database.downloads_enabled:
        raise click.UsageError(
            "repair needs the downloads database to know which items succeed. "
            "Run it without --no-db, and with downloads_enabled = true in the config."
        )

    with ctx.obj["config"] as cfg:
        cfg: Config
        # A repaired track is almost always one track missing from an album
        # that was otherwise downloaded, so it belongs in that album's folder
        # rather than loose in the download root. Only the in-memory session
        # copy is touched; config.toml is left alone.
        if not flat:
            cfg.session.filepaths.add_singles_to_folder = True

        # Without it, Main would neither clear nor record failures.
        cfg.session.database.failed_downloads_enabled = True

        # A dry run works on copies in memory, which can be changed freely.
        dry_run = cfg.session.cli.dry_run
        c = cfg.session.database
        failed_db = db.Failed(c.failed_downloads_path, read_only=dry_run)
        downloads_db = db.Downloads(c.downloads_path, read_only=dry_run)
        failed_items = failed_db.all()

        if not failed_items:
            console.print("[green]No failed downloads to repair!")
            return

        console.print(f"Found [yellow]{len(failed_items)}[/yellow] failed download(s).")
        if not yes and not Confirm.ask("Retry them now?"):
            console.print("[green]Repair aborted")
            return

        # A track can be in both tables: older versions marked one downloaded
        # even after it failed, and did not clear the failure of one that
        # succeeded later. Unmark it, or resolve() would skip the retry. Rows
        # from before sources were stored count for every service.
        marked = [
            (row_source, item_id)
            for source, media_type, item_id in failed_items
            if media_type == "track"
            for row_source in (source, db.UNKNOWN_SOURCE)
            if downloads_db.contains(source=row_source, id=item_id)
        ]
        for source, item_id in marked:
            downloads_db.remove(source=source, id=item_id)

        try:
            async with Main(cfg) as main:
                if dry_run:
                    # Its own copies would still have the marks removed above.
                    main.database = db.Database(downloads_db, failed_db)
                await main.add_all_by_id(failed_items)
                await main.resolve()
                await main.rip()
        finally:
            # The run clears the failure of what succeeds: a track once it is
            # downloaded and tagged, anything else once it is processed (its
            # tracks record their own failures).
            repaired = [
                (source, media_type, item_id)
                for source, media_type, item_id in failed_items
                if not failed_db.contains(
                    source=source, media_type=media_type, id=item_id
                )
            ]
            # The file of a track that failed again may well be there from an
            # earlier success, and a row without a source may stand for another
            # service: put everything back. Rows already there are kept as is.
            for row in marked:
                downloads_db.add(row)

        if dry_run:
            _exit_on_failures(ctx, main)
            return

        console.print(f"[green]Repaired {len(repaired)}/{len(failed_items)} item(s).")
        if len(repaired) < len(failed_items):
            console.print(
                f"[yellow]{len(failed_items) - len(repaired)} item(s) failed again "
                "and are still logged. Run [bold]rip repair[/bold] to try again."
            )
            ctx.exit(EXIT_ITEMS_FAILED)
        # An album is repaired once processed, even if some of its tracks failed.
        _exit_on_failures(ctx, main)


@rip.command()
@click.option(
    "-f",
    "--first",
    help="Automatically download the first search result without showing the menu.",
    is_flag=True,
)
@click.option(
    "-o",
    "--output-file",
    help="Write search results to a file instead of showing interactive menu.",
    type=click.Path(writable=True),
)
@click.option(
    "-n",
    "--num-results",
    help="Maximum number of search results to show",
    default=100,
    type=click.IntRange(min=1),
)
@click.argument("source", required=True)
@click.argument("media-type", required=True)
@click.argument("query", required=True)
@click.pass_context
@coro
async def search(ctx, first, output_file, num_results, source, media_type, query):
    """Search for content using a specific source.

    Example:

        rip search qobuz album 'rumours'
    """
    if ctx.obj["config"] is None:
        ctx.exit(1)
    if first and output_file:
        console.print("Cannot choose --first and --output-file!")
        return
    with ctx.obj["config"] as cfg:
        async with Main(cfg) as main:
            if first:
                await main.search_take_first(source, media_type, query)
            elif output_file:
                await main.search_output_file(
                    source, media_type, query, output_file, num_results
                )
            else:
                await main.search_interactive(source, media_type, query)
            await main.resolve()
            await main.rip()
        _exit_on_failures(ctx, main)


@rip.command()
@click.option("-s", "--source", help="The source to search tracks on.")
@click.option(
    "-fs",
    "--fallback-source",
    help="The source to search tracks on if no results were found with the main source.",
)
@click.argument(
    "path",
    required=True,
    type=click.Path(exists=True, readable=True, file_okay=True, dir_okay=False),
)
@click.pass_context
@coro
async def csv(ctx, source, fallback_source, path):
    """Download tracks from a CSV file with title and artist columns.

    Optional duration columns are expressed in seconds (duration) or
    milliseconds (duration_ms). Comma, semicolon and tab delimiters are
    supported. Matching uses the [lastfm] source, fallback and min_score config.
    """
    config = ctx.obj["config"]
    if config is None:
        ctx.exit(1)
    if source is not None:
        config.session.lastfm.source = source
    if fallback_source is not None:
        config.session.lastfm.fallback_source = fallback_source
    with config as cfg:
        async with Main(cfg) as main:
            try:
                await main.resolve_csv(path)
            except CsvParseError as exc:
                console.print(str(exc), style="red")
                ctx.exit(1)
            await main.rip()
        _exit_on_failures(ctx, main)


@rip.command()
@click.option("-s", "--source", help="The source to search tracks on.")
@click.option(
    "-fs",
    "--fallback-source",
    help="The source to search tracks on if no results were found with the main source.",
)
@click.argument("url", required=True)
@click.pass_context
@coro
async def lastfm(ctx, source, fallback_source, url):
    """Download tracks from a last.fm playlist."""
    config = ctx.obj["config"]
    if config is None:
        ctx.exit(1)
    if source is not None:
        config.session.lastfm.source = source
    if fallback_source is not None:
        config.session.lastfm.fallback_source = fallback_source
    with config as cfg:
        async with Main(cfg) as main:
            await main.resolve_lastfm(url)
            await main.rip()
        _exit_on_failures(ctx, main)


@rip.command()
@click.argument("source")
@click.argument("media-type")
@click.argument("id")
@click.pass_context
@coro
async def id(ctx, source, media_type, id):
    """Download an item by ID."""
    if ctx.obj["config"] is None:
        ctx.exit(1)
    with ctx.obj["config"] as cfg:
        async with Main(cfg) as main:
            await main.add_by_id(source, media_type, id)
            await main.resolve()
            await main.rip()
        _exit_on_failures(ctx, main)


async def latest_streamrip_version(verify_ssl: bool = True) -> tuple[str, str | None]:
    """Get the latest streamrip version from PyPI and release notes from GitHub.

    Args:
        verify_ssl: Whether to verify SSL certificates

    Returns:
        A tuple of (version, release_notes)
    """
    try:
        connector_kwargs = get_aiohttp_connector_kwargs(verify_ssl=verify_ssl)
        connector = aiohttp.TCPConnector(**connector_kwargs)

        async with aiohttp.ClientSession(connector=connector, trust_env=True) as s:
            async with s.get("https://pypi.org/pypi/streamrip/json") as resp:
                data = await resp.json(content_type=None)
            version = data["info"]["version"]

            if version == __version__:
                return version, None

            async with s.get(
                "https://api.github.com/repos/nathom/streamrip/releases/latest"
            ) as resp:
                gh = await resp.json(content_type=None)
            notes = gh.get("body") if isinstance(gh, dict) else None
        return version, notes
    except Exception as e:
        logger.debug("Could not check for updates: %s", e)
        return __version__, None


if __name__ == "__main__":
    rip()
