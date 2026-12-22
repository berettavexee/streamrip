from string import printable

from pathvalidate import sanitize_filename, sanitize_filepath  # type: ignore

ALLOWED_CHARS = set(printable)

# Longest file name the usual filesystems accept, in bytes.
MAX_NAME_BYTES = 255
WINDOWS_PATH_LIMIT = 250  # 260, less a margin


# TODO: remove this when new pathvalidate release arrives with https://github.com/thombashi/pathvalidate/pull/48
def truncate_str(text: str, max_bytes: int = MAX_NAME_BYTES) -> str:
    """Truncate a string to at most ``max_bytes`` bytes when encoded as UTF-8.

    Splits on a byte boundary and decodes with ``errors="ignore"`` so that
    incomplete multi-byte sequences at the cut point are silently dropped;
    the result is always valid UTF-8 and ≤ ``max_bytes`` when re-encoded.

    Args:
        text: The string to truncate.
        max_bytes: The limit. Lower it to leave room for a suffix.

    Returns:
        The original string if it already fits, otherwise a truncated version.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    # Cut at the limit and decode back. errors="ignore" silently drops any
    # incomplete multi-byte sequence that straddles the boundary (e.g. a CJK
    # character whose lead byte is the last one kept). The result is always
    # valid UTF-8 and within the limit when re-encoded.
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def clean_filename(fn: str, restrict: bool = False) -> str:
    """Sanitize a string for use as a single file-name component.

    Replaces ``/`` with ``-`` so path separators become dashes rather than
    being treated as directory separators, then strips characters illegal in
    file names on Windows / macOS / Linux, and finally truncates to 255 UTF-8
    bytes. The special names ``.`` and ``..`` become ``_`` and ``__``: used as a
    folder name, a playlist called ".." would write outside the download folder.

    Args:
        fn: The raw filename string (e.g. a track title).
        restrict: When ``True``, additionally restrict to ASCII printable
            characters, removing accented letters and non-Latin scripts.

    Returns:
        A sanitized filename safe to use as a path component.
    """
    fn = fn.replace("/", "-")
    path = truncate_str(str(sanitize_filename(fn)))
    if restrict:
        path = "".join(c for c in path if c in ALLOWED_CHARS)
    if path in (".", ".."):
        path = "_" * len(path)

    return path


def clean_filepath(fn: str, restrict: bool = False) -> str:
    """Sanitize a string for use as a multi-component file path.

    Unlike :func:`clean_filename`, directory separators in *fn* are preserved
    so ``"Artist/Album"`` stays ``"Artist/Album"``; only characters illegal in
    path names are removed. Each component is truncated to 255 UTF-8 bytes.

    Args:
        fn: The raw file path string, possibly containing ``/`` separators
            (e.g. ``"Artist Name/Album Title"``).
        restrict: When ``True``, additionally restrict to ASCII printable
            characters.

    Returns:
        A sanitized path string safe to use as a relative file path.
    """
    parts = [truncate_str(part) for part in fn.split("/")]
    if sum(len(part) + 1 for part in parts) < WINDOWS_PATH_LIMIT:
        path = str(sanitize_filepath("/".join(parts)))
    else:
        # pathvalidate raises on a whole path longer than the Windows limit,
        # which two long names reach. Each folder is fine on its own.
        path = "/".join(
            str(sanitize_filepath(part)) for part in parts if part not in (".", "..")
        )
    if restrict:
        path = "".join(c for c in path if c in ALLOWED_CHARS)

    return path
