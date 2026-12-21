"""Everything a download needs to survive a restart, in one SQLite file.

What is verified is recorded once: each torrent's bitmap of passed pieces. The
verified byte ranges of every file follow from those bitmaps and the mapping of
torrent files to slots, so the two can never disagree.
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS torrents (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,            -- target | contributor
    label TEXT NOT NULL,           -- what the user passed in
    torrent BLOB,                  -- .torrent contents
    magnet TEXT,
    v1_hash BLOB, v2_hash BLOB,
    info BLOB,                     -- info dictionary, once known
    layers TEXT NOT NULL DEFAULT '{}',   -- v2 piece hashes learned from peers
    trackers TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'new',   -- new | active | duplicate | failed
    message TEXT NOT NULL DEFAULT '',
    have BLOB, staged TEXT, resume BLOB,
    added REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS slots (
    id INTEGER PRIMARY KEY,
    size INTEGER NOT NULL,
    path TEXT NOT NULL,            -- relative to the download directory
    final INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    proof TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS files (
    torrent INTEGER NOT NULL, idx INTEGER NOT NULL, slot INTEGER NOT NULL,
    PRIMARY KEY (torrent, idx)
);
-- peers that had pieces we need, to call back
CREATE TABLE IF NOT EXISTS peers (
    torrent INTEGER NOT NULL, ip TEXT NOT NULL, port INTEGER NOT NULL,
    seen REAL NOT NULL, held INTEGER NOT NULL, sole INTEGER NOT NULL,
    PRIMARY KEY (torrent, ip, port)
);
CREATE TABLE IF NOT EXISTS pairs (
    at INTEGER, af INTEGER, bt INTEGER, bf INTEGER,
    status TEXT, score REAL, passed INTEGER, failed INTEGER, evidence TEXT, bad TEXT,
    PRIMARY KEY (at, af, bt, bf)
);
"""


class Database:
    def __init__(self, path, create=False):
        path = Path(path)
        if not create and not path.exists():
            raise FileNotFoundError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA fullfsync=1")
        self.conn.executescript(SCHEMA)
        version = self.get("version")
        if version is None:
            self.set("version", 1)
        elif version != 1:
            raise RuntimeError(f"{path} was written by a newer version")

    def close(self):
        self.conn.close()

    @contextmanager
    def transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def rows(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    def get(self, key, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    def add_torrent(self, role, label, *, torrent=None, magnet=None, v1=None, v2=None, trackers=()):
        """Queue a torrent. Returns its id, or None if it is already there."""
        with self.transaction() as c:
            for r in c.execute("SELECT id, role, v1_hash, v2_hash FROM torrents WHERE state != 'duplicate'"):
                if (v1 and r["v1_hash"] == v1) or (v2 and r["v2_hash"] == v2):
                    return None
            return c.execute(
                "INSERT INTO torrents (role, label, torrent, magnet, v1_hash, v2_hash, trackers, added)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (role, label, torrent, magnet, v1, v2, json.dumps(list(trackers)), time.time()),
            ).lastrowid
