"""Finding, keeping and calling back the peers that have what we need."""

from unittest import mock

from torrentweaver import _native, engine
from torrentweaver.db import Database
from torrentweaver.engine import STATE_DIR

from .swarm import LOCAL, KiB, SwarmCase, noise


class Peers(SwarmCase):
    SIZE = 2_000_000

    def setUp(self):
        super().setUp()
        for name, value in {"PEER_SCAN": 0.2, "CALL_ROUND": 0.5, "CALL_GAP": 1.0, "PROBE_WAIT": 2.0}.items():
            p = mock.patch.object(engine, name, value)
            p.start()
            self.addCleanup(p.stop)

    def files(self, n):
        return self.torrent({f"{n}/a": noise(self.SIZE, n), f"{n}/b": b"x"}, 64 * KiB)

    def start(self, root, **kw):
        """Downloads too slow to finish before the test does."""
        e = super().start(root, **kw)
        e.session.apply_settings({"download_rate_limit": 50_000})
        return e

    def test_peers_with_needed_pieces_are_called_after_a_restart(self):
        torrent = self.files(1)
        s = self.seed(*torrent)[0]
        root = self.job()
        key = self.add(root, torrent[0])
        e = self.start(root)
        self.connect(key, s)
        where = (key, "127.0.0.1", s.listen_port())
        self.assertTrue(self.run_until(lambda: where in e.holders, 10))
        self.assertEqual(e.holders[where].held, e.holders[where].sole)
        self.assertEqual(e.snapshot()["holders"]["connected"], 1)
        self.stop()
        # libtorrent's own memory of peers is not what is tested
        db = Database(root / STATE_DIR / "state.db")
        db.conn.execute("UPDATE torrents SET resume=NULL")
        db.close()
        e = self.start(root)
        self.assertEqual(e.snapshot()["holders"]["away"], 0)     # nothing known to be needed yet
        self.assertTrue(self.run_until(lambda: e.session.peers(key), 10))

    def test_peers_that_left_are_called_until_they_return(self):
        torrent = self.files(1)
        s = self.seed(*torrent)[0]
        port = s.listen_port()
        key = self.add(root := self.job(), torrent[0])
        e = self.start(root)
        self.connect(key, s)
        where = (key, "127.0.0.1", port)
        self.assertTrue(self.run_until(lambda: where in e.holders, 10))
        s.close()
        self.assertTrue(self.run_until(lambda: e.holders[where].calls > 2, 10))
        self.assertEqual(e.snapshot()["holders"], {"connected": 0, "away": 1, "tried": 0, "found": 0})
        e.holders[where].calls = 5000           # weeks later
        self.seed(*torrent, settings={"listen_interfaces": f"127.0.0.1:{port}"})
        self.assertTrue(self.run_until(lambda: e.session.peers(key), 10))
        self.assertTrue(self.run_until(lambda: e.holders[where].calls == 0, 5))

    def test_peers_without_anything_needed_are_forgotten(self):
        data, content = self.torrent({"A/a": noise(self.SIZE, 1), "A/b": noise(self.SIZE, 2)}, 64 * KiB)
        half, _ = self.seed(data, content, {"A/b": [(0, self.SIZE)]})
        key = self.add(root := self.job(), data)
        e = self.start(root)
        e.session.apply_settings({"download_rate_limit": 1_000_000})
        self.connect(key, half)
        self.assertTrue(self.run_until(lambda: e.holders, 10))
        self.assertTrue(self.run_until(lambda: not e.holders, 10))
        self.assertTrue(e.torrents[key].needed)
        self.assertEqual(len(e.session.peers(key)), 1)

    def two_torrents(self, private=False, has_both=True):
        one, two = self.files(1), self.files(2)
        if private:
            two = self.private(two[0]), two[1]
        s = self.seed(*one)[0]
        if has_both:
            s.add(2, data=two[0], save_path=str(two[1]))
            self.wait(lambda: s.status(2)["state"] == "seeding", 20)
        root = self.job()
        keys = [self.add(root, x[0]) for x in (one, two)]
        e = self.start(root)
        self.connect(keys[0], s)
        return e, keys

    def test_peers_are_tried_in_the_other_swarms(self):
        e, keys = self.two_torrents()
        self.assertTrue(self.run_until(lambda: e.probe_stats == [1, 1], 10), e.probe_stats)
        self.assertEqual(len(e.session.peers(keys[1])), 1)
        self.assertTrue(self.run_until(lambda: len(e.holders) == 2, 5))

    def test_peers_that_lack_the_torrent_are_tried_once(self):
        e, keys = self.two_torrents(has_both=False)
        self.assertTrue(self.run_until(lambda: e.probing, 10))
        self.assertEqual(e.session.status(keys[1])["known_peers"], 1)
        self.assertTrue(self.run_until(lambda: not e.probing, 10))
        self.run_until(lambda: False, 1)
        self.assertEqual(e.session.status(keys[1])["known_peers"], 0)
        self.assertEqual(e.probe_stats, [1, 0])

    def test_private_torrents_keep_to_their_swarms(self):
        e, keys = self.two_torrents(private=True)
        self.assertTrue(self.run_until(lambda: e.holders, 10))
        self.run_until(lambda: False, 2)
        self.assertEqual(e.probe_stats, [0, 0])
        self.assertEqual(e.session.status(keys[1])["known_peers"], 0)

    def test_known_peers_are_not_probes(self):
        e, keys = self.two_torrents(has_both=False)
        self.assertTrue(self.run_until(lambda: e.torrents[keys[0]].scan, 10))
        port = e.torrents[keys[0]].scan[0][1]
        e.probed.clear()
        for where in list(e.probing):
            e.session.forget_peer(*where)
        e.probing.clear()
        e.session.connect_peer(keys[1], "127.0.0.1", port)      # as from a tracker
        self.assertIs(e.session.try_peer(keys[1], "127.0.0.1", port), False)
        e.session.forget_peer(keys[1], "127.0.0.1", port)
        self.assertEqual(e.session.status(keys[1])["known_peers"], 1)

    def test_the_only_holder_survives_the_connection_limit(self):
        """At the limit, a new peer of one torrent replaces one of the torrent with the most."""
        torrents = [(self.private(d), base) for d, base in (self.files(1), self.files(2))]
        root = self.job()
        key, other = (self.add(root, d) for d, _ in torrents)
        e = self.start(root)
        e.session.apply_settings({"connections_limit": 8})
        s = self.seed(*torrents[0])[0]
        self.connect(key, s)
        port = s.listen_port()
        self.assertTrue(self.run_until(lambda: e.holders, 10))
        self.run_until(lambda: False, 0.5)

        def leech(data):
            self.count += 1
            place = self.tmp / f"leech{self.count}"
            place.mkdir()
            session = _native.Session(LOCAL)
            self.seeds.append(session)
            session.add(1, data=data, save_path=str(place))
            session.connect_peer(1, "127.0.0.1", e.session.listen_port())
        for _ in range(7):
            leech(torrents[0][0])
        self.assertTrue(self.run_until(lambda: len(e.session.peers(key)) == 8, 10))
        for _ in range(16):
            leech(torrents[1][0])
            self.run_until(lambda: False, 0.2)
            self.assertIn(("127.0.0.1", port), e.session.peers(key))
        self.assertLess(len(e.session.peers(key)), 8)       # others did have to go
        self.assertTrue(e.session.peers(other))

    def test_dht_is_asked_more_often_only_where_pieces_are_missing(self):
        one, two = self.files(1), self.files(2)
        root = self.job()
        keys = [self.add(root, x[0]) for x in (one, two)]
        e = self.start(root)
        self.connect(keys[0], self.seed(*one)[0])
        self.assertTrue(self.run_until(lambda: e.holders, 10))
        real = e.session
        e.session = mock.Mock(wraps=real)
        e._dht_round()
        self.assertEqual(e.session.dht_announce.call_args_list, [mock.call(keys[1])])
        e.session = real
