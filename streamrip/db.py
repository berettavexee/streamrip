"""Wrapper over a database that stores item IDs."""

import logging
import os
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import ClassVar

logger = logging.getLogger("streamrip")


class DatabaseInterface(ABC):
    """Abstract interface that all persistent storage backends must implement.

    The framework ships two concrete implementations:

    - :class:`DatabaseBase`: a real SQLite-backed table.
    - :class:`Dummy`: a no-op in-memory stub used when the database is
      disabled in configuration.
    """

    @abstractmethod
    def create(self):
        """Create the backing store (table, file, etc.) if it does not exist."""
        pass

    @abstractmethod
    def contains(self, **items) -> bool:
        """Return ``True`` when a row matching *items* exists in the store.

        Args:
            **items: Column-name / expected-value pairs to match against.

        Returns:
            ``True`` if a matching row exists, ``False`` otherwise.
        """
        pass

    @abstractmethod
    def add(self, kvs):
        """Insert a new row into the store.

        Args:
            kvs: Row values in the order expected by the concrete implementation.
        """
        pass

    @abstractmethod
    def remove(self, kvs):
        """Remove rows matching *kvs* from the store.

        Args:
            kvs: Row values that identify the row(s) to delete.
        """
        pass

    @abstractmethod
    def all(self) -> list:
        """Return all rows currently held in the store.

        Returns:
            A list of all stored rows.
        """
        pass


class Dummy(DatabaseInterface):
    """This exists as a mock to use in case databases are disabled."""

    def create(self):
        pass

    def contains(self, **_):
        return False

    def add(self, *_):
        pass

    def remove(self, *_):
        pass

    def all(self):
        return []


class ReadOnly(DatabaseInterface):
    """Expose a table without ever changing it.

    Used by dry runs, which must know what is already downloaded but download
    nothing themselves.
    """

    def __init__(self, table: DatabaseInterface):
        """Wrap a table.

        Args:
            table: The table to read from.
        """
        self.table = table

    def create(self):
        pass

    def contains(self, **items):
        return self.table.contains(**items)

    def add(self, *_):
        pass

    def remove(self, **_):
        pass

    def all(self):
        return self.table.all()


class DatabaseBase(DatabaseInterface):
    """A wrapper for an sqlite database."""

    structure: ClassVar[dict]
    name: ClassVar[str]

    def __init__(self, path: str):
        """Create a Database instance.

        :param path: Path to the database file.
        """
        if not self.structure:
            raise ValueError(f"{type(self).__name__}.structure must not be empty")
        if not self.name:
            raise ValueError(f"{type(self).__name__}.name must not be empty")
        if not path:
            raise ValueError("path must not be empty")

        self.path = path
        needs_create = not os.path.exists(self.path)
        self._conn = sqlite3.connect(self.path)
        if needs_create:
            self.create()

    def __del__(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def create(self):
        """Create a database."""
        params = ", ".join(
            f"{key} {' '.join(map(str.upper, props))} NOT NULL"
            for key, props in self.structure.items()
        )
        command = f"CREATE TABLE {self.name} ({params})"
        logger.debug("executing %s", command)
        self._conn.execute(command)
        self._conn.commit()

    def keys(self):
        """Get the column names of the table."""
        return self.structure.keys()

    def contains(self, **items) -> bool:
        """Check whether items matches an entry in the table.

        :param items: a dict of column-name + expected value
        :rtype: bool
        """
        allowed_keys = set(self.structure.keys())
        invalid = set(items.keys()) - allowed_keys
        if invalid:
            raise ValueError(f"Invalid key(s): {invalid}. Valid keys: {allowed_keys}")

        items = {k: str(v) for k, v in items.items()}
        conditions = " AND ".join(f"{key}=?" for key in items.keys())
        command = f"SELECT EXISTS(SELECT 1 FROM {self.name} WHERE {conditions})"
        logger.debug("Executing %s", command)
        return bool(self._conn.execute(command, tuple(items.values())).fetchone()[0])

    def add(self, items: tuple[str]):
        """Add a row to the table.

        :param items: Column-name + value. Values must be provided for all cols.
        :type items: Tuple[str]
        """
        if len(items) != len(self.structure):
            raise ValueError(f"Expected {len(self.structure)} values, got {len(items)}")

        params = ", ".join(self.structure.keys())
        question_marks = ", ".join("?" for _ in items)
        command = f"INSERT INTO {self.name} ({params}) VALUES ({question_marks})"
        logger.debug("Executing %s", command)
        logger.debug("Items to add: %s", items)
        try:
            self._conn.execute(command, tuple(items))
            self._conn.commit()
        except sqlite3.IntegrityError as e:
            # tried to insert an item that was already there
            logger.debug(e)

    def remove(self, **items):
        """Remove items from a table.

        Warning: NOT TESTED!

        :param items:
        """
        conditions = " AND ".join(f"{key}=?" for key in items.keys())
        command = f"DELETE FROM {self.name} WHERE {conditions}"
        logger.debug(command)
        self._conn.execute(command, tuple(items.values()))
        self._conn.commit()

    def all(self):
        """Iterate through the rows of the table."""
        return list(self._conn.execute(f"SELECT * FROM {self.name}"))

    def reset(self):
        """Delete the database file."""
        self._conn.close()
        self._conn = None
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass

    def clear(self) -> int:
        """Delete every row from the table, keeping the file and schema.

        Unlike :meth:`reset`, which removes the database file and leaves the
        connection unusable, this truncates the table in place so the object
        stays valid.

        Returns:
            The number of rows that were removed.
        """
        removed = len(self.all())
        self._conn.execute(f"DELETE FROM {self.name}")
        self._conn.commit()
        return removed


class Downloads(DatabaseBase):
    """A table that stores the downloaded IDs."""

    name = "downloads"
    structure: ClassVar[dict] = {
        "id": ["text", "unique"],
    }


class Failed(DatabaseBase):
    """A table that stores information about failed downloads."""

    name = "failed_downloads"
    structure: ClassVar[dict] = {
        "source": ["text"],
        "media_type": ["text"],
        "id": ["text", "unique"],
    }


@dataclass(slots=True)
class Database:
    """Thin facade over two :class:`DatabaseInterface` tables.

    Provides the only entry points that the rest of the codebase needs:
    checking whether a track has already been downloaded and recording
    successful or failed attempts.

    Attributes:
        downloads: Backend table that stores IDs of successfully downloaded
            tracks.
        failed: Backend table that records source, media type, and ID of
            tracks that could not be downloaded.
    """

    downloads: DatabaseInterface
    failed: DatabaseInterface
    # What failed during this run, whether or not a table records it.
    session_failures: set[tuple[str, str, str]] = field(default_factory=set)

    def downloaded(self, item_id: str) -> bool:
        """Return ``True`` when *item_id* is recorded in the downloads table.

        Args:
            item_id: Platform-specific track identifier.

        Returns:
            ``True`` if the track was already downloaded in a previous session.
        """
        return self.downloads.contains(id=item_id)

    def set_downloaded(self, item_id: str):
        """Mark *item_id* as successfully downloaded.

        An earlier failure is cleared, so that ``rip repair`` does not retry a
        track that has succeeded since.

        Args:
            item_id: Platform-specific track identifier to persist.
        """
        self.downloads.add((item_id,))
        self.failed.remove(media_type="track", id=item_id)
        self.session_failures = {
            (source, media_type, id)
            for source, media_type, id in self.session_failures
            if (media_type, id) != ("track", str(item_id))
        }

    def clear_failed(self, source: str, media_type: str, id: str):
        """Forget the recorded failure of an item, if any.

        Args:
            source: Service name (e.g. ``"deezer"``, ``"qobuz"``).
            media_type: Entity type (e.g. ``"track"``, ``"album"``).
            id: Platform-specific identifier of the item.
        """
        self.failed.remove(source=source, media_type=media_type, id=id)
        self.session_failures.discard((source, media_type, str(id)))

    def get_failed_downloads(self) -> list[tuple[str, str, str]]:
        """Return all rows from the failed-downloads table.

        Returns:
            A list of ``(source, media_type, id)`` 3-tuples for every track
            that failed in a previous session.
        """
        return self.failed.all()

    def set_failed(self, source: str, media_type: str, id: str):
        """Record a failed download attempt.

        Args:
            source: Service name (e.g. ``"deezer"``, ``"qobuz"``).
            media_type: Entity type (e.g. ``"track"``, ``"album"``).
            id: Platform-specific identifier of the failed item.
        """
        self.failed.add((source, media_type, id))
        self.record_error(source, media_type, id)

    def record_error(self, source: str, media_type: str, id: str):
        """Count a failure for this run only.

        For what ``rip repair`` cannot retry (a playlist, an unusable URL) but
        the summary and the exit code must still report. The same item is
        counted once, however many times it is recorded.

        Args:
            source: Service name.
            media_type: Entity type.
            id: Identifier of the failed item.
        """
        self.session_failures.add((source, media_type, str(id)))
