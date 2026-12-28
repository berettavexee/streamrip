"""The check for a newer release of this fork."""

from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from streamrip.rip import update_check


@pytest.fixture
def github(monkeypatch):
    """Answer the request in place of GitHub.

    Returns:
        The fake response; its ``get`` attribute records the request.
    """
    monkeypatch.setattr(update_check, "__version__", "3.0.0")
    response = MagicMock(json=AsyncMock())
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(get=MagicMock(return_value=context))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(aiohttp, "TCPConnector", MagicMock())
    monkeypatch.setattr(aiohttp, "ClientSession", MagicMock(return_value=session))
    response.get = session.get
    return response


async def test_only_the_releases_of_the_fork_are_read(github):
    github.json.return_value = {"tag_name": "v3.1.0", "body": "notes"}

    assert await update_check.latest_streamrip_version() == ("3.1.0", "notes")

    github.get.assert_called_once_with(
        "https://api.github.com/repos/berettavexee/streamrip/releases/latest"
    )


@pytest.mark.parametrize("failure", ["status", "not json", "no tag"])
async def test_a_failed_check_announces_nothing(github, failure):
    if failure == "status":  # rate limit, or no release at all
        github.raise_for_status.side_effect = RuntimeError("403")
    elif failure == "not json":
        github.json.side_effect = ValueError("<html>")
    else:
        github.json.return_value = {"message": "Not Found"}

    assert await update_check.latest_streamrip_version() == ("3.0.0", None)


@pytest.mark.parametrize(
    ("version", "notes", "printed"),
    [
        ("3.0.1", "notes", 2),
        ("3.10.0", None, 1),
        ("3.0.0", "notes", 0),
        ("2.9.9", "notes", 0),
        ("nightly", "notes", 0),
    ],
)
async def test_the_notice_is_only_for_a_newer_version(
    monkeypatch, version, notes, printed
):
    console = MagicMock()
    monkeypatch.setattr(update_check, "console", console)
    monkeypatch.setattr(update_check, "__version__", "3.0.0")

    await update_check.print_update_notice(AsyncMock(return_value=(version, notes))())

    assert console.print.call_count == printed
