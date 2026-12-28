"""The three ways to use search results: a menu, the first one, or a file."""

from __future__ import annotations

import json
import platform
from typing import TYPE_CHECKING

import aiofiles

from ..console import console
from ..metadata import SearchResults

if TYPE_CHECKING:
    from .main import Main


async def _search(
    main: Main, source: str, media_type: str, query: str, limit: int
) -> SearchResults | None:
    """Search a service, and tell the user when nothing is found.

    Args:
        main: The session, used to log in.
        source: Service to search.
        media_type: Type of the items to find.
        query: What to search for.
        limit: Maximum number of results.

    Returns:
        The results, or ``None`` when there are none.
    """
    client = await main.get_logged_in_client(source)
    with console.status(f"[bold]Searching {source}", spinner="dots"):
        pages = await client.search(media_type, query, limit=limit)

    if pages:
        found = SearchResults.from_pages(source, media_type, pages)
        if found.results:
            return found
    console.print(f"[red]No search results found for query {query}")
    return None


async def search_interactive(
    main: Main, source: str, media_type: str, query: str
) -> None:
    """Let the user choose in a menu what to add to the session.

    Args:
        main: The session to add the choices to.
        source: Service to search.
        media_type: Type of the items to find.
        query: What to search for.
    """
    search_results = await _search(main, source, media_type, query, limit=100)
    if search_results is None:
        return

    if platform.system() == "Windows":  # simple term menu not supported for windows
        from pick import pick

        choices = pick(
            search_results.results,
            title=(
                f"{source.capitalize()} {media_type} search.\n"
                "Press SPACE to select, RETURN to download, CTRL-C to exit."
            ),
            multiselect=True,
            min_selection_count=1,
        )
        assert isinstance(choices, list)

        await main.add_all_by_id(
            [(source, media_type, item.id) for item, _ in choices],
        )

    else:
        from simple_term_menu import TerminalMenu

        menu = TerminalMenu(
            search_results.summaries(),
            preview_command=search_results.preview,
            preview_size=0.5,
            title=(
                f"Results for {media_type} '{query}' from {source.capitalize()}\n"
                "SPACE - select, ENTER - download, ESC - exit"
            ),
            cycle_cursor=True,
            clear_screen=True,
            multi_select=True,
        )
        chosen_ind = menu.show()
        if chosen_ind is None:
            console.print("[yellow]No items chosen. Exiting.")
        else:
            choices = search_results.get_choices(chosen_ind)
            await main.add_all_by_id(
                [(source, item.media_type(), item.id) for item in choices],
            )


async def search_take_first(
    main: Main, source: str, media_type: str, query: str
) -> None:
    """Add the first result to the session.

    Args:
        main: The session to add the result to.
        source: Service to search.
        media_type: Type of the item to find.
        query: What to search for.
    """
    search_results = await _search(main, source, media_type, query, limit=1)
    if search_results is not None:
        first = search_results.results[0]
        await main.add_by_id(source, first.media_type(), first.id)


async def search_output_file(
    main: Main, source: str, media_type: str, query: str, filepath: str, limit: int
) -> None:
    """Write the results to a JSON file, which ``rip file`` can read.

    Args:
        main: The session, used to log in.
        source: Service to search.
        media_type: Type of the items to find.
        query: What to search for.
        filepath: File to write.
        limit: Maximum number of results.
    """
    search_results = await _search(main, source, media_type, query, limit=limit)
    if search_results is None:
        return
    file_contents = json.dumps(search_results.as_list(source), indent=4)
    async with aiofiles.open(filepath, "w") as f:
        await f.write(file_contents)

    console.print(
        f"Wrote [purple]{len(search_results.results)}[/purple] results to [cyan]{filepath} as JSON!"
    )
