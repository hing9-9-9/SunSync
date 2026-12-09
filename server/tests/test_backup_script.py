"""backup.sh keeps a fixed number of copies, makes room before writing, refuses to start when the
disk is too small and leaves no half-written file behind."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "backup.sh"


def make_db(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("create table t (v text)")
        conn.execute("insert into t values ('x')")


def run(tmp_path: Path, **extra: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "SUNSYNC_DB_FILE": str(tmp_path / "sunsync.db"),
        "SUNSYNC_BACKUP_DIR": str(tmp_path / "backups"),
        "SUNSYNC_PYTHON": sys.executable,
        **extra,
    }
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


def copies(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "backups").iterdir())


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "sunsync.db"
    make_db(path)
    return path


def seed(tmp_path: Path, names: list[str]) -> None:
    folder = tmp_path / "backups"
    folder.mkdir(exist_ok=True)
    for name in names:
        (folder / name).write_text("old")
    # Older names get older times so that "newest" is well defined.
    for index, name in enumerate(names):
        os.utime(folder / name, (1_000_000 + index, 1_000_000 + index))


def test_a_copy_is_written_and_readable(tmp_path, db):
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    (name,) = copies(tmp_path)
    assert name.endswith(".db")
    with sqlite3.connect(tmp_path / "backups" / name) as conn:
        assert conn.execute("select v from t").fetchall() == [("x",)]


def test_only_the_newest_five_copies_stay(tmp_path, db):
    seed(tmp_path, [f"sunsync-2026010{i}T000000Z.db" for i in range(1, 9)])
    assert run(tmp_path).returncode == 0
    names = copies(tmp_path)
    assert len(names) == 5
    assert "sunsync-20260101T000000Z.db" not in names
    assert "sunsync-20260108T000000Z.db" in names


def test_the_keep_setting_is_used(tmp_path, db):
    seed(tmp_path, [f"sunsync-2026010{i}T000000Z.db" for i in range(1, 6)])
    assert run(tmp_path, SUNSYNC_BACKUP_KEEP="2").returncode == 0
    assert len(copies(tmp_path)) == 2


@pytest.mark.parametrize("value", ["0", "abc", "-1"])
def test_a_bad_keep_setting_is_refused_and_deletes_nothing(tmp_path, db, value):
    seed(tmp_path, ["sunsync-20260101T000000Z.db", "sunsync-20260102T000000Z.db"])
    result = run(tmp_path, SUNSYNC_BACKUP_KEEP=value)
    assert result.returncode == 2
    assert len(copies(tmp_path)) == 2


def test_empty_and_interrupted_files_are_removed_and_do_not_count(tmp_path, db):
    seed(
        tmp_path,
        [
            "sunsync-20260101T000000Z.db",
            "sunsync-20260102T000000Z.db",
            "sunsync-20260103T000000Z.db-journal",
            "sunsync-20260104T000000Z.db.tmp",
        ],
    )
    (tmp_path / "backups" / "sunsync-20260105T000000Z.db").write_text("")
    assert run(tmp_path).returncode == 0
    names = copies(tmp_path)
    assert len(names) == 3
    assert not any(n.endswith((".tmp", "-journal")) for n in names)
    assert "sunsync-20260105T000000Z.db" not in names


def test_nothing_is_written_when_the_disk_is_too_small(tmp_path, db):
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    df = stub_bin / "df"
    df.write_text("#!/usr/bin/env bash\nprintf 'Avail\\n1\\n'\n")
    df.chmod(0o755)
    seed(tmp_path, ["sunsync-20260101T000000Z.db"])
    result = run(tmp_path, PATH=f"{stub_bin}:{os.environ['PATH']}")
    assert result.returncode == 1
    assert "skipped" in result.stderr
    assert copies(tmp_path) == ["sunsync-20260101T000000Z.db"]


def test_a_failed_copy_leaves_no_file(tmp_path, db):
    result = run(tmp_path, SUNSYNC_PYTHON="/bin/false")
    assert result.returncode != 0
    assert copies(tmp_path) == []
