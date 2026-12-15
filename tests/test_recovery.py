"""Interrupted runs, damaged files, and the command line."""

import http.server
import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from torrentweaver import _native
from torrentweaver.cli import endpoint
from torrentweaver.db import Database
from torrentweaver.engine import STATE_DIR, Engine
from torrentweaver.metainfo import Metainfo
from torrentweaver.verify import verify

from .swarm import LOCAL, KiB, SwarmCase, noise

PROJECT = Path(__file__).resolve().parent.parent


class Recovery(SwarmCase):
    def two(self, size=3_000_000, roles=("target", "contributor")):
        movie = noise(size, 1)
        t1, c1 = self.torrent({"A/a.txt": noise(1000, 2), "A/m.mkv": movie}, 128 * KiB)
        t2, c2 = self.torrent({"B/n.mkv": movie, "B/b.txt": noise(1000, 3)}, 32 * KiB)
        s1, _ = self.seed(t1, c1, {"A/m.mkv": [(size * 2 // 3, size)]})
        s2, _ = self.seed(t2, c2, {"B/n.mkv": [(0, size // 3)]})
        root = self.job()
        k1, k2 = self.add(root, t1, role=roles[0]), self.add(root, t2, role=roles[1])
        return movie, root, ((k1, s1), (k2, s2))

    def finish(self, root, seeds, timeout=40):
        e = self.start(root)
        for k, s in seeds:
            self.connect(k, s)
        self.assertTrue(self.run_until(lambda: e.done, timeout), e.snapshot())
        got = self.downloaded()
        self.stop()
        return got

    def failed_pieces(self, root):
        db = Database(root / STATE_DIR / "state.db")
        try:
            return {r["name"]: r["failed"] for r in verify(root, db) if r["failed"]}
        finally:
            db.close()

    def recorded(self, root):
        db = Database(root / STATE_DIR / "state.db")
        try:
            return sum(sum(r["have"] or b"") for r in db.rows("SELECT have FROM torrents"))
        finally:
            db.close()

    def test_killed_again_and_again(self):
        movie, root, seeds = self.two(size=12_000_000)
        rnd = random.Random(4)
        settings = {**LOCAL, "download_rate_limit": 3_000_000, "min_reconnect_time": 1}
        cmd = [sys.executable, "-m", "tests.crashme", str(root),
               json.dumps([(k, s.listen_port()) for k, s in seeds]), json.dumps(settings)]
        history, finished = [], False
        for _ in range(40):
            p = subprocess.Popen(cmd, cwd=PROJECT, stdout=subprocess.PIPE, text=True)
            self.assertEqual(p.stdout.readline(), "started\n")
            try:
                # with a rate limit, libtorrent takes up to 2 s to get going
                p.wait(rnd.uniform(0.5, 3.5))
                finished = True
            except subprocess.TimeoutExpired:
                p.send_signal(signal.SIGKILL)
                p.wait()
            p.stdout.close()
            # whatever was recorded must really be on disk, every time
            self.assertEqual(self.failed_pieces(root), {})
            history.append(self.recorded(root))
            if finished:
                break
        self.assertTrue(finished, history)
        self.assertGreater(len(history), 4, "finished before it was killed often enough")
        self.assertEqual(history, sorted(history))
        self.assertEqual((root / "A/m.mkv").read_bytes(), movie)

    def test_trackers_hear_that_we_download(self):
        """"paused" would mean that we want nothing, and may get us no seeds."""
        tracker = Tracker()
        self.addCleanup(tracker.close)
        keys = []
        root = self.job()
        for i, role in enumerate(("target", "contributor")):
            data, _ = self.torrent({f"{i}/m": noise(500_000, 1), f"{i}/x": noise(i + 1, 2)}, (64 << i) * KiB)
            keys.append(Metainfo.from_torrent(data).v1_hash)
            self.add(root, data, role=role, trackers=[tracker.url])
        self.start(root)
        for _ in range(2):      # a resumed download as well
            self.run_until(lambda: {k for k, _ in tracker.events} == set(keys), 10)
            first = {k: e for k, e in reversed(tracker.events)}
            self.assertEqual(first, dict.fromkeys(keys, "started"))
            self.stop()
            tracker.events.clear()
            self.start(root)

    def test_resume_costs_nothing(self):
        movie, root, seeds = self.two()
        e = self.start(root)
        for k, s in seeds:
            self.connect(k, s)
        self.run_until(lambda: sum(s.ranges.total for s in e.slots.values()) > 1_500_000, 20)
        first = self.downloaded()
        self.stop()
        second = self.finish(root, seeds)
        self.assertLess(first + second, len(movie) + 6 * 128 * KiB)

    def test_damaged_file_is_repaired(self):
        movie, root, seeds = self.two()
        self.finish(root, seeds)
        path = root / "A/m.mkv"
        with open(path, "r+b") as f:
            f.seek(1_400_000)
            f.write(b"damage")
        got = self.finish(root, seeds)
        self.assertEqual(path.read_bytes(), movie)
        self.assertLess(got, 600_000)       # not the whole file again
        self.assertEqual(self.failed_pieces(root), {})

    def test_verify_while_files_are_moved(self):
        """A running download moves each file that it finishes."""
        movie, root, seeds = self.two()
        self.finish(root, seeds)
        db = Database(root / STATE_DIR / "state.db")
        self.addCleanup(db.close)

        def move(meta, piece):
            if (root / "A/m.mkv").exists():
                (root / "A/m.mkv").rename(root / "A/moved.mkv")
                with db.transaction() as c:
                    c.execute("UPDATE slots SET path = 'A/moved.mkv' WHERE path = 'A/m.mkv'")
        results = list(verify(root, db, progress=move))
        self.assertEqual([r["failed"] for r in results], [[]] * len(results))
        self.assertEqual([r["passed"] for r in results], [r["pieces"] for r in results])

    def test_silent_damage(self):
        """Damage that leaves the modification time alone needs a recheck."""
        movie, root, seeds = self.two()
        self.finish(root, seeds)
        path = root / "A/m.mkv"
        st = path.stat()
        with open(path, "r+b") as f:
            f.seek(1_400_000)
            f.write(b"damage")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertTrue(self.failed_pieces(root))
        e = self.start(root)
        self.assertTrue(e.done)
        self.assertGreater(e.recheck_all(), 0)
        self.assertFalse(e.done)
        for k, s in seeds:
            self.connect(k, s)
        self.assertTrue(self.run_until(lambda: e.done, 30), e.snapshot())
        self.stop()
        self.assertEqual(path.read_bytes(), movie)
        self.assertEqual(self.failed_pieces(root), {})

    def test_deleted_and_resized_files(self):
        movie, root, seeds = self.two()
        self.finish(root, seeds)
        path = root / "A/m.mkv"
        path.unlink()
        self.finish(root, seeds)
        self.assertEqual(path.read_bytes(), movie)
        # somebody may have edited it on purpose, so it is kept
        path.write_bytes(b"edited")
        self.finish(root, seeds)
        self.assertEqual(path.read_bytes(), b"edited")
        self.assertEqual((root / "A/m (1).mkv").read_bytes(), movie)

    def test_existing_files_are_not_overwritten(self):
        movie, root, seeds = self.two()
        (root / "A").mkdir()
        (root / "A/m.mkv").write_text("mine")
        self.finish(root, seeds)
        self.assertEqual((root / "A/m.mkv").read_text(), "mine")
        self.assertEqual((root / "A/m (1).mkv").read_bytes(), movie)

    def test_session_waits_for_the_disk(self):
        """Closing with disk jobs queued once crashed the whole process."""
        body = noise(2_000_000, 1)
        torrent, _ = self.torrent({"T/a": body, "T/b": b"x"}, 32 * KiB)
        meta = Metainfo.from_torrent(torrent)
        store = _native.Store()
        for f in meta.files:
            store.add_slot(f.index, str(self.tmp / f"slot{f.index}"), f.size, [])
        for key in range(8):
            store.add_torrent(key, meta.piece_length, meta.total_size, meta.native_layout(),
                              str(self.tmp / f"staging{key}"), {})
            for f in meta.files:
                store.map_file(key, f.index, f.index)
        for i in range(300):
            session = _native.Session(LOCAL, store)
            session.add(i % 8, data=torrent)
            for piece in range(40):
                session.borrow(i % 8, piece)
            session.close()

    def test_stopping_at_any_moment(self):
        """Disk work still under way must not outlive the session."""
        movie, root, seeds = self.two(size=20_000_000)
        rnd = random.Random(7)
        for _ in range(int(os.environ.get("TW_STOPS", 25))):
            e = self.start(root, plan_interval=0.02)
            for k, s in seeds:
                self.connect(k, s)
            self.run_until(lambda: e.done, rnd.uniform(0, 0.25))
            self.stop()
        self.finish(root, seeds)
        self.assertEqual((root / "A/m.mkv").read_bytes(), movie)

    def test_second_process_is_refused(self):
        _, root, _ = self.two()
        self.start(root)
        with self.assertRaises(BlockingIOError):
            Engine(root, LOCAL)


class Tracker:
    """Just enough of an HTTP tracker: knows one list of peers per torrent."""

    def __init__(self):
        self.peers = {}         # info hash -> [port]
        self.events = []        # (info hash, event) in order of arrival
        tracker = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, encoding="latin-1")
                key = q["info_hash"][0].encode("latin-1")
                tracker.events.append((key, q.get("event", [""])[0]))
                peers = b"".join(b"\x7f\0\0\x01" + p.to_bytes(2, "big") for p in tracker.peers.get(key, []))
                body = b"d8:intervali5e5:peers%d:%se" % (len(peers), peers)
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/announce"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class KnownPeer(SwarmCase):
    def test_peer_that_nobody_announces(self):
        """Another client on this computer, which no tracker or DHT tells us about."""
        data, content = self.torrent({"A/a": noise(400_000, 1), "A/b": b"x"}, 64 * KiB)
        s, _ = self.seed(data, content)
        root = self.job()
        self.add(root, data)
        self.start(root, peers=[("127.0.0.1", s.listen_port())])
        self.assertTrue(self.run_until(lambda: self.engine.done, 10))

    def test_our_own_address_does_not_replace_it(self):
        """Local discovery makes us hear our own announcements, from the same address."""
        data, content = self.torrent({"A/a": noise(400_000, 1), "A/b": b"x"}, 64 * KiB)
        s, _ = self.seed(data, content)
        root = self.job()
        key = self.add(root, data)
        with mock.patch.dict(LOCAL):
            del LOCAL["allow_multiple_connections_per_ip"]      # the program's own setting counts
            e = self.start(root, peers=[("127.0.0.1", s.listen_port())])
        e.session.connect_peer(key, "127.0.0.1", e.session.listen_port())
        self.assertTrue(self.run_until(lambda: e.done, 10))

    def test_one_client_at_two_addresses(self):
        """Most clients have a fixed peer ID. The connection that works must stay."""
        data, content = self.torrent({"A/a": noise(400_000, 1), "A/b": b"x"}, 64 * KiB)
        with socket.create_server(("127.0.0.1", 0)) as a, socket.create_server(("127.0.0.1", 0)) as b:
            ports = [s.getsockname()[1] for s in (a, b)]
        s, _ = self.seed(data, content, {"A/a": [(0, 70_000)]},     # incomplete, so that we go on
                         {"listen_interfaces": ",".join(f"127.0.0.1:{p}" for p in ports),
                          "peer_fingerprint": "-BI4200-abcdefghijkl"})
        root = self.job()
        key = self.add(root, data)
        e = self.start(root, peers=[("127.0.0.1", ports[0])])

        def connected():
            return [p for _, p in e.session.peers(key) if p in ports]
        self.assertTrue(self.run_until(lambda: e.session.status(key)["downloaded"] > 0, 10))
        self.assertEqual(connected(), ports[:1])
        for _ in range(6):      # each of these used to be a toss-up
            e.session.connect_peer(key, "127.0.0.1", ports[1])
            end = time.monotonic() + 1.5
            while time.monotonic() < end:
                e.tick(50)
                self.assertIn(ports[0], connected())

    def test_endpoints(self):
        self.assertEqual(endpoint("localhost:1"), ("127.0.0.1", 1))
        self.assertEqual(endpoint("[::1]:65535"), ("::1", 65535))
        for bad in ("127.0.0.1", "127.0.0.1:0", "127.0.0.1:65536", "::1:80", "example.com:80", ":80", "1.2.3.4:x"):
            with self.assertRaises(ValueError, msg=bad):
                endpoint(bad)


class CommandLine(SwarmCase):
    LOCAL_ARGS = ["--limit-loopback"] + [x for k, v in LOCAL.items() for x in ("--set", f"{k}={v}")]

    def setUp(self):
        super().setUp()
        # keep the settings of whoever runs the tests out of them
        self.config = self.tmp / "config/torrentweaver/settings.toml"
        env = mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.tmp / "config"))
        env.start()
        self.addCleanup(env.stop)

    def tw(self, *args, code=0):
        r = subprocess.run([str(PROJECT / "tw"), *map(str, args)], cwd=self.tmp,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def test_whole_story(self):
        size = 2_500_000
        movie = noise(size, 1)
        t1, c1 = self.torrent({"Film/info.txt": noise(500, 2), "Film/film.mkv": movie}, 128 * KiB, "v1")
        t2, c2 = self.torrent({"X/x264-film.mkv": movie, "X/y.bin": noise(40_000, 3)}, 32 * KiB, "hybrid")
        s1, _ = self.seed(t1, c1, {"Film/film.mkv": [(1_600_000, size)]})
        s2, _ = self.seed(t2, c2, {"X/x264-film.mkv": [(0, 900_000)]})
        tracker = Tracker()
        self.addCleanup(tracker.close)
        (self.tmp / "one.torrent").write_bytes(t1)
        (self.tmp / "two.torrent").write_bytes(t2)
        m1, m2 = Metainfo.from_torrent(t1), Metainfo.from_torrent(t2)
        tracker.peers[m1.v1_hash] = [s1.listen_port()]
        tracker.peers[m2.v1_hash] = [s2.listen_port()]

        self.assertIn("film.mkv", self.tw("compare", "one.torrent", "two.torrent"))
        self.assertIn("not a TorrentWeaver download", self.tw("status", "dl", code=1))
        self.assertIn("added as target: Film", self.tw("add", "dl", "one.torrent", "--tracker", tracker.url))
        self.assertIn("already there", self.tw("add", "dl", "one.torrent"))

        # on its own the first torrent gets stuck
        p = subprocess.Popen([str(PROJECT / "tw"), "run", "dl", "-v", *self.LOCAL_ARGS], cwd=self.tmp,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(p.kill)
        self.addCleanup(p.stdout.close)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (self.tmp / "dl" / STATE_DIR / "state.db").exists():
                out = self.tw("status", "dl")
                if "not held by any connected peer" in out and "0.0%" not in out.splitlines()[0]:
                    break
            time.sleep(0.5)
        else:
            self.fail(out)
        self.assertIn("already being downloaded", self.tw("run", "dl", code=1))
        self.assertIn("still running", self.tw("clean", "dl", code=1))

        # add a helper while it is running
        self.tw("add", "-c", "dl", "two.torrent", "--tracker", tracker.url)
        self.assertEqual(p.wait(40), 0)
        self.assertIn("complete", p.stdout.read())
        self.assertEqual((self.tmp / "dl/Film/film.mkv").read_bytes(), movie)

        out = self.tw("status", "dl", "--files")
        self.assertIn("100%", out)
        self.assertIn("total sent in all runs: ", out)      # two torrents
        self.assertIn("Film/film.mkv", out)
        self.assertEqual(len(json.loads(self.tw("status", "dl", "--json"))["files"]), 2)
        self.assertIn("same", self.tw("matches", "dl"))
        self.assertNotIn("FAIL", self.tw("verify", "dl", "--files"))
        with open(self.tmp / "dl/Film/film.mkv", "r+b") as f:
            f.write(b"oops")
        self.assertIn("FAIL", self.tw("verify", "dl", code=1))
        self.assertIn("complete", self.tw("run", "dl", "--recheck", *self.LOCAL_ARGS))
        self.assertEqual((self.tmp / "dl/Film/film.mkv").read_bytes(), movie)
        self.tw("clean", "dl")
        self.assertEqual(sorted(x.name for x in (self.tmp / "dl").iterdir()), ["Film"])

    def test_low_limit_on_open_files(self):
        """Terminals on macOS allow 256, and every connection counts."""
        data, content = self.torrent({"A/a": noise(400_000, 1), "A/b": b"x"}, 16 * KiB)
        (self.tmp / "a.torrent").write_bytes(data)
        s, _ = self.seed(data, content)
        self.tw("add", "few", "a.torrent")
        r = subprocess.run(["sh", "-c", 'ulimit -Sn 24 && exec "$0" "$@"', str(PROJECT / "tw"), "run", "few",
                            "--peer", f"127.0.0.1:{s.listen_port()}", *self.LOCAL_ARGS],
                           cwd=self.tmp, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Too many open files", r.stdout + r.stderr)

    def test_ctrl_c(self):
        t, _ = self.torrent({"F/f.bin": noise(500_000, 1)}, 32 * KiB)
        (self.tmp / "f.torrent").write_bytes(t)
        self.tw("add", "dl", "f.torrent")
        p = subprocess.Popen([str(PROJECT / "tw"), "run", "dl", *self.LOCAL_ARGS], cwd=self.tmp,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(2)
        p.send_signal(signal.SIGINT)
        out, _ = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 3, out)
        self.assertIn("Run the same command to continue", out)


if __name__ == "__main__":
    unittest.main()
