import os
import sqlite3
import tempfile

import pytest

import streamrip.db as db


@pytest.fixture
def tmp_path_str():
    with tempfile.TemporaryDirectory() as tmp:
        yield tmp


class TestDummy:
    def test_contains_always_false(self):
        d = db.Dummy()
        assert d.contains(id="abc") is False

    def test_add_noop(self):
        d = db.Dummy()
        d.add(("deezer", "abc"))  # should not raise

    def test_remove_noop(self):
        d = db.Dummy()
        d.remove("abc")  # positional — should not raise

    def test_all_empty(self):
        d = db.Dummy()
        assert d.all() == []


class TestDownloads:
    def test_add_and_contains(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "downloads.db")
        d = db.Downloads(path)
        d.add(("deezer", "track-123"))
        assert d.contains(id="track-123") is True

    def test_contains_missing(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "downloads.db")
        d = db.Downloads(path)
        assert d.contains(id="nonexistent") is False

    def test_all_returns_added(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "downloads.db")
        d = db.Downloads(path)
        d.add(("deezer", "id-a"))
        d.add(("deezer", "id-b"))
        rows = d.all()
        ids = [r[1] for r in rows]
        assert "id-a" in ids
        assert "id-b" in ids

    def test_reset_deletes_file(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "downloads.db")
        d = db.Downloads(path)
        d.add(("deezer", "id-x"))
        assert os.path.exists(path)
        d.reset()
        assert not os.path.exists(path)

    def test_duplicate_add_idempotent(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "downloads.db")
        d = db.Downloads(path)
        d.add(("deezer", "same-id"))
        d.add(("deezer", "same-id"))  # unique constraint — should not raise
        assert len(d.all()) == 1

    def test_persistent_across_instances(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "downloads.db")
        d1 = db.Downloads(path)
        d1.add(("deezer", "persist-me"))
        d2 = db.Downloads(path)
        assert d2.contains(id="persist-me") is True


class TestFailed:
    def test_add_and_all(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "failed.db")
        f = db.Failed(path)
        f.add(("deezer", "track", "fail-1"))
        rows = f.all()
        assert len(rows) == 1
        assert rows[0] == ("deezer", "track", "fail-1")

    def test_contains_by_id(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "failed.db")
        f = db.Failed(path)
        f.add(("qobuz", "album", "album-42"))
        assert f.contains(id="album-42") is True
        assert f.contains(id="unknown") is False

    def test_reset_deletes_file(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "failed.db")
        f = db.Failed(path)
        f.add(("tidal", "track", "t1"))
        assert os.path.exists(path)
        f.reset()
        assert not os.path.exists(path)

    def test_remove_by_id_leaves_other_rows(self, tmp_path_str):
        """`rip repair` clears repaired items one id at a time."""
        path = os.path.join(tmp_path_str, "failed.db")
        f = db.Failed(path)
        f.add(("deezer", "track", "1"))
        f.add(("deezer", "track", "2"))
        f.add(("qobuz", "track", "3"))

        f.remove(id="2")

        assert [row[2] for row in f.all()] == ["1", "3"]

    def test_remove_unknown_id_is_a_noop(self, tmp_path_str):
        """Repair removes ids it believes succeeded; a stale one must not raise."""
        path = os.path.join(tmp_path_str, "failed.db")
        f = db.Failed(path)
        f.add(("deezer", "track", "1"))

        f.remove(id="not-there")

        assert len(f.all()) == 1

    def test_clear_empties_table_and_returns_count(self, tmp_path_str):
        """`rip database clear failed` purges the repair database."""
        path = os.path.join(tmp_path_str, "failed.db")
        f = db.Failed(path)
        f.add(("deezer", "track", "1"))
        f.add(("deezer", "track", "2"))

        removed = f.clear()

        assert removed == 2
        assert f.all() == []
        # The file and connection survive, so the object stays usable.
        assert os.path.exists(path)
        f.add(("deezer", "track", "3"))
        assert [row[2] for row in f.all()] == ["3"]

    def test_clear_empty_table_returns_zero(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "failed.db")
        f = db.Failed(path)
        assert f.clear() == 0


class TestDatabaseBaseValidation:
    def test_dummy_create_noop(self):
        d = db.Dummy()
        d.create()  # should not raise

    def test_empty_structure_raises(self, tmp_path_str):
        from typing import ClassVar

        class EmptyStructure(db.DatabaseBase):
            structure: ClassVar[dict] = {}
            name = "test"

        path = os.path.join(tmp_path_str, "es.db")
        with pytest.raises(ValueError, match="structure must not be empty"):
            EmptyStructure(path)

    def test_empty_name_raises(self, tmp_path_str):
        from typing import ClassVar

        class EmptyName(db.DatabaseBase):
            structure: ClassVar[dict] = {"id": ["text"]}
            name = ""

        path = os.path.join(tmp_path_str, "en.db")
        with pytest.raises(ValueError, match="name must not be empty"):
            EmptyName(path)

    def test_empty_path_raises(self):
        with pytest.raises(ValueError, match="path must not be empty"):
            db.Downloads("")

    def test_keys_returns_column_names(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "d.db")
        d = db.Downloads(path)
        assert "id" in d.keys()

    def test_contains_invalid_key_raises(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "d.db")
        d = db.Downloads(path)
        with pytest.raises(ValueError, match="Invalid key"):
            d.contains(bad_key="x")

    def test_add_wrong_count_raises(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "d.db")
        d = db.Downloads(path)
        with pytest.raises(ValueError, match="Expected 2 values"):
            d.add(())

    def test_remove_deletes_row(self, tmp_path_str):
        path = os.path.join(tmp_path_str, "d.db")
        d = db.Downloads(path)
        d.add(("deezer", "to-remove"))
        assert d.contains(id="to-remove")
        d.remove(id="to-remove")
        assert not d.contains(id="to-remove")

    def test_reset_when_file_missing_is_silent(self, tmp_path_str):
        from unittest.mock import patch

        path = os.path.join(tmp_path_str, "d.db")
        d = db.Downloads(path)
        with patch("streamrip.db.os.remove", side_effect=FileNotFoundError):
            d.reset()  # must not raise


class TestDatabase:
    def test_downloaded_and_set_downloaded(self, tmp_path_str):
        dl_path = os.path.join(tmp_path_str, "dl.db")
        fail_path = os.path.join(tmp_path_str, "fail.db")
        database = db.Database(db.Downloads(dl_path), db.Failed(fail_path))
        assert database.downloaded("deezer", "abc") is False
        database.set_downloaded("deezer", "abc")
        assert database.downloaded("deezer", "abc") is True

    def test_set_failed_and_get(self, tmp_path_str):
        dl_path = os.path.join(tmp_path_str, "dl.db")
        fail_path = os.path.join(tmp_path_str, "fail.db")
        database = db.Database(db.Downloads(dl_path), db.Failed(fail_path))
        database.set_failed("deezer", "track", "bad-id")
        rows = database.get_failed_downloads()
        assert len(rows) == 1
        assert rows[0] == ("deezer", "track", "bad-id")


def _database(folder: str) -> db.Database:
    return db.Database(
        db.Downloads(os.path.join(folder, "downloads.db")),
        db.Failed(os.path.join(folder, "failed.db")),
    )


def test_a_success_clears_the_earlier_failure(tmp_path_str):
    database = _database(tmp_path_str)
    database.set_failed("deezer", "track", "1")
    database.set_failed("deezer", "album", "2")
    database.set_downloaded("deezer", "1")
    database.set_downloaded("deezer", "2")  # a track that shares the album's id
    assert database.get_failed_downloads() == [("deezer", "album", "2")]


def test_read_only_tables_are_read_but_never_written(tmp_path_str):
    path = os.path.join(tmp_path_str, "with space#.db")
    db.Downloads(path).add(("deezer", "1"))

    dry = db.Downloads(path, read_only=True)
    dry.add(("deezer", "2"))
    dry.remove(id="1")

    assert dry.all() == [("deezer", "2")]
    assert db.Downloads(path).all() == [("deezer", "1")]


def test_read_only_neither_creates_nor_migrates_the_file(tmp_path_str):
    missing = os.path.join(tmp_path_str, "missing.db")
    assert db.Downloads(missing, read_only=True).all() == []

    old = _v0(os.path.join(tmp_path_str, "old.db"), V0_DOWNLOADS, [("1",)])
    assert db.Downloads(old, read_only=True).all() == [("", "1")]

    assert os.listdir(tmp_path_str) == ["old.db"]
    assert _rows(old, "downloads") == [("1",)]


@pytest.mark.parametrize("read_only", [True, False])
def test_two_tables_cannot_share_a_file(tmp_path_str, read_only):
    """The second one used to fail later, with "no such table"."""
    path = os.path.join(tmp_path_str, "same.db")
    db.Downloads(path)
    with pytest.raises(ValueError, match="two different files"):
        db.Failed(path, read_only=read_only)

    # Nor when an older version managed to create both.
    conn = sqlite3.connect(path)
    conn.execute(V0_FAILED)
    conn.close()
    for table in (db.Downloads, db.Failed):
        with pytest.raises(ValueError, match="two different files"):
            table(path, read_only=read_only)


def test_a_success_is_recorded_without_the_failures_database(tmp_path_str):
    """failed_downloads_enabled = false made every finished track fail."""
    database = db.Database(db.Downloads(os.path.join(tmp_path_str, "d")), db.Dummy())
    database.set_downloaded("deezer", "1")
    assert database.downloaded("deezer", "1")


# ── Identity ─────────────────────────────────────────────────────────────────


def test_services_do_not_share_ids(tmp_path_str):
    """Every service numbers its own tracks: 123 on Deezer is not 123 on Qobuz."""
    database = _database(tmp_path_str)
    database.set_downloaded("deezer", "123")
    assert not database.downloaded("qobuz", "123")

    failures = [
        ("qobuz", "track", "123"),
        ("tidal", "track", "123"),
        ("tidal", "album", "123"),
    ]
    for failure in failures:
        database.set_failed(*failure)
    assert database.get_failed_downloads() == failures

    database.set_downloaded("tidal", "123")
    assert database.get_failed_downloads() == [failures[0], failures[2]]


# ── Migration from version 0 ─────────────────────────────────────────────────

V0_DOWNLOADS = "CREATE TABLE downloads (id TEXT UNIQUE NOT NULL)"
V0_FAILED = (
    "CREATE TABLE failed_downloads "
    "(source TEXT NOT NULL, media_type TEXT NOT NULL, id TEXT UNIQUE NOT NULL)"
)


def _v0(path: str, schema: str, rows: list[tuple]) -> str:
    table = schema.split()[2]
    conn = sqlite3.connect(path)
    conn.execute(schema)
    marks = ", ".join("?" for _ in rows[0])
    conn.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    conn.commit()
    conn.close()
    return path


def _rows(path: str, table: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT * FROM {table}").fetchall()
    finally:
        conn.close()


def test_migrated_downloads_still_count_for_every_service(tmp_path_str):
    """Their source is unknown. Not matching them would download it all again."""
    path = _v0(os.path.join(tmp_path_str, "d.db"), V0_DOWNLOADS, [("1",), ("2",)])
    database = db.Database(db.Downloads(path), db.Dummy())

    assert database.downloads.all() == [("", "1"), ("", "2")]
    assert database.downloaded("deezer", "1")
    assert database.downloaded("qobuz", "1")
    assert not database.downloaded("deezer", "3")
    assert _rows(f"{path}.v0.bak", "downloads") == [("1",), ("2",)]


def test_migrated_failures_keep_their_rows_and_accept_shared_ids(tmp_path_str):
    rows = [("deezer", "track", "2"), ("qobuz", "track", "1")]
    path = _v0(os.path.join(tmp_path_str, "f.db"), V0_FAILED, rows)
    failed = db.Failed(path)
    assert failed.all() == rows
    failed.add(("tidal", "track", "1"))
    assert len(failed.all()) == 3
    assert _rows(f"{path}.v0.bak", "failed_downloads") == rows


def test_a_table_is_migrated_only_once(tmp_path_str):
    path = _v0(os.path.join(tmp_path_str, "d.db"), V0_DOWNLOADS, [("1",)])
    db.Downloads(path)
    os.unlink(f"{path}.v0.bak")
    assert db.Downloads(path).all() == [("", "1")]
    assert not os.path.exists(f"{path}.v0.bak")


def test_a_failed_migration_changes_nothing(tmp_path_str, monkeypatch):
    path = _v0(os.path.join(tmp_path_str, "d.db"), V0_DOWNLOADS, [("1",)])
    monkeypatch.setattr(db.Downloads, "legacy_columns", "no_such_column, id")
    with pytest.raises(sqlite3.OperationalError):
        db.Downloads(path)
    monkeypatch.undo()

    assert _rows(path, "downloads") == [("1",)]
    assert db.Downloads(path).all() == [("", "1")]


def test_an_empty_file_gets_its_table(tmp_path_str):
    path = os.path.join(tmp_path_str, "d.db")
    open(path, "w").close()
    d = db.Downloads(path)
    d.add(("deezer", "1"))
    assert d.all() == [("deezer", "1")]


def test_an_older_streamrip_can_use_a_migrated_table(tmp_path_str):
    """Going back to an older version must not break on the new column."""
    path = os.path.join(tmp_path_str, "d.db")
    d = db.Downloads(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO downloads (id) VALUES (?)", ("1",))
    conn.commit()
    found = conn.execute("SELECT EXISTS(SELECT 1 FROM downloads WHERE id=?)", ("1",))
    assert found.fetchone() == (1,)
    conn.close()
    assert db.Database(d, db.Dummy()).downloaded("deezer", "1")
