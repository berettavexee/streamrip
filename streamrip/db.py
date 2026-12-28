"""Wrapper over a database that stores item IDs."""

import logging
import os
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

logger = logging.getLogger("streamrip")

# Stamped in each database file (PRAGMA user_version). 0: rows identified by
# their id alone. 1: by source and id, plus media type for failures.
SCHEMA_VERSION = 1

# Every table streamrip creates, each in a file of its own.
TABLE_NAMES = frozenset({"downloads", "failed_downloads"})

# Source of the downloads recorded in version 0, which did not store it.
UNKNOWN_SOURCE = ""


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

    def remove(self, *_, **__):
        pass

    def all(self):
        return []


class DatabaseBase(DatabaseInterface):
    """A wrapper for an sqlite database."""

    structure: ClassVar[dict]
    name: ClassVar[str]
    # Columns that identify a row together. An id alone does not: every service
    # numbers its own items, and a track can share its id with an album.
    unique: ClassVar[tuple[str, ...]] = ()
    # SQL that reads a version 0 row as a current one (see _migrate).
    legacy_columns: ClassVar[str] = "*"

    def __init__(self, path: str, read_only: bool = False):
        """Open the table, creating or migrating it as needed.

        Args:
            path: Path to the database file.
            read_only: Work on a copy in memory, for dry runs. The file is only
                read: not created, not migrated, and unaware of later changes.

        Raises:
            ValueError: When the path, or the subclass's definition, is empty,
                or when the file holds the other table of TABLE_NAMES.
            sqlite3.Error: When the file cannot be opened or migrated. A failed
                migration leaves it as it was.
        """
        if not self.structure:
            raise ValueError(f"{type(self).__name__}.structure must not be empty")
        if not self.name:
            raise ValueError(f"{type(self).__name__}.name must not be empty")
        if not path:
            raise ValueError("path must not be empty")

        self.path = path
        exists = os.path.exists(self.path)
        if read_only:
            self._conn = sqlite3.connect(":memory:")
            if exists:
                self._load_copy()
        else:
            self._conn = sqlite3.connect(self.path)

        other = next(iter(self._tables() & (TABLE_NAMES - {self.name})), None)
        if other is not None:
            # The version is stored per file, so two tables cannot share one.
            self._conn.close()
            raise ValueError(
                f"{self.path} is used for both {self.name!r} and {other!r}: "
                "downloads_path and failed_downloads_path must be two "
                "different files."
            )
        if not exists:
            self.create()
        elif self._version() < SCHEMA_VERSION:
            if not read_only:
                self._back_up()
            self._migrate()

    def _load_copy(self):
        """Copy the file into the connection, without ever writing to it."""
        source = sqlite3.connect(
            f"{Path(self.path).absolute().as_uri()}?mode=ro", uri=True
        )
        try:
            source.backup(self._conn)
        finally:
            source.close()

    def _tables(self) -> set[str]:
        """Return the names of the tables in the file."""
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        return {name for (name,) in rows}

    def __del__(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def create(self):
        """Create the table, in the current version."""
        self._create_table()
        self._conn.commit()

    def _create_table(self):
        """Create the table and stamp its version, without committing."""
        params = [
            f"{key} {' '.join(map(str.upper, props))} NOT NULL"
            for key, props in self.structure.items()
        ]
        if self.unique:
            params.append(f"UNIQUE ({', '.join(self.unique)})")
        command = f"CREATE TABLE {self.name} ({', '.join(params)})"
        logger.debug("executing %s", command)
        self._conn.execute(command)
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _version(self) -> int:
        """Return the schema version stamped in the file, 0 before versions."""
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def _back_up(self):
        """Save the file as ``<path>.v0.bak`` before it is migrated.

        Raises:
            sqlite3.Error: When the backup cannot be written.
        """
        backup_path = f"{self.path}.v0.bak"
        backup = sqlite3.connect(backup_path)
        try:
            self._conn.backup(backup)
        finally:
            backup.close()
        logger.info("Saved %s as %s before migrating it", self.path, backup_path)

    def _migrate(self):
        """Rebuild a version 0 table with the current columns and constraint.

        SQLite cannot change a constraint in place, so the rows are copied to a
        new table. The copy is a single transaction: an interrupted migration
        changes nothing.

        Raises:
            sqlite3.Error: When the migration fails.
        """
        old = f"{self.name}_v0"
        with self._conn:  # commits, or rolls back on error
            self._conn.execute("BEGIN IMMEDIATE")
            if self._version() >= SCHEMA_VERSION:
                return  # another process was faster
            exists = self.name in self._tables()
            if exists:
                self._conn.execute(f"ALTER TABLE {self.name} RENAME TO {old}")
            self._create_table()
            if exists:
                self._conn.execute(
                    f"INSERT OR IGNORE INTO {self.name} ({', '.join(self.structure)}) "
                    f"SELECT {self.legacy_columns} FROM {old} ORDER BY rowid"
                )
                self._conn.execute(f"DROP TABLE {old}")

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
    """A table that stores the downloaded tracks.

    Rows from before the source was stored have ``UNKNOWN_SOURCE``. It is also
    the column's default, so that an older streamrip can still use the file.
    """

    name = "downloads"
    structure: ClassVar[dict] = {
        "source": ["text", "default ''"],
        "id": ["text"],
    }
    unique: ClassVar[tuple[str, ...]] = ("source", "id")
    legacy_columns: ClassVar[str] = "'', id"


class Failed(DatabaseBase):
    """A table that stores information about failed downloads."""

    name = "failed_downloads"
    structure: ClassVar[dict] = {
        "source": ["text"],
        "media_type": ["text"],
        "id": ["text"],
    }
    unique: ClassVar[tuple[str, ...]] = ("source", "media_type", "id")
    legacy_columns: ClassVar[str] = "source, media_type, id"


@dataclass(slots=True)
class Database:
    """Thin facade over two :class:`DatabaseInterface` tables.

    Provides the only entry points that the rest of the codebase needs:
    checking whether a track has already been downloaded and recording
    successful or failed attempts.

    Attributes:
        downloads: Backend table that stores source and ID of successfully
            downloaded tracks.
        failed: Backend table that records source, media type, and ID of
            tracks that could not be downloaded.
    """

    downloads: DatabaseInterface
    failed: DatabaseInterface
    # What failed during this run, whether or not a table records it.
    session_failures: set[tuple[str, str, str]] = field(default_factory=set)

    def downloaded(self, source: str, item_id: str) -> bool:
        """Return ``True`` when a track is recorded in the downloads table.

        A row without a source counts for every service, as it did when it was
        written: ignoring it would download a whole library again.

        Args:
            source: Service name (e.g. ``"deezer"``, ``"qobuz"``).
            item_id: Platform-specific track identifier.

        Returns:
            ``True`` if the track was already downloaded in a previous session.
        """
        return any(
            self.downloads.contains(source=s, id=item_id)
            for s in (source, UNKNOWN_SOURCE)
        )

    def set_downloaded(self, source: str, item_id: str):
        """Mark a track as successfully downloaded.

        An earlier failure is cleared, so that ``rip repair`` does not retry a
        track that has succeeded since.

        Args:
            source: Service name (e.g. ``"deezer"``, ``"qobuz"``).
            item_id: Platform-specific track identifier to persist.
        """
        self.downloads.add((source, item_id))
        self.clear_failed(source, "track", item_id)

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
        # First: writing to the table can fail (locked, disk full).
        self.record_error(source, media_type, id)
        self.failed.add((source, media_type, id))

    def record_error(self, source: str, media_type: str, id: str):
        """Count a failure for this run only.

        For what ``rip repair`` cannot retry (a playlist that is gone, an unusable URL) but
        the summary and the exit code must still report. The same item is
        counted once, however many times it is recorded.

        Args:
            source: Service name.
            media_type: Entity type.
            id: Identifier of the failed item.
        """
        self.session_failures.add((source, media_type, str(id)))
