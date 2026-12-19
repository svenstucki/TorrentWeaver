"""The settings file, and whether the limits in it really hold."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from torrentweaver import _native
from torrentweaver.metainfo import Metainfo
from torrentweaver.settings import DEFAULTS, SettingsError, default_path, load, rate_limit

from .swarm import LOCAL, KiB, SwarmCase, noise
from . import test_recovery


class File(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "torrentweaver/settings.toml"
        self.path.parent.mkdir()
        env = mock.patch.dict(os.environ, XDG_CONFIG_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_reading(self):
        self.assertEqual(default_path(), self.path)
        self.assertEqual(load(), DEFAULTS)      # no file is fine
        self.path.write_text("# mine\nmax_upload_speed = 250\n")
        self.assertEqual(load(), {**DEFAULTS, "max_upload_speed": 250})
        self.path.write_text("rate_limit_ip_overhead = false")
        self.assertEqual(load(), {**DEFAULTS, "rate_limit_ip_overhead": False})
        self.path.write_bytes(b"\xef\xbb\xbfmax_download_speed = 1_000\r\n")
        self.assertEqual(load()["max_download_speed"], 1000)
        self.path.write_text("unhelpful_upload_speed = 2")
        self.assertEqual(load(), {**DEFAULTS, "unhelpful_upload_speed": 2})
        self.path.write_text("")
        self.assertEqual(load(), DEFAULTS)

    def test_mistakes_are_reported(self):
        for text, message in (("max_uplod_speed = 5", "unknown setting 'max_uplod_speed'"),
                              ("[limits]\nmax_upload_speed = 5", "unknown setting 'limits'"),
                              ("max_upload_speed = -1", "max_upload_speed must be"),
                              ("max_upload_speed = 0.5", "max_upload_speed must be"),
                              ("max_upload_speed = true", "max_upload_speed must be"),
                              ("max_upload_speed = '5 MB'", "max_upload_speed must be"),
                              ("rate_limit_ip_overhead = 0", "must be true or false"),
                              ("rate_limit_ip_overhead = 'false'", "must be true or false"),
                              ("max_upload_speed: 5", "line 1")):
            self.path.write_text(text)
            with self.assertRaisesRegex(SettingsError, message) as caught:
                load()
            self.assertIn(str(self.path), str(caught.exception))
        self.path.write_bytes(b"\xff\xfe\x00")
        self.assertRaises(SettingsError, load)
        with self.assertRaisesRegex(SettingsError, "no such file"):
            load(self.path.parent / "other.toml")

    def test_units(self):
        self.assertEqual([rate_limit(x) for x in (0, 1, 500, 10**9)], [0, 1024, 512_000, 2**31 - 1])


class Limits(SwarmCase):
    SIZE = 3_000_000
    limit_loopback = True

    def setUp(self):
        super().setUp()
        self.data, self.content = self.torrent({"A/a": noise(self.SIZE, 1), "A/b": b"x"}, 64 * KiB)

    def download(self, **settings):
        s, _ = self.seed(self.data, self.content)
        self.count += 1
        root = self.job(f"job{self.count}")
        key = self.add(root, self.data)
        with mock.patch.dict(LOCAL, settings):
            e = self.start(root, limit_loopback=self.limit_loopback)
        self.connect(key, s)
        began = time.monotonic()
        self.assertTrue(self.run_until(lambda: e.done, 30))
        return self.SIZE / (time.monotonic() - began)

    def upload(self, limit):
        """Serve the finished download to somebody else."""
        self.engine.session.apply_settings({"upload_rate_limit": limit})
        self.count += 1
        place = self.tmp / f"leech{self.count}"
        place.mkdir()
        leech = _native.Session(LOCAL)
        self.seeds.append(leech)
        leech.add(1, data=self.data, save_path=str(place))
        leech.connect_peer(1, "127.0.0.1", self.engine.session.listen_port())
        began = time.monotonic()
        self.run_until(lambda: leech.status(1)["downloaded"] >= self.SIZE, 30)
        self.assertGreaterEqual(leech.status(1)["downloaded"], self.SIZE)
        return self.SIZE / (time.monotonic() - began)

    def test_totals_survive_restarts(self):
        self.download()
        self.upload(0)
        e = self.engine

        def totals():
            t = e.snapshot()["torrents"][0]
            return t["downloaded_ever"], t["uploaded_ever"]
        # (libtorrent adds to the totals once a second)
        self.assertTrue(self.run_until(lambda: min(totals()) >= self.SIZE, 5), totals())
        root = e.root
        for _ in range(2):      # the second time from what a run without transfers saved
            self.stop()
            e = self.start(root)
            self.assertTrue(self.run_until(lambda: min(totals()) >= self.SIZE, 5), totals())
            self.assertLess(max(totals()), 2 * self.SIZE)

    def test_this_computer_is_exempt(self):
        with mock.patch.object(self, "limit_loopback", False):
            self.assertGreater(self.download(download_rate_limit=500_000), 2_000_000)
            self.assertGreater(self.upload(500_000), 2_000_000)

    def test_limited_downloads_do_not_pause(self):
        limit = 100_000
        s, _ = self.seed(self.data, self.content)
        root = self.job()
        key = self.add(root, self.data)
        e = self.start(root)
        e.session.apply_settings({"download_rate_limit": limit})
        self.connect(key, s)

        def received():
            return e.session.status(key)["downloaded"]
        self.assertTrue(self.run_until(received, 10))
        began = last = time.monotonic()
        first = have = received()
        longest = 0
        while time.monotonic() - began < 12:
            e.tick(20)
            if received() != have:
                have, last = received(), time.monotonic()
            longest = max(longest, time.monotonic() - last)
        self.assertLess(longest, 2.5)
        self.assertGreater(have - first, 0.8 * 12 * limit)
        self.assertLess(have - first, 1.3 * 12 * limit)

    def serve(self, **kw):
        """Bytes sent in 3 seconds to a peer that has nothing for us, while
        another peer gives, and to a new one after the giving peer left."""
        # As a private torrent: otherwise the peers hear of each other from us,
        # and the first one gets everything from the giving one.
        assert self.data.count(b"12:piece lengthi") == self.data.count(b"6:pieces") == 1
        at = self.data.index(b"6:pieces")
        end = at + 8 + self.data[at + 8:].index(b":") + 1
        end += int(self.data[at + 8:end - 1])
        data = self.data[:end] + b"7:privatei1e" + self.data[end:]
        s, _ = self.seed(data, self.content)
        root = self.job()
        key = self.add(root, data)
        e = self.start(root, **kw)
        e.session.apply_settings({"download_rate_limit": 300_000})
        self.connect(key, s)

        def leech():
            self.count += 1
            place = self.tmp / f"leech{self.count}"
            place.mkdir()
            session = _native.Session(LOCAL)
            self.seeds.append(session)
            session.add(1, data=data, save_path=str(place))
            session.connect_peer(1, "127.0.0.1", e.session.listen_port())
            return session

        def sent(seconds):
            before = e.session.status(key)["uploaded"]
            end = time.monotonic() + seconds
            self.run_until(lambda: time.monotonic() > end, seconds + 1)
            return e.session.status(key)["uploaded"] - before
        first = leech()
        self.run_until(lambda: e.session.status(key)["uploaded"] > 0, 5)
        while_giving = sent(3)
        first.close()
        s.close()
        # With a download limit, what the giving peer had already sent is read
        # first. Until then it counts as connected.
        t = e.torrents[key]
        self.assertTrue(self.run_until(lambda: not (t.swarm and t.swarm[1]), 15), t.swarm)
        sent(1)
        leech()
        return while_giving, sent(3)

    def test_unhelpful_swarms_get_little_upload(self):
        giving, after = self.serve(unhelpful_upload=1024)
        self.assertGreater(giving, 100_000)
        self.assertLess(after, 20_000)          # 1 KiB/s, and a block that was on its way

    def test_unhelpful_swarms_unlimited_by_default(self):
        giving, after = self.serve()
        self.assertGreater(after, 500_000)

    def test_unhelpful_limit_spares_this_computer(self):
        giving, after = self.serve(unhelpful_upload=1024, limit_loopback=False)
        self.assertGreater(after, 500_000)

    def test_unhelpful_swarms_share_one_limit(self):
        limit = 32 * KiB
        torrents = [self.torrent({f"{n}/a": noise(self.SIZE, 10 + n), f"{n}/b": b"x"}, 64 * KiB) for n in (1, 2)]
        seeds = [self.seed(*t)[0] for t in torrents]
        root = self.job()
        keys = [self.add(root, t[0]) for t in torrents]
        e = self.start(root, unhelpful_upload=limit)
        for key, s in zip(keys, seeds):
            self.connect(key, s)
        self.assertTrue(self.run_until(lambda: e.done, 20))
        for s in seeds:
            s.close()

        def leech(n):
            place = self.tmp / f"leech{n}"
            place.mkdir()
            session = _native.Session(LOCAL)
            self.seeds.append(session)
            session.add(1, data=torrents[n][0], save_path=str(place))
            session.connect_peer(1, "127.0.0.1", e.session.listen_port())

        def sent(seconds):
            before = [e.session.status(k)["uploaded"] for k in keys]
            end = time.monotonic() + seconds
            self.run_until(lambda: time.monotonic() > end, seconds + 1)
            return [e.session.status(k)["uploaded"] - b for k, b in zip(keys, before)]
        self.run_until(lambda: False, 1)
        # one torrent gets all of it, not a share
        leech(0)
        sent(1)
        alone = sent(4)
        self.assertGreater(alone[0], 0.6 * 4 * limit, alone)
        self.assertLess(alone[0], 1.5 * 4 * limit, alone)
        # two get it together
        leech(1)
        sent(1)
        both = sent(4)
        self.assertGreater(min(both), 0, both)
        self.assertGreater(sum(both), 0.6 * 4 * limit, both)
        self.assertLess(sum(both), 1.5 * 4 * limit, both)

    def test_low_upload_limit_does_not_hold_back_downloads(self):
        """Requests wait behind the data that we send to the same peer."""
        mib = 1024 * KiB
        data, content = self.torrent({"A/a": noise(24 * mib, 1), "A/b": b"x"}, 256 * KiB)
        first, second = (self.seed(data, content, {"A/a": x})[0]
                         for x in ([(4 * mib, 24 * mib)], [(0, 4 * mib)]))
        root = self.job()
        key = self.add(root, data)
        with mock.patch.dict(LOCAL, rate_limit_ip_overhead=False):
            e = self.start(root)

        def downloaded():
            return e.session.status(key)["downloaded"]
        self.connect(key, first)
        self.assertTrue(self.run_until(lambda: downloaded() > 3 * mib, 20))
        first.close()
        # now the second peer wants what we have, and has what we want
        e.session.apply_settings({"upload_rate_limit": 5_000})
        self.connect(key, second)
        before = downloaded()
        # (with libtorrent's default: 0.4 MiB in 30 seconds)
        self.assertTrue(self.run_until(lambda: downloaded() - before > 3 * mib, 30), downloaded() - before)

    def test_limits_hold_for_local_peers_too(self):
        self.assertLess(self.download(download_rate_limit=1_000_000), 1_100_000)
        self.assertLess(self.upload(1_000_000), 1_100_000)
        # the comparison that shows it was the limit
        self.assertGreater(self.upload(0), 1_500_000)


class OnTheCommandLine(test_recovery.CommandLine):
    test_whole_story = test_ctrl_c = test_low_limit_on_open_files = None

    def seconds(self, *args):
        self.count += 1
        began = time.monotonic()
        out = self.tw("add", f"dl{self.count}", "a.torrent", "--tracker", self.tracker.url)
        out += self.tw("run", f"dl{self.count}", *self.LOCAL_ARGS, *args)
        return time.monotonic() - began, out

    def test_file_is_used_and_can_be_overridden(self):
        data, content = self.torrent({"A/a": noise(2_000_000, 1), "A/b": b"x"}, 64 * KiB)
        (self.tmp / "a.torrent").write_bytes(data)
        s, _ = self.seed(data, content)
        self.tracker = test_recovery.Tracker()
        self.addCleanup(self.tracker.close)
        self.tracker.peers[Metainfo.from_torrent(data).v1_hash] = [s.listen_port()]

        self.config.parent.mkdir(parents=True)
        self.config.write_text("max_download_speed = 400\nmax_upload_speed = 70\n")
        took, out = self.seconds()
        self.assertGreater(took, 4.5)       # 2 MB at 400 KiB/s
        self.assertIn("speed limits: upload 70 KiB/s, download 400 KiB/s", out)
        took, out = self.seconds("--max-down", "0")
        self.assertLess(took, 4)
        self.assertIn("speed limits: upload 70 KiB/s, download unlimited", out)
        self.assertNotIn("overhead", out)
        self.config.write_text("max_upload_speed = 70\nrate_limit_ip_overhead = false\n")
        self.assertIn("speed limits: upload 70 KiB/s, download unlimited, without protocol overhead",
                      self.seconds()[1])
        other = self.tmp / "other.toml"
        other.write_text("")
        self.assertNotIn("speed limits", self.seconds("--settings", other)[1])

        self.config.write_text("max_download = 400\n")
        last = f"dl{self.count}"
        self.assertIn("unknown setting 'max_download'", self.tw("run", last, code=1))
        self.tw("run", last, "--max-up", "-5", code=2)


if __name__ == "__main__":
    unittest.main()
