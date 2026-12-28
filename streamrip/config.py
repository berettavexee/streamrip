"""Classes and functions that manage config state."""

import copy
import functools
import logging
import os
import tempfile
from dataclasses import dataclass, fields
from io import FileIO
from pathlib import Path

import click
from tomlkit.api import dumps, parse
from tomlkit.toml_document import TOMLDocument

logger = logging.getLogger("streamrip")

APP_DIR = click.get_app_dir("streamrip")
# The app directory holds the config (Deezer ARL, Qobuz token, Tidal tokens)
# and the databases: owner-only. chmod as well, since makedirs' mode is
# filtered by the umask and ignored for a directory that exists.
os.makedirs(APP_DIR, mode=0o700, exist_ok=True)
if os.name == "posix":
    os.chmod(APP_DIR, 0o700)
DEFAULT_CONFIG_PATH = os.path.join(APP_DIR, "config.toml")
CURRENT_CONFIG_VERSION = "2.3.0"


class OutdatedConfigError(Exception):
    pass


class NewerConfigError(Exception):
    """The config was written by a more recent version of streamrip."""


def _is_newer_version(version: object, reference: str) -> bool:
    """Compare two dotted config versions.

    Args:
        version: The version read from a config file.
        reference: The version to compare it with.

    Returns:
        True when ``version`` is strictly newer. False when it cannot be read
        as a version: such a file is treated as outdated, and backed up.
    """
    try:
        found = tuple(int(part) for part in str(version).split("."))
    except ValueError:
        return False
    return found > tuple(int(part) for part in reference.split("."))


@dataclass(slots=True)
class QobuzConfig:
    use_auth_token: bool
    email_or_userid: str
    # This is an md5 hash of the plaintext password
    password_or_token: str
    # Do not change
    app_id: str
    quality: int
    # This will download booklet pdfs that are included with some albums
    download_booklets: bool
    # Do not change
    secrets: list[str]


@dataclass(slots=True)
class TidalConfig:
    # Do not change any of the fields below
    user_id: str
    country_code: str
    access_token: str
    refresh_token: str
    # Tokens last 1 week after refresh. This is the Unix timestamp of the expiration
    # time. If you haven't used streamrip in more than a week, you may have to log
    # in again using `rip config --tidal`
    token_expiry: str
    # 0: 256kbps AAC, 1: 320kbps AAC, 2: 16/44.1 "HiFi" FLAC, 3: 24/44.1 "MQA" FLAC
    quality: int
    # This will download videos included in Video Albums.
    download_videos: bool
    # Set to false to skip lyrics fetching (avoids Tidal API rate limiting)
    fetch_lyrics: bool


@dataclass(slots=True)
class DeezerConfig:
    # An authentication cookie that allows streamrip to use your Deezer account
    # See https://github.com/nathom/streamrip/wiki/Finding-Your-Deezer-ARL-Cookie
    # for instructions on how to find this
    arl: str
    # 0, 1, or 2
    # This only applies to paid Deezer subscriptions.
    quality: int
    # If the target quality is not available, fallback to best quality available
    lower_quality_if_not_available: bool
    # Set to false to skip lyrics fetching
    fetch_lyrics: bool


@dataclass(slots=True)
class DatabaseConfig:
    downloads_enabled: bool
    downloads_path: str
    failed_downloads_enabled: bool
    failed_downloads_path: str


@dataclass(slots=True)
class ConversionConfig:
    enabled: bool
    # FLAC, ALAC, AIFF, OPUS, MP3, VORBIS, or AAC
    codec: str
    # In Hz. Tracks are downsampled if their sampling rate is greater than this.
    # Value of 48000 is recommended to maximize quality and minimize space
    sampling_rate: int
    # Only 16 and 24 are available. It is only applied when the bit depth is higher
    # than this value.
    bit_depth: int
    # Target bitrate in kbps for lossy codecs; 0 keeps the codec's own default
    lossy_bitrate: int


@dataclass(slots=True)
class QobuzDiscographyFilterConfig:
    # Remove Collectors Editions, live recordings, etc.
    extras: bool
    # Picks the highest quality out of albums with identical titles.
    repeats: bool
    # Remove EPs and Singles
    non_albums: bool
    # Remove albums whose artist is not the one requested
    features: bool
    # Skip non studio albums
    non_studio_albums: bool
    # Only download remastered albums
    non_remaster: bool


@dataclass(slots=True)
class ArtworkConfig:
    # Write the image to the audio file
    embed: bool
    # The size of the artwork to embed. Options: thumbnail, small, large, original.
    # "original" images can be up to 30MB, and may fail embedding.
    # Using "large" is recommended.
    embed_size: str
    # Maximum width/height of embedded artwork in pixels. The template defaults
    # to 600; larger images keep their proportions and -1 leaves them untouched.
    embed_max_width: int
    # Save the cover image at the highest quality as a seperate jpg file
    save_artwork: bool
    # Maximum width/height of saved artwork. The template defaults to 600; -1
    # leaves the original dimensions untouched.
    saved_max_width: int


@dataclass(slots=True)
class MetadataConfig:
    # Sets the value of the 'ALBUM' field in the metadata to the playlist's name.
    # This is useful if your music library software organizes tracks based on album name.
    set_playlist_to_album: bool
    # If part of a playlist, sets the `tracknumber` field in the metadata to the track's
    # position in the playlist instead of its position in its album
    renumber_playlist_tracks: bool
    # The following metadata tags won't be applied
    # See https://github.com/nathom/streamrip/wiki/Metadata-Tag-Names for more info
    exclude: list[str]


@dataclass(slots=True)
class FilepathsConfig:
    # Create folders for single tracks within the downloads directory using the folder_format
    # template
    add_singles_to_folder: bool
    # Available keys: "albumartist", "title", "year", "bit_depth", "sampling_rate",
    # "container", "id", and "albumcomposer"
    folder_format: str
    # Available keys: "tracknumber", "artist", "albumartist", "composer", "title",
    # and "albumcomposer"
    track_format: str
    # Only allow printable ASCII characters in filenames.
    restrict_characters: bool
    # Truncate the filename if it is greater than 120 characters
    # Setting this to false may cause downloads to fail on some systems
    truncate_to: int


@dataclass(slots=True)
class DownloadsConfig:
    # Folder where tracks are downloaded to
    folder: str
    # Put Qobuz albums in a 'Qobuz' folder, Tidal albums in 'Tidal' etc.
    source_subdirectories: bool
    # Put tracks in an album with 2 or more discs into a subfolder named `Disc N`
    disc_subdirectories: bool
    # Download (and convert) tracks all at once, instead of sequentially.
    # If you are converting the tracks, or have fast internet, this will
    # substantially improve processing speed.
    concurrency: bool
    # The maximum number of tracks to download at once
    # If you have very fast internet, you will benefit from a higher value,
    # A value that is too high for your bandwidth may cause slowdowns
    max_connections: int
    requests_per_minute: int
    # Verify SSL certificates for API connections
    # Set to false if you encounter SSL certificate verification errors (not recommended)
    verify_ssl: bool


@dataclass(slots=True)
class CsvConfig:
    # The source on which to search for the tracks.
    source: str
    # If no results were found with the primary source, the item is searched for
    # on this one.
    fallback_source: str
    # Minimum similarity score (0-1) to accept a search result as a match.
    # Candidates below this threshold are rejected and logged as warnings.
    # Raise to reduce false positives; lower if too many tracks are skipped.
    min_score: float = 0.85


@dataclass(slots=True)
class CliConfig:
    # Print "Downloading {Album name}" etc. to screen
    text_output: bool
    # Show resolve, download progress bars
    progress_bars: bool
    # The maximum number of search results to show in the interactive menu
    max_search_results: int
    # Resolve and match tracks but skip the actual download (for debugging)
    dry_run: bool = False
    # Stop after this many tracks when resolving a playlist, a user's loved
    # tracks, or an artist's top tracks. 0 means no limit. Set from
    # --max-tracks; like dry_run it is a per-invocation switch and is not
    # persisted to config.toml.
    max_tracks: int = 0


@dataclass(slots=True)
class MiscConfig:
    version: str
    check_for_updates: bool


HOME = Path.home()
DEFAULT_DOWNLOADS_FOLDER = os.path.join(HOME, "StreamripDownloads")
DEFAULT_DOWNLOADS_DB_PATH = os.path.join(APP_DIR, "downloads.db")
DEFAULT_FAILED_DOWNLOADS_DB_PATH = os.path.join(APP_DIR, "failed_downloads.db")
BLANK_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.toml")
assert os.path.isfile(BLANK_CONFIG_PATH), "Template config not found"


@dataclass(slots=True)
class ConfigData:
    toml: TOMLDocument
    downloads: DownloadsConfig

    qobuz: QobuzConfig
    tidal: TidalConfig
    deezer: DeezerConfig
    csv: CsvConfig

    filepaths: FilepathsConfig
    artwork: ArtworkConfig
    metadata: MetadataConfig
    qobuz_filters: QobuzDiscographyFilterConfig

    cli: CliConfig
    database: DatabaseConfig
    conversion: ConversionConfig

    misc: MiscConfig

    _modified: bool = False

    @classmethod
    def from_toml(cls, toml_str: str):
        # TODO: handle the mistake where Windows people forget to escape backslash
        toml = parse(toml_str)
        if (v := toml["misc"]["version"]) != CURRENT_CONFIG_VERSION:  # type: ignore
            if _is_newer_version(v, CURRENT_CONFIG_VERSION):
                raise NewerConfigError(
                    f"This config is in version {v}, but this streamrip only "
                    f"knows version {CURRENT_CONFIG_VERSION}. Update streamrip, "
                    "or use another file with --config-path."
                )
            raise OutdatedConfigError(
                f"Need to update config from {v} to {CURRENT_CONFIG_VERSION}",
            )

        downloads = DownloadsConfig(**toml["downloads"])  # type: ignore
        qobuz = QobuzConfig(**toml["qobuz"])  # type: ignore
        tidal = TidalConfig(**toml["tidal"])  # type: ignore
        deezer = DeezerConfig(**toml["deezer"])  # type: ignore
        csv = CsvConfig(**toml["csv"])  # type: ignore
        artwork = ArtworkConfig(**toml["artwork"])  # type: ignore
        filepaths = FilepathsConfig(**toml["filepaths"])  # type: ignore
        metadata = MetadataConfig(**toml["metadata"])  # type: ignore
        qobuz_filters = QobuzDiscographyFilterConfig(**toml["qobuz_filters"])  # type: ignore
        cli = CliConfig(**toml["cli"])  # type: ignore
        database = DatabaseConfig(**toml["database"])  # type: ignore
        conversion = ConversionConfig(**toml["conversion"])  # type: ignore
        misc = MiscConfig(**toml["misc"])  # type: ignore

        return cls(
            toml=toml,
            downloads=downloads,
            qobuz=qobuz,
            tidal=tidal,
            deezer=deezer,
            csv=csv,
            artwork=artwork,
            filepaths=filepaths,
            metadata=metadata,
            qobuz_filters=qobuz_filters,
            cli=cli,
            database=database,
            conversion=conversion,
            misc=misc,
        )

    @classmethod
    def defaults(cls):
        with open(BLANK_CONFIG_PATH) as f:
            return cls.from_toml(f.read())

    def set_modified(self):
        self._modified = True

    @property
    def modified(self):
        return self._modified

    def update_toml(self):
        update_toml_section_from_config(self.toml["downloads"], self.downloads)
        update_toml_section_from_config(self.toml["qobuz"], self.qobuz)
        update_toml_section_from_config(self.toml["tidal"], self.tidal)
        update_toml_section_from_config(self.toml["deezer"], self.deezer)
        update_toml_section_from_config(self.toml["csv"], self.csv)
        update_toml_section_from_config(self.toml["artwork"], self.artwork)
        update_toml_section_from_config(self.toml["filepaths"], self.filepaths)
        update_toml_section_from_config(self.toml["metadata"], self.metadata)
        update_toml_section_from_config(self.toml["qobuz_filters"], self.qobuz_filters)
        update_toml_section_from_config(self.toml["cli"], self.cli)
        # These are per-invocation CLI switches, not user preferences. A login
        # that refreshes credentials must not persist a dry-run or track limit.
        for key in ("dry_run", "max_tracks"):
            if key in self.toml["cli"]:
                del self.toml["cli"][key]
        update_toml_section_from_config(self.toml["database"], self.database)
        update_toml_section_from_config(self.toml["conversion"], self.conversion)

    def get_source(
        self,
        source: str,
    ) -> QobuzConfig | DeezerConfig | TidalConfig:
        d = {
            "qobuz": self.qobuz,
            "deezer": self.deezer,
            "tidal": self.tidal,
        }
        res = d.get(source)
        if res is None:
            raise Exception(f"Invalid source {source}")
        return res  # type: ignore[return-value]


def update_toml_section_from_config(toml_section, config):
    for field in fields(config):
        toml_section[field.name] = getattr(config, field.name)


class Config:
    def __init__(self, path: str, /):
        self.path = path

        with open(path) as toml_file:
            # User configs carry credentials; tighten one created before this
            # rule (it used to be 0644 or 0664). The packaged template is
            # shared and holds none.
            if _is_user_config(path):
                os.fchmod(toml_file.fileno(), 0o600)
            self.file: ConfigData = ConfigData.from_toml(toml_file.read())

        self.session: ConfigData = copy.deepcopy(self.file)

    def save_file(self):
        if not self.file.modified:
            return

        self.file.update_toml()
        _write_config(self.path, self.file.toml)

    @staticmethod
    def _update_file(old_path: str, new_path: str) -> str | None:
        """Migrate a config file to the version of a template.

        The values of the keys they share are kept; the others take the
        template's defaults. The old file is backed up first.

        Args:
            old_path: The config to migrate, rewritten in place.
            new_path: The template to migrate it to.

        Returns:
            The path of the backup, or ``None`` when it could not be written.

        Raises:
            NewerConfigError: When the config is newer than the template. It is
                left untouched.
        """
        with open(new_path) as new_conf:
            new_toml = parse(new_conf.read())

        toml_set_user_defaults(new_toml)

        with open(old_path) as old_conf:
            old_contents = old_conf.read()
        old_toml = parse(old_contents)

        old_version = _nested_get(old_toml, "misc", "version")
        new_version = str(new_toml["misc"]["version"])  # type: ignore[index]
        if _is_newer_version(old_version, new_version):
            raise NewerConfigError(
                f"Not migrating a config from {old_version} back to {new_version}"
            )

        backup = _backup_config(old_path, old_contents, old_version)
        update_config(old_toml, new_toml)  # type: ignore[arg-type]

        _write_config(old_path, new_toml)
        return backup

    @classmethod
    def update_file(cls, path: str) -> str | None:
        """Migrate a config file to the current version.

        Args:
            path: The config to migrate.

        Returns:
            The path of the backup, or ``None`` when it could not be written.

        Raises:
            NewerConfigError: When the config is newer than this version.
        """
        return cls._update_file(path, BLANK_CONFIG_PATH)

    @classmethod
    def defaults(cls):
        return cls(BLANK_CONFIG_PATH)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.save_file()


def _is_user_config(path: str) -> bool:
    """Tell whether ``path`` is a user's config rather than the packaged template.

    Args:
        path: A config file path.

    Returns:
        True on POSIX for anything but ``BLANK_CONFIG_PATH`` -- the only files
        whose permissions are worth tightening.
    """
    return os.name == "posix" and not (
        os.path.exists(path) and os.path.samefile(path, BLANK_CONFIG_PATH)
    )


def _backup_config(path: str, contents: str, version: object) -> str | None:
    """Save a config's contents next to it before a migration.

    Args:
        path: The config file about to be migrated.
        contents: Its current contents.
        version: Its version, which goes into the backup's name.

    Returns:
        The path of the backup (owner-only, like the config: it holds the same
        credentials), or ``None`` when it could not be written. That does not
        stop the migration, or a config in a read-only folder would be unusable.
    """
    label = "".join(c if c.isalnum() or c in ".-" else "_" for c in str(version))
    backup = f"{path}.v{label}.bak"
    try:
        # An earlier backup is only replaced by a complete one.
        temporary = _write_private_copy(contents, os.path.dirname(backup) or ".")
        try:
            os.replace(temporary, backup)
        except OSError:
            os.unlink(temporary)
            raise
    except OSError as e:
        logger.warning("Could not back up the config to %s: %s", backup, e)
        return None
    return backup


def _write_private_copy(contents: str, folder: str | None = None) -> str:
    """Write a config's contents to a new file, readable by its owner only.

    Args:
        contents: What to write.
        folder: Where to create the file; the system's temporary folder if
            ``None``.

    Returns:
        The path of the new file, safely on disk.

    Raises:
        OSError: When it cannot be written. Nothing is left behind.
    """
    fd, path = tempfile.mkstemp(prefix=".streamrip-config-", dir=folder)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        os.unlink(path)
        raise
    return path


def _write_config(path: str, toml: TOMLDocument) -> None:
    """Write a config file atomically, readable by its owner only.

    The new contents go to a temporary file (mode 0600) that then replaces the
    config, so an interrupted or failed write leaves the old one intact. When
    the file cannot be replaced -- a folder that is not writable, a single file
    mounted into a container -- it is rewritten in place instead.

    Args:
        path: The config file to write. A symlink is kept; its target is written.
        toml: The document to serialize into it.
    """
    contents = dumps(toml)
    target = os.path.realpath(path)
    if os.path.exists(target) and os.path.samefile(target, BLANK_CONFIG_PATH):
        # The packaged template is shared: replacing it would make it private.
        _write_config_in_place(target, contents)
        return
    try:
        temporary = _write_private_copy(contents, os.path.dirname(target))
    except PermissionError:
        _write_config_in_place(target, contents)
        return

    try:
        os.replace(temporary, target)
    except OSError:
        _write_config_in_place(target, contents)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_config_in_place(path: str, contents: str) -> None:
    """Rewrite a config file that cannot be replaced.

    An existing file is chmodded before it is truncated, so its old contents
    are not exposed in between. When the write fails or is interrupted, the old
    contents are put back; if that fails too, they are saved in the temporary
    folder and the error log says where.

    Args:
        path: The config file to rewrite.
        contents: Its new contents.

    Raises:
        OSError: When the file cannot be written.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "rb+", buffering=0) as f:
        if _is_user_config(path):
            os.fchmod(f.fileno(), 0o600)
        old = f.read()
        try:
            _overwrite(f, contents.encode("utf-8"))
        except BaseException:
            try:
                _overwrite(f, old)
            except OSError:
                _rescue(path, old)
            raise


def _rescue(path: str, contents: bytes) -> None:
    """Save the contents of a config file that could not be restored.

    Args:
        path: The damaged config file.
        contents: What it held before.
    """
    try:
        copy = _write_private_copy(contents.decode("utf-8", "replace"))
    except (OSError, ValueError) as e:
        logger.critical("%s is damaged and could not be saved elsewhere: %s", path, e)
    else:
        logger.critical("%s is damaged. Its previous contents are in %s", path, copy)


def _overwrite(file: FileIO, data: bytes) -> None:
    """Replace the contents of an open, unbuffered file.

    It is only shortened at the end. Emptying it first would give its space
    back, which a disk that has just filled up may not have any more.

    Args:
        file: The file, open for reading and writing.
        data: Its new contents.

    Raises:
        OSError: When the data cannot be written in full.
    """
    file.seek(0)
    view = memoryview(data)
    while view:
        view = view[file.write(view) :]
    file.truncate()
    os.fsync(file.fileno())


def set_user_defaults(path: str, /):
    """Create the config at the path from the template, with user defaults.

    Args:
        path: Where to write the new config (owner-only, see _write_config).
    """
    with open(BLANK_CONFIG_PATH) as f:
        toml = parse(f.read())

    toml_set_user_defaults(toml)

    _write_config(path, toml)


def toml_set_user_defaults(toml: TOMLDocument):
    toml["downloads"]["folder"] = DEFAULT_DOWNLOADS_FOLDER  # type: ignore
    toml["database"]["downloads_path"] = DEFAULT_DOWNLOADS_DB_PATH  # type: ignore
    toml["database"]["failed_downloads_path"] = DEFAULT_FAILED_DOWNLOADS_DB_PATH  # type: ignore


def _get_dict_keys_r(d: dict) -> set[tuple]:
    """Get all possible key combinations in nested dicts.

    See tests/test_config.py for example.
    """
    keys = d.keys()
    ret: set[tuple] = set()
    for cur in keys:
        val = d[cur]
        if isinstance(val, dict):
            ret.update((cur, *remaining) for remaining in _get_dict_keys_r(val))
        else:
            ret.add((cur,))
    return ret


def _nested_get(dictionary, *keys, default=None):
    return functools.reduce(
        lambda d, key: d.get(key, default) if isinstance(d, dict) else default,
        keys,
        dictionary,
    )


def _nested_set(dictionary, *keys, val):
    """Nested set. Throws exception if keys are invalid."""
    assert len(keys) > 0
    final = functools.reduce(lambda d, key: d.get(key), keys[:-1], dictionary)
    final[keys[-1]] = val


# Sections that changed name: a user's settings follow.
_RENAMED_SECTIONS = {"lastfm": "csv"}
_REMOVED_SOURCES = {"soundcloud"}


def _without_removed_sources(section: dict) -> dict:
    """Drop the services that no longer exist from old ``[csv]`` settings.

    Args:
        section: The section of the old config, left unchanged.

    Returns:
        A copy without them. The fallback takes the place of a removed main
        source; a key left out gets the template's default.
    """
    section = dict(section)
    if section.get("fallback_source") in _REMOVED_SOURCES:
        section["fallback_source"] = ""
    if section.get("source") in _REMOVED_SOURCES:
        logger.warning(
            "%s is no longer supported: check the source set in [csv]",
            section.pop("source"),
        )
        if fallback := section.pop("fallback_source", ""):
            section["source"] = fallback
    return section


def update_config(old_with_data: dict, new_without_data: dict):
    """Used to update config when a new config version is detected.

    All data associated with keys that are shared between the old and
    new configs are copied from old to new. The remaining keep their default value.

    Assumes that new_without_data contains default config values of the
    latest version. A section of ``_RENAMED_SECTIONS`` is read under its new
    name, and ``[csv]`` does not keep a service that was removed.
    """
    old_with_data = {
        _RENAMED_SECTIONS.get(name, name): section
        for name, section in old_with_data.items()
    }
    if "csv" in old_with_data:
        old_with_data["csv"] = _without_removed_sources(old_with_data["csv"])
    old_keys = _get_dict_keys_r(old_with_data)
    new_keys = _get_dict_keys_r(new_without_data)
    common = old_keys.intersection(new_keys)
    common.discard(("misc", "version"))

    for k in common:
        old_val = _nested_get(old_with_data, *k)
        _nested_set(new_without_data, *k, val=old_val)
