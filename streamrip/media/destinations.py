"""Session-local ownership and locking for download destinations."""

import asyncio
import hashlib
import os
from weakref import WeakValueDictionary

from ..filepath_utils import MAX_NAME_BYTES, clean_filename, truncate_str

# Room kept for temporary suffixes such as ``.flac.part.encrypted.meta``.
SUFFIX_BYTES = 32

Identity = tuple[str, str]


class DestinationAllocator:
    """Allocate output names and locks within one download session.

    Ownership and locks are deliberately instance-local. Two `Main` instances
    in one process therefore cannot affect each other's filenames, while all
    media resolved by the same `Main` share the same allocator.
    """

    def __init__(self) -> None:
        self._owners: dict[str, Identity] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @staticmethod
    def key(path: str) -> str:
        """Return the canonical, extension-independent key for *path*.

        Args:
            path: Destination before or after a quality/container change.

        Returns:
            A normalized absolute stem. `realpath` also resolves existing
            symlinked parents and `normcase` handles case-insensitive systems.
        """
        stem = os.path.splitext(path)[0]
        return os.path.normcase(os.path.realpath(os.path.abspath(stem)))

    def lock(self, path: str) -> asyncio.Lock:
        """Return the lock shared by every extension of one destination.

        Args:
            path: Destination whose canonical stem identifies the lock.

        Returns:
            The session-local lock for this stem. The weak dictionary lets the
            lock disappear after its last user.
        """
        key = self.key(path)
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    def claim(self, path: str, owner: Identity) -> bool:
        """Try to reserve *path* for *owner*.

        Args:
            path: Candidate destination, with any extension.
            owner: `(source, id)` of the track requesting the destination.

        Returns:
            `True` when the path is free or already belongs to the same owner,
            and `False` when another track owns it.
        """
        return self._owners.setdefault(self.key(path), owner) == owner

    @staticmethod
    def collision_suffix(owner: Identity, attempt: int) -> str:
        """Build a bounded suffix for collision *attempt* (starting at 1).

        Long ids include a digest so two ids with the same prefix cannot
        repeatedly produce the same name. The attempt marker is placed first
        and therefore survives truncation.

        Args:
            owner: `(source, id)` of the track requesting another name.
            attempt: Collision number, starting at 1.

        Returns:
            A suffix that leaves `SUFFIX_BYTES` for temporary extensions.
        """
        marker = "" if attempt == 1 else f"~{attempt} "
        # Reserve the opening " [" and closing "]"; truncating the closing
        # bracket would make long ids produce a malformed suffix.
        budget = MAX_NAME_BYTES - SUFFIX_BYTES - 3 - len(marker.encode())
        label = clean_filename(str(owner[1]))
        if len(label.encode()) > budget:
            digest = hashlib.sha256(str(owner[1]).encode()).hexdigest()[:12]
            label = f"{digest}-{truncate_str(label, max(0, budget - 13))}"
        suffix = f" [{marker}{label}]"
        return truncate_str(suffix, MAX_NAME_BYTES - SUFFIX_BYTES)

    def close(self) -> None:
        """Release all ownership and lock state at the end of a session."""
        self._owners.clear()
        self._locks.clear()
