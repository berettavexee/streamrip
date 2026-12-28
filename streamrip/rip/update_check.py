"""Tells the user that a newer release of this fork exists."""

import logging
from collections.abc import Awaitable

import aiohttp
from rich.markdown import Markdown

from .. import __version__
from ..console import console
from ..utils.ssl_utils import get_aiohttp_connector_kwargs

logger = logging.getLogger("streamrip")

REPOSITORY = "berettavexee/streamrip"
# Neither PyPI nor nathom/streamrip: "streamrip" there is the upstream project,
# with its own version numbers.
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"


def _update_notice(latest_version: str) -> str:
    """Build the message announcing a newer release.

    Args:
        latest_version: Its version, without the ``v`` of the tag.

    Returns:
        A Rich markup string.
    """
    # `main` is the latest release (see publish.yml). Not `uv tool upgrade`: it
    # stays on the tag that was installed, if it was one.
    source = f"git+https://github.com/{REPOSITORY}.git@main"
    return (
        f"\n[green]streamrip [cyan]v{latest_version}[/cyan] is available "
        f"(you have v{__version__}). To install it, run\n"
        f"  [white][bold]uv tool install {source}[/bold][/white]\n"
        "or, if you installed it with pip,\n"
        f"  [white][bold]pip3 install --upgrade {source}[/bold][/white][/green]\n"
    )


async def latest_streamrip_version(verify_ssl: bool = True) -> tuple[str, str | None]:
    """Get the latest release of this fork from GitHub.

    Args:
        verify_ssl: Whether to verify SSL certificates.

    Returns:
        Its version and its notes. When it cannot be read, the version that is
        running and ``None``: a failed check must not disturb a download.
    """
    try:
        connector_kwargs = get_aiohttp_connector_kwargs(verify_ssl=verify_ssl)
        connector = aiohttp.TCPConnector(**connector_kwargs)

        async with aiohttp.ClientSession(
            connector=connector,
            trust_env=True,
            # The answer is awaited at the end of the session.
            timeout=aiohttp.ClientTimeout(total=10),
        ) as s:
            async with s.get(LATEST_RELEASE_URL) as resp:
                resp.raise_for_status()
                release = await resp.json(content_type=None)
        return release["tag_name"].removeprefix("v"), release.get("body")
    except Exception as e:
        logger.debug("Could not check for updates: %r", e)
        return __version__, None


def _parse_version(version: str) -> tuple[int, ...]:
    """Turn a version into something that can be compared.

    Args:
        version: A dotted version number.

    Returns:
        Its parts, or ``(0, 0, 0)`` when it is not a plain number.
    """
    try:
        return tuple(map(int, version.split(".")))
    except (ValueError, AttributeError):
        return (0, 0, 0)


async def print_update_notice(check: Awaitable[tuple[str, str | None]]) -> None:
    """Print the update notice and the release notes, if there is an update.

    Args:
        check: A running :func:`latest_streamrip_version`.
    """
    version, notes = await check
    if _parse_version(version) > _parse_version(__version__):
        console.print(_update_notice(version))
        if notes:
            console.print(Markdown(notes))
