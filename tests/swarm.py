"""Real swarms on localhost, for tests.

Seeds are separate libtorrent sessions using libtorrent's own disk code, not
ours. A seed is given a copy of the content with some byte ranges destroyed;
its initial hash check then leaves it with only the intact pieces.
"""

import os
import random
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from torrentweaver import _native
from torrentweaver.db import Database
from torrentweaver.engine import STATE_DIR, Engine
from torrentweaver.metainfo import Metainfo

LOCAL = {
    "enable_dht": False, "enable_lsd": False, "enable_upnp": False, "enable_natpmp": False,
    "listen_interfaces": "127.0.0.1:0", "allow_multiple_connections_per_ip": True,
    "min_reconnect_time": 1, "enable_outgoing_utp": False, "enable_incoming_utp": False,
}
KiB = 1024


def noise(size, seed):
    return random.Random(seed).randbytes(size)


class SwarmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tw-test-", dir=os.environ.get("TW_TEST_DIR")))
        self.seeds = []
        self.engine = None
        self.count = 0

    def tearDown(self):
        if self.engine:
            self.engine.close()
        for s in self.seeds:
            s.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- content and torrents -------------------------------------------------

    def torrent(self, files, piece_size, version="v1"):
        """Make a torrent from {path: bytes}, keeping the given file order."""
        self.count += 1
        base = self.tmp / f"content{self.count}"
        for path, data in files.items():
            (base / path).parent.mkdir(parents=True, exist_ok=True)
            (base / path).write_bytes(data)
        data = _native.create_torrent(str(base), [(p, len(d)) for p, d in files.items()],
                                      piece_size, version)
        return data, base

    def private(self, data):
        """The same torrent, marked private: its peers don't hear of each other from us."""
        assert data.count(b"12:piece lengthi") == data.count(b"6:pieces") == 1
        at = data.index(b"6:pieces")
        end = at + 8 + data[at + 8:].index(b":") + 1
        end += int(data[at + 8:end - 1])
        return data[:end] + b"7:privatei1e" + data[end:]

    def seed(self, torrent, base, lacking=None, settings=None):
        """Start a peer that lacks {path: [(a, b)]}. Returns (session, pieces held)."""
        self.count += 1
        copy = self.tmp / f"seed{self.count}"
        shutil.copytree(base, copy)
        for path, ranges in (lacking or {}).items():
            with open(copy / path, "r+b") as f:
                for a, b in ranges:
                    f.seek(a)
                    f.write(b"\xAA" * (b - a))
        ses = _native.Session({**LOCAL, **(settings or {})})
        # a torrent of one file has no folder of its own
        files = Metainfo.from_torrent(torrent).payload_files
        place = next(copy.rglob(files[0].path)).parent if "/" not in files[0].path else copy
        ses.add(1, data=torrent, save_path=str(place))
        self.seeds.append(ses)
        self.wait(lambda: ses.status(1)["state"] in ("finished", "seeding", "downloading"), 20)
        have = ses.status(1)["num_pieces_have"]
        self.assertGreater(have, 0, "the seed has nothing; check the test's paths")
        return ses, have

    def wait(self, cond, timeout):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail(f"timed out after {timeout}s")
            time.sleep(0.05)

    # -- the download under test ----------------------------------------------

    def job(self, name="download"):
        root = self.tmp / name
        Database(root / STATE_DIR / "state.db", create=True).close()
        return root

    def add(self, root, torrent=None, magnet=None, role="target", trackers=()):
        db = Database(root / STATE_DIR / "state.db")
        try:
            if torrent:
                m = Metainfo.from_torrent(torrent)
                return db.add_torrent(role, m.name, torrent=torrent, v1=m.v1_hash, v2=m.v2_hash,
                                      trackers=trackers)
            d = _native.parse_magnet(magnet)
            return db.add_torrent(role, magnet, magnet=magnet, v1=d["info_hash_v1"], v2=d["info_hash_v2"],
                                  trackers=trackers)
        finally:
            db.close()

    def start(self, root, **kw):
        kw = {"plan_interval": 0.2, "stall_after": 5, "stall_retry": 10, **kw}
        # our swarms are on this computer, and the limits are there to be tested
        self.engine = Engine(root, LOCAL, **{"limit_loopback": True, **kw})
        return self.engine

    def connect(self, key, *sessions):
        for s in sessions:
            self.engine.session.connect_peer(key, "127.0.0.1", s.listen_port())

    def run_until(self, cond, timeout):
        """Tick the engine until cond() or the timeout; returns cond()."""
        end = time.monotonic() + timeout
        last = 0
        while not cond() and time.monotonic() < end:
            self.engine.tick(50)
            if time.monotonic() - last > 1:
                last = time.monotonic()
                self.engine._learn_layers()
                self.engine._read_new_torrents()
        return cond()

    def downloaded(self):
        return sum(self.engine.session.status(k)["downloaded"] for k in self.engine.torrents)

    def stop(self):
        self.engine.close()
        self.engine = None
