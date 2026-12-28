"""The part of ``rip repair`` that touches the downloads table."""

from .. import db

Identity = tuple[str, str, str]
"""A ``(source, media_type, id)`` triple identifying one repairable item."""


class RepairTransaction:
    """Set aside the downloaded marks that would keep a retry from happening.

    A failed track can also have a stale downloads row. Such a row would make
    resolution skip the retry, so :meth:`begin` removes it temporarily.
    :meth:`finish` restores it only while every failure row depending on it
    still exists. Success therefore does not resurrect a legacy global mark,
    while a repeated failure or an interruption does restore it.

    Attributes:
        database: Facade shared with the :class:`Main` that does the retry.
    """

    def __init__(self, database: db.Database):
        self.database = database
        self._failed_items: list[Identity] = []
        self._marked: list[tuple[Identity, str]] = []
        self._named: set[str] = set()
        self._active = False

    def begin(self, failed_items: list[Identity]) -> None:
        """Start a repair and temporarily remove stale downloaded marks.

        Args:
            failed_items: Snapshot of the failure rows to retry.

        Raises:
            RuntimeError: If this transaction is already active.
        """
        if self._active:
            raise RuntimeError("repair transaction is already active")
        self._failed_items = list(failed_items)
        self._marked = []
        self._active = True

        # Collect every mark before removing any: two services can have the
        # same numeric id and both depend on one legacy UNKNOWN_SOURCE row.
        for source, kind, item_id in self._failed_items:
            if kind != "track":
                continue
            identity = (source, kind, str(item_id))
            for row_source in dict.fromkeys((source, db.UNKNOWN_SOURCE)):
                if self.database.downloads.contains(source=row_source, id=item_id):
                    self._marked.append((identity, row_source))

        removed: set[tuple[str, str]] = set()
        for (_, _, item_id), row_source in self._marked:
            mark = (row_source, str(item_id))
            if mark not in removed:
                self.database.downloads.remove(source=row_source, id=item_id)
                removed.add(mark)
        # Ids that some service has already recorded under its own name.
        self._named = {
            item_id
            for _, item_id in removed
            if self.database.downloads.contains(id=item_id)
        }

    def finish(self) -> int:
        """Restore marks that are still needed and count persistent repairs.

        Returns:
            The number of original failure rows that no longer exist. This is
            measured in the database, so an interrupted run is counted the
            same way as a complete one.
        """
        if not self._active:
            return 0

        marks: dict[tuple[str, str], list[Identity]] = {}
        for identity, row_source in self._marked:
            marks.setdefault((row_source, identity[2]), []).append(identity)
        # A track of an album or playlist being repaired has no failure row of
        # its own: its success shows as a new row. To be read before restoring.
        newly_named = {
            item_id
            for _, item_id in marks
            if item_id not in self._named
            and self.database.downloads.contains(id=item_id)
        }
        for (row_source, item_id), identities in marks.items():
            # A legacy row can be shared by equal ids from several services.
            # Restore it only when every dependent retry still failed: one
            # success makes the global mark skip that successful id elsewhere.
            if row_source == db.UNKNOWN_SOURCE and item_id in newly_named:
                continue
            if all(
                self.database.failed.contains(
                    source=source, media_type=kind, id=failed_id
                )
                for source, kind, failed_id in identities
            ):
                self.database.downloads.add((row_source, item_id))

        repaired = sum(
            not self.database.failed.contains(
                source=source, media_type=kind, id=item_id
            )
            for source, kind, item_id in self._failed_items
        )
        self._active = False
        self._marked = []
        self._failed_items = []
        return repaired
