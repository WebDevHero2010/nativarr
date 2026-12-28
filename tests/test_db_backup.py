"""0.9.7: the database is backed up before a new version upgrades it."""


def test_new_version_backs_up_the_database_first(env, monkeypatch):
    import nativarr
    from nativarr import config, db
    db.init()
    db.execute("INSERT INTO files(path, library, kind, size, mtime) VALUES ('/media/a.mkv', 'Movies', 'movie', 1, 0)")
    folder = config.CONFIG_DIR / "backups"
    # A database from before 0.9.7 (no recorded version): backed up as "before-0.9.7".
    db.execute("DELETE FROM meta")
    db.init()
    first = list(folder.glob("nativarr-before-0.9.7-*.db"))
    assert len(first) == 1
    import sqlite3
    assert sqlite3.connect(first[0]).execute("SELECT path FROM files").fetchone()[0] == "/media/a.mkv"
    # Same version starting again: no new backup.
    db.init()
    assert len(list(folder.glob("*.db"))) == 1
    # An upgrade: backed up under the version it came from.
    current = nativarr.__version__
    monkeypatch.setattr(nativarr, "__version__", "9.9.9")
    db.init()
    assert len(list(folder.glob(f"nativarr-{current}-*.db"))) == 1


def test_only_the_last_few_backups_are_kept(env, monkeypatch):
    import os
    import time
    import nativarr
    from nativarr import config, db
    db.init()
    for i in range(8):
        monkeypatch.setattr(nativarr, "__version__", f"1.0.{i}")
        db.init()
        newest = max((config.CONFIG_DIR / "backups").glob("*.db"), key=lambda p: p.stat().st_mtime)
        os.utime(newest, (time.time() + i, time.time() + i))
    assert len(list((config.CONFIG_DIR / "backups").glob("*.db"))) == db.BACKUPS_KEPT


def test_a_fresh_install_makes_no_backup(env):
    from nativarr import config, db
    db.init()
    assert not (config.CONFIG_DIR / "backups").exists()
