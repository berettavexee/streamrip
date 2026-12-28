import logging
import os
from abc import ABC, abstractmethod
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import ClassVar, TypeVar

from ..db import Database
from .destinations import DestinationAllocator

logger = logging.getLogger("streamrip")

T = TypeVar("T")


async def log_errors(awaitable: Awaitable[T], description: str) -> T | None:
    """Await one item of a group, logging its failure instead of raising.

    ``asyncio.gather`` propagates the first exception, so without this one
    album failing on a network error abandoned the rest of the discography.

    Args:
        awaitable: The work to run.
        description: What it does, for the log line.

    Returns:
        The awaitable's result, or None when it raised.
    """
    try:
        return await awaitable
    except Exception as e:
        logger.error("Error %s: %s: %s", description, type(e).__name__, e)
        return None


@dataclass
class DownloadStats:
    """Accumulates per-session download metrics.

    Attributes:
        tracks_downloaded: Number of tracks successfully downloaded and tagged.
        tracks_failed: Number of tracks that raised an exception during rip().
        bytes_downloaded: Total on-disk size of successfully downloaded files.
    """

    tracks_downloaded: int = field(default=0)
    tracks_failed: int = field(default=0)
    bytes_downloaded: int = field(default=0)

    def record_success(self, path: str) -> None:
        """Record a successful track download.

        Args:
            path: Absolute path to the final downloaded (and possibly converted) file.
        """
        self.tracks_downloaded += 1
        try:
            self.bytes_downloaded += os.path.getsize(path)
        except OSError:
            pass

    def record_failure(self) -> None:
        """Record a failed track download."""
        self.tracks_failed += 1

    def summary(self, elapsed: float, dry_run: bool = False) -> str:
        """Build a Rich-markup summary line for the end of a rip session.

        Args:
            elapsed: Total wall-clock time in seconds.
            dry_run: When True, labels the summary as a dry run and omits size.

        Returns:
            A Rich markup string ready to pass to console.print().
        """
        s = int(elapsed)
        time_str = f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"

        if dry_run:
            parts = [
                "[dim][DRY RUN][/dim]",
                f"[green]✔ {self.tracks_downloaded} tracks matched[/green]",
            ]
            if self.tracks_failed:
                parts.append(f"[red]✘ {self.tracks_failed} errors[/red]")
            parts.append(f"[yellow]⏱ {time_str}[/yellow]")
            return "  ".join(parts)

        n = self.bytes_downloaded
        if n >= 1_000_000_000:
            size_str = f"{n / 1_000_000_000:.2f} GB"
        elif n >= 1_000_000:
            size_str = f"{n / 1_000_000:.1f} MB"
        else:
            size_str = f"{n / 1_000:.0f} KB"

        parts = [f"[green]✔ {self.tracks_downloaded} tracks[/green]"]
        if self.tracks_failed:
            parts.append(f"[red]✘ {self.tracks_failed} errors[/red]")
        parts += [f"[blue]↓ {size_str}[/blue]", f"[yellow]⏱ {time_str}[/yellow]"]
        return "  ".join(parts)


@dataclass(frozen=True, slots=True)
class ItemOutcome:
    """Reports what became of one item to the databases.

    It keeps no state of its own: the databases do, and reporting the same
    outcome twice changes nothing.

    Attributes:
        db: Session database the outcome is written to.
        source: Service that provides the item.
        kind: Media type, such as ``track`` or ``album``.
        id: Identifier of the item on that service.
    """

    db: Database
    source: str
    kind: str
    id: str

    def succeed(self) -> None:
        """Clear the item's recorded failure, if any."""
        self.db.clear_failed(self.source, self.kind, self.id)

    def fail(self) -> None:
        """Record the item as failed, so that ``rip repair`` can retry it."""
        self.db.set_failed(self.source, self.kind, self.id)


@dataclass(kw_only=True)
class Media(ABC):
    """Abstract base for all downloadable media objects.

    Concrete subclasses (``Track``, ``Album``, ``Playlist``, ``Artist``,
    ``Label``) implement three lifecycle phases:

    1. :meth:`preprocess` — create directories, download cover art, etc.
    2. :meth:`download` — fetch and tag audio files.
    3. :meth:`postprocess` — update the database, run format conversion, etc.

    The template method :meth:`rip` calls them in order.  ``Track`` overrides
    ``rip`` to add dry-run support and per-track progress tracking.

    Both attributes are set by :func:`resolve_pending`.

    Attributes:
        destinations: Output names and locks shared by the whole session.
        outcome: Where :meth:`rip` reports, ``None`` for a collection that no
            id identifies (a Last.fm playlist, favorites). ``Track`` does not
            use it: it records itself, with its own rules.
    """

    destinations: DestinationAllocator = field(
        default_factory=DestinationAllocator, compare=False
    )
    outcome: ItemOutcome | None = field(default=None, compare=False)

    async def rip(self, stats: DownloadStats | None = None) -> None:
        """Execute the full preprocess → download → postprocess lifecycle.

        The outcome is about the item itself: a track that fails in an album or
        a playlist does not raise here, and is recorded on its own.

        Args:
            stats: Optional accumulator; when provided, each phase records
                success or failure via :class:`DownloadStats`.

        Raises:
            Exception: Whatever kept the item from being processed, after
                recording it.
        """
        try:
            await self.preprocess()
            await self.download(stats)
            await self.postprocess()
            # In the try: when the success cannot be recorded, it is a failure.
            if self.outcome is not None:
                self.outcome.succeed()
        except Exception:
            if self.outcome is not None:
                self.outcome.fail()
            raise

    @abstractmethod
    async def preprocess(self):
        """Create directories, download cover art, etc."""
        raise NotImplementedError

    @abstractmethod
    async def download(self, stats: DownloadStats | None = None):
        """Download and tag the actual audio files in the correct directories."""
        raise NotImplementedError

    @abstractmethod
    async def postprocess(self):
        """Update database, run conversion, delete garbage files etc."""
        raise NotImplementedError

    @staticmethod
    def batch(iterable, n=1):
        """Split *iterable* into consecutive chunks of at most *n* items.

        Args:
            iterable: Any sized iterable to partition.
            n: Maximum chunk size.

        Yields:
            Successive slices of *iterable*, each of length ≤ *n*.
        """
        total = len(iterable)
        for ndx in range(0, total, n):
            yield iterable[ndx : min(ndx + n, total)]


class Pending(ABC):
    """A deferred media request whose metadata has not yet been fetched.

    Each concrete subclass (``PendingTrack``, ``PendingAlbum``, etc.) wraps
    an item ID and the credentials needed to resolve it into a downloadable
    :class:`Media` object.  Resolution is intentionally deferred to allow
    batching of API calls: the next batch can be resolved while the current
    batch is downloading.

    Call :func:`resolve_pending` rather than :meth:`resolve`, which knows
    nothing of the session.

    Attributes:
        kind: Media type stored with a failure, ``None`` when no id identifies
            the item and ``rip repair`` therefore cannot retry it.
    """

    kind: ClassVar[str | None] = None

    @property
    def outcome(self) -> ItemOutcome | None:
        """Where to report what becomes of this item.

        Returns:
            Its outcome, or ``None`` when no id identifies it.
        """
        if self.kind is None:
            return None
        return ItemOutcome(self.db, self.client.source, self.kind, str(self.id))

    @abstractmethod
    async def resolve(self) -> Media | None:
        """Fetch metadata and resolve into a ready-to-download :class:`Media`.

        Returns:
            A fully initialised :class:`Media` instance, or ``None`` when the
            item is already in the database, unavailable, or its metadata
            cannot be fetched.
        """
        raise NotImplementedError


async def resolve_pending(
    pending: Pending, destinations: DestinationAllocator
) -> Media | None:
    """Resolve an item and attach what it shares with the rest of the session.

    Every item goes through here, whether it comes from the command line or
    from a collection. This is the only place that hands over the destinations:
    without them, two tracks with the same name would overwrite each other.

    Args:
        pending: The item to resolve.
        destinations: The session's output names and locks.

    Returns:
        What :meth:`Pending.resolve` returned, ready for :meth:`Media.rip`.

    Raises:
        Exception: An error that :meth:`Pending.resolve` did not foresee, after
            recording it: collections only log what their items raise.
    """
    try:
        media = await pending.resolve()
    except Exception:
        if pending.outcome is not None:
            pending.outcome.fail()
        raise
    if media is not None:
        media.destinations = destinations
        media.outcome = pending.outcome
    return media
