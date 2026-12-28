"""Where the log messages of a run go: the terminal, and a file on request."""

import asyncio
import logging

import click
from rich.logging import RichHandler
from rich.traceback import install

from ..console import console

logger = logging.getLogger("streamrip")


def setup_logging(verbose: bool, log_file: str | None) -> None:
    """Configure the log levels, the traceback display and the log file.

    Args:
        verbose: Show DEBUG messages and complete tracebacks in the terminal.
        log_file: File that receives every message at DEBUG level, if any.
    """
    logging.basicConfig(
        level="INFO",
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler()],
    )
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
