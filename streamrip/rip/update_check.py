"""Tells the user that a newer upstream release exists."""

import logging
from collections.abc import Awaitable

import aiohttp
from rich.markdown import Markdown

from .. import __version__
from ..console import console
from ..utils.ssl_utils import get_aiohttp_connector_kwargs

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
        console.print(Markdown(notes))
