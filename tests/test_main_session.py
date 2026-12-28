"""How Main handles cancelled items and a failing cleanup."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from streamrip.media.destinations import DestinationAllocator
from streamrip.rip import main as main_module
from streamrip.rip.main import Main


@pytest.fixture
def main():
    main = Main.__new__(Main)
    main.config = MagicMock()
    main.database = MagicMock(session_failures=set())
    main.clients = {}
    main.pending = []
    main.media = []
    main.destinations = DestinationAllocator()
    return main


async def test_a_cancelled_item_is_a_failure_not_a_media(main):
    cancelled = MagicMock(resolve=AsyncMock(side_effect=asyncio.CancelledError))
    media = MagicMock()
    main.pending = [cancelled, MagicMock(resolve=AsyncMock(return_value=media))]

    await main.resolve()

    assert main.media == [media]
    cancelled.outcome.fail.assert_called_once_with()


async def test_a_cancelled_download_is_counted(main):
    item = MagicMock(rip=AsyncMock(side_effect=asyncio.CancelledError))
    main.media = [item]

    await main.rip()

    outcome = item.outcome
    main.database.record_error.assert_called_once_with(
        outcome.source, outcome.kind, outcome.id
    )


async def test_cancelling_the_session_still_stops_it(main):
    """Only a child's own cancellation is a failure; Ctrl-C ends the run."""
    main.media = [MagicMock(rip=lambda _stats: asyncio.sleep(60))]
    task = asyncio.create_task(main.rip())
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_failing_cleanup_neither_hides_the_error_nor_stops(main, monkeypatch):
    artwork = MagicMock()
    monkeypatch.setattr(
        main_module, "clear_progress", MagicMock(side_effect=OSError("terminal"))
    )
    monkeypatch.setattr(main_module, "remove_artwork_tempdirs", artwork)

    with pytest.raises(ValueError, match="body"):
        async with main:
            raise ValueError("body")

    artwork.assert_called_once_with()
