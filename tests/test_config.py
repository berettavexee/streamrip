import os
import shutil
import stat
from pathlib import Path

import pytest
import tomlkit

from streamrip.config import (
    BLANK_CONFIG_PATH,
    ArtworkConfig,
    CliConfig,
    Config,
    ConfigData,
    ConversionConfig,
    CsvConfig,
    DatabaseConfig,
    DeezerConfig,
    DownloadsConfig,
    FilepathsConfig,
    MetadataConfig,
    MiscConfig,
    QobuzConfig,
    QobuzDiscographyFilterConfig,
    TidalConfig,
    _get_dict_keys_r,
    _nested_set,
    set_user_defaults,
    update_config,
)

SAMPLE_CONFIG = "tests/test_config.toml"
OLD_CONFIG = "tests/test_config_old.toml"


# Define a fixture to create a sample ConfigData instance for testing
@pytest.fixture()
def sample_config_data() -> ConfigData:
    # Create a sample ConfigData instance here
    # You can customize this to your specific needs for testing
    with open(SAMPLE_CONFIG) as f:
        config_data = ConfigData.from_toml(f.read())
    return config_data


# Define a fixture to create a sample Config instance for testing
@pytest.fixture()
def sample_config() -> Config:
    # Create a sample Config instance here
    # You can customize this to your specific needs for testing
    config = Config(SAMPLE_CONFIG)
    return config


def test_get_keys_r():
    d = {
        "key1": {
            "key2": {
                "key3": 1,
                "key4": 1,
            },
            "key6": [1, 2],
            5: 1,
        }
    }
    res = _get_dict_keys_r(d)
    print(res)
    assert res == {
        ("key1", "key2", "key3"),
        ("key1", "key2", "key4"),
        ("key1", "key6"),
        ("key1", 5),
    }


def test_safe_set():
    d = {
        "key1": {
            "key2": {
                "key3": 1,
                "key4": 1,
            },
            "key6": [1, 2],
            5: 1,
        }
    }
    _nested_set(d, "key1", "key2", "key3", val=5)
    assert d == {
        "key1": {
            "key2": {
                "key3": 5,
                "key4": 1,
            },
            "key6": [1, 2],
            5: 1,
        }
    }


def test_config_update():
    old = {
        "downloads": {"folder": "some_path", "use_service": True},
        "qobuz": {"email": "asdf@gmail.com", "password": "test"},
        "legacy_conf": {"something": 1, "other": 2},
    }
    new = {
        "downloads": {"folder": "", "use_service": False, "keep_artwork": True},
        "qobuz": {"email": "", "password": ""},
        "tidal": {"email": "", "password": ""},
    }
    update_config(old, new)
    assert new == {
        "downloads": {"folder": "some_path", "use_service": True, "keep_artwork": True},
        "qobuz": {"email": "asdf@gmail.com", "password": "test"},
        "tidal": {"email": "", "password": ""},
    }


def test_the_lastfm_section_becomes_the_csv_one(tmp_path):
    """Its matching settings still apply to `rip csv`; the API key is gone."""
    path = tmp_path / "config.toml"
    old = tomlkit.parse(Path(SAMPLE_CONFIG).read_text(encoding="utf-8"))
    old["misc"]["version"] = "2.2.1"  # type: ignore[index]
    del old["csv"]
    old["lastfm"] = {
        "source": "deezer",
        "fallback_source": "tidal",
        "api_key": "k",
        "max_tracks": 12,
        "min_score": 0.7,
    }
    path.write_text(tomlkit.dumps(old), encoding="utf-8")

    Config.update_file(str(path))

    csv = Config(str(path)).session.csv
    assert csv == CsvConfig(source="deezer", fallback_source="tidal", min_score=0.7)
    assert "lastfm" not in tomlkit.parse(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("section", "source", "fallback", "expected"),
    [
        ("lastfm", "soundcloud", "", ("qobuz", "")),
        ("lastfm", "soundcloud", "deezer", ("deezer", "")),
        ("lastfm", "soundcloud", "soundcloud", ("qobuz", "")),
        ("lastfm", "tidal", "soundcloud", ("tidal", "")),
        ("csv", "soundcloud", "deezer", ("deezer", "")),
    ],
)
def test_a_removed_service_is_not_kept_as_a_source(section, source, fallback, expected):
    """`rip csv` would refuse to start with it, even as a mere fallback."""
    new = {"csv": {"source": "qobuz", "fallback_source": "", "min_score": 0.85}}
    old = {section: {"source": source, "fallback_source": fallback, "min_score": 0.7}}

    update_config(old, new)

    csv = new["csv"]
    assert (csv["source"], csv["fallback_source"]) == expected
    assert csv["min_score"] == pytest.approx(0.7)
    assert old[section]["source"] == source


def test_config_throws_outdated():
    with pytest.raises(Exception, match="update"):
        _ = Config(OLD_CONFIG)


def test_config_file_update(tmp_path):
    tmp_conf = str(tmp_path / "config.toml")
    shutil.copy("tests/test_config_old.toml", tmp_conf)
    Config._update_file(tmp_conf, SAMPLE_CONFIG)

    with open(tmp_conf) as f:
        s = f.read()
        toml = tomlkit.parse(s)  # type: ignore

    assert toml["downloads"]["folder"] == "old_value"  # type: ignore
    assert toml["downloads"]["source_subdirectories"] is True  # type: ignore
    assert toml["downloads"]["concurrency"] is True  # type: ignore
    assert toml["downloads"]["max_connections"] == 6  # type: ignore
    assert toml["downloads"]["requests_per_minute"] == 60  # type: ignore
    assert toml["cli"]["text_output"] is True  # type: ignore
    assert toml["cli"]["progress_bars"] is True  # type: ignore
    assert toml["cli"]["max_search_results"] == 100  # type: ignore
    assert toml["misc"]["version"] == "2.3.0"  # type: ignore
    assert "soundcloud" not in toml  # no longer supported


def test_sample_config_data_properties(sample_config_data):
    # Test the properties of ConfigData
    assert sample_config_data.modified is False  # Ensure initial state is not modified


def test_sample_config_data_modification(sample_config_data):
    # Test modifying ConfigData and checking modified property
    sample_config_data.set_modified()
    assert sample_config_data._modified is True


def test_sample_config_data_fields(sample_config_data):
    test_config = ConfigData(
        toml=None,  # type: ignore
        downloads=DownloadsConfig(
            folder="test_folder",
            source_subdirectories=False,
            disc_subdirectories=True,
            concurrency=True,
            max_connections=6,
            requests_per_minute=60,
            verify_ssl=True,
        ),
        qobuz=QobuzConfig(
            use_auth_token=False,
            email_or_userid="test@gmail.com",
            password_or_token="test_pwd",
            app_id="12345",
            quality=3,
            download_booklets=True,
            secrets=["secret1", "secret2"],
        ),
        tidal=TidalConfig(
            user_id="userid",
            country_code="countrycode",
            access_token="accesstoken",
            refresh_token="refreshtoken",
            token_expiry="tokenexpiry",
            quality=3,
            download_videos=True,
            fetch_lyrics=True,
        ),
        deezer=DeezerConfig(
            arl="testarl",
            quality=2,
            lower_quality_if_not_available=True,
            fetch_lyrics=True,
        ),
        csv=CsvConfig(source="qobuz", fallback_source=""),
        filepaths=FilepathsConfig(
            add_singles_to_folder=False,
            folder_format="{albumartist} - {title} ({year}) [{container}] [{bit_depth}B-{sampling_rate}kHz]",
            track_format="{tracknumber}. {artist} - {title}{explicit}",
            restrict_characters=False,
            truncate_to=120,
        ),
        artwork=ArtworkConfig(
            embed=True,
            embed_size="large",
            embed_max_width=600,
            save_artwork=True,
            saved_max_width=600,
        ),
        metadata=MetadataConfig(
            set_playlist_to_album=True,
            renumber_playlist_tracks=True,
            exclude=[],
        ),
        qobuz_filters=QobuzDiscographyFilterConfig(
            extras=False,
            repeats=False,
            non_albums=False,
            features=False,
            non_studio_albums=False,
            non_remaster=False,
        ),
        cli=CliConfig(
            text_output=False,
            progress_bars=False,
            max_search_results=100,
        ),
        database=DatabaseConfig(
            downloads_enabled=True,
            downloads_path="downloadspath",
            failed_downloads_enabled=True,
            failed_downloads_path="faileddownloadspath",
        ),
        conversion=ConversionConfig(
            enabled=False,
            codec="ALAC",
            sampling_rate=48000,
            bit_depth=24,
            lossy_bitrate=320,
        ),
        misc=MiscConfig(version="2.0", check_for_updates=True),
        _modified=False,
    )
    assert sample_config_data.downloads == test_config.downloads
    assert sample_config_data.qobuz == test_config.qobuz
    assert sample_config_data.tidal == test_config.tidal
    assert sample_config_data.deezer == test_config.deezer
    assert sample_config_data.csv == test_config.csv
    assert sample_config_data.artwork == test_config.artwork
    assert sample_config_data.filepaths == test_config.filepaths
    assert sample_config_data.metadata == test_config.metadata
    assert sample_config_data.qobuz_filters == test_config.qobuz_filters
    assert sample_config_data.database == test_config.database
    assert sample_config_data.conversion == test_config.conversion


def test_config_update_on_save():
    tmp_config_path = "tests/config2.toml"
    shutil.copy(SAMPLE_CONFIG, tmp_config_path)
    conf = Config(tmp_config_path)
    conf.file.downloads.folder = "new_folder"
    conf.file.set_modified()
    conf.save_file()
    conf2 = Config(tmp_config_path)
    os.remove(tmp_config_path)

    assert conf2.session.downloads.folder == "new_folder"


def test_config_dont_update_without_set_modified():
    tmp_config_path = "tests/config2.toml"
    shutil.copy(SAMPLE_CONFIG, tmp_config_path)
    conf = Config(tmp_config_path)
    conf.file.downloads.folder = "new_folder"
    del conf
    conf2 = Config(tmp_config_path)
    os.remove(tmp_config_path)

    assert conf2.session.downloads.folder == "test_folder"


# Other tests for the Config class can be added as needed

if __name__ == "__main__":
    pytest.main()


def test_default_lossy_bitrate_keeps_codec_defaults():
    """A fresh config converts at each codec's own default, not one shared rate."""
    assert Config.defaults().session.conversion.lossy_bitrate == 0


def test_default_artwork_max_width_is_600():
    artwork = Config.defaults().session.artwork
    assert artwork.embed_max_width == 600
    assert artwork.saved_max_width == 600


def test_per_invocation_cli_switches_are_not_serialized():
    data = ConfigData.defaults()
    data.cli.dry_run = True
    data.cli.max_tracks = 42

    data.update_toml()

    assert "dry_run" not in data.toml["cli"]
    assert "max_tracks" not in data.toml["cli"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
class TestConfigPermissions:
    """The config holds the Deezer ARL, the Qobuz token and the Tidal tokens."""

    def test_loading_tightens_an_old_world_readable_config(self, tmp_path):
        path = tmp_path / "config.toml"
        set_user_defaults(str(path))
        os.chmod(path, 0o664)  # what older versions left behind

        Config(str(path))

        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    def test_new_config_is_owner_only_even_with_a_permissive_umask(self, tmp_path):
        path = tmp_path / "config.toml"
        old = os.umask(0)
        try:
            set_user_defaults(str(path))
        finally:
            os.umask(old)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    def test_saving_keeps_it_owner_only(self, tmp_path):
        path = tmp_path / "config.toml"
        set_user_defaults(str(path))
        with Config(str(path)) as c:
            c.file.deezer.arl = "x" * 192
            c.file.set_modified()
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert Config(str(path)).session.deezer.arl == "x" * 192

    def test_the_packaged_template_is_left_alone(self):
        before = stat.S_IMODE(os.stat(BLANK_CONFIG_PATH).st_mode)
        Config.defaults()
        assert stat.S_IMODE(os.stat(BLANK_CONFIG_PATH).st_mode) == before
