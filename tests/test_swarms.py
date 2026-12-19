"""Downloads that no single swarm can finish."""

import http.server
import logging
import os
import sys
import threading
import time
import unittest

from torrentweaver.db import Database
from torrentweaver.engine import STATE_DIR
from torrentweaver.matching import CANDIDATE, DIFFERENT, SAME, SIMILAR
from torrentweaver.metainfo import Metainfo
from torrentweaver.verify import verify

from .swarm import KiB, SwarmCase, noise

if os.environ.get("TW_LOG"):
    logging.basicConfig(level=logging.INFO, format="%(relativeCreated)7d %(message)s")


class Complementary(SwarmCase):
    def setup_two(self, piece_a=256 * KiB, piece_b=64 * KiB, size=6000 * KiB + 123):
        """One big file, two torrents that name and place it differently."""
        movie = noise(size, 1)
        t1, c1 = self.torrent({"Movie/readme.txt": noise(3333, 2), "Movie/movie.mkv": movie}, piece_a)
        t2, c2 = self.torrent({"other-release/film.2024.mkv": movie,
                               "other-release/sample/extra.bin": noise(50_001, 3)}, piece_b)
        third = size // 3
        s1, n1 = self.seed(t1, c1, {"Movie/movie.mkv": [(2 * third, size)]})
        s2, n2 = self.seed(t2, c2, {"other-release/film.2024.mkv": [(0, third)]})
        return movie, t1, t2, s1, s2

    def alone(self, torrent, seed):
        """Control: what one swarm can deliver by itself."""
        self.count += 1
        root = self.job(f"alone{self.count}")
        key = self.add(root, torrent)
        self.start(root)
        self.connect(key, seed)
        self.assertFalse(self.run_until(lambda: self.engine.done, 6))
        part = max(s.ranges.total / s.size for s in self.engine.slots.values() if s.size > 1 << 20)
        self.stop()
        return part

    def test_neither_swarm_is_enough(self):
        movie, t1, t2, s1, s2 = self.setup_two()
        a, b = self.alone(t1, s1), self.alone(t2, s2)
        self.assertLess(a, 0.7)
        self.assertLess(b, 0.7)

        root = self.job()
        k1 = self.add(root, t1)
        k2 = self.add(root, t2, role="contributor")
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())
        self.assertEqual((root / "Movie/movie.mkv").read_bytes(), movie)
        self.assertFalse((root / "other-release").exists())
        got = self.downloaded()
        print(f"\n  alone: {a:.0%} and {b:.0%}; together: 100%; "
              f"downloaded {got / len(movie):.3f}x the file size")
        self.assertLess(got, 1.15 * len(movie))
        self.stop()

        db = Database(root / STATE_DIR / "state.db")
        for r in verify(root, db):
            self.assertEqual(r["failed"], [])
        db.close()

    def check_disk(self, root):
        """Every piece the engine recorded must pass when read back from disk."""
        db = Database(root / STATE_DIR / "state.db")
        try:
            for r in verify(root, db):
                self.assertEqual((r["name"], r["failed"]), (r["name"], []))
                for f in r["files"].values():
                    self.assertIsNot(f["whole_file_hash"], False)
        finally:
            db.close()

    def combine(self, versions, magnets=False, pieces=(256 * KiB, 64 * KiB), aligned=False):
        size = 3000 * KiB + 77
        movie = noise(size, 1)
        first = {"A/movie.mkv": movie, "A/note.txt": noise(99, 6)}
        if not aligned:
            first = dict(reversed(first.items()))
        t1, c1 = self.torrent(first, pieces[0], versions[0])
        t2, c2 = self.torrent({"B/same.mkv": movie, "B/other.bin": noise(70_000, 5)},
                              pieces[1], versions[1])
        s1, _ = self.seed(t1, c1, {"A/movie.mkv": [(2000 * KiB, size - 150 * KiB)]})
        s2, _ = self.seed(t2, c2, {"B/same.mkv": [(0, 1000 * KiB)]})
        root = self.job()
        if magnets:
            k1, k2 = (self.add(root, magnet=self.magnet(t), role=r)
                      for t, r in ((t1, "target"), (t2, "contributor")))
        else:
            k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())
        self.assertEqual((root / "A/movie.mkv").read_bytes(), movie)
        # tiny files on a fast network: allow a few pieces in flight twice
        self.assertLess(self.downloaded(), size + 5 * max(pieces))
        pairs = {(p.status, p.evidence) for p in e.pairs.values()}
        self.stop()
        self.check_disk(root)
        return pairs

    def magnet(self, torrent):
        m = Metainfo.from_torrent(torrent)
        xt = []
        if m.v1_hash:
            xt.append(f"xt=urn:btih:{m.v1_hash.hex()}")
        if m.v2_hash:
            xt.append(f"xt=urn:btmh:1220{m.v2_hash.hex()}")
        return "magnet:?" + "&".join(xt)


class Status(SwarmCase):
    def test_what_the_swarm_holds(self):
        """Only pieces with bytes we still need count."""
        data, content = self.torrent({"A/a": noise(256 * KiB, 1), "A/b": noise(256 * KiB, 2)}, 64 * KiB)
        # a helper with a copy of a, and a file we don't want
        other, other_content = self.torrent({"B/a": noise(256 * KiB, 1), "B/c": noise(200 * KiB, 3)}, 64 * KiB)
        # one peer holds all of a and half of b, the other a's first piece
        first, held = self.seed(data, content, {"A/b": [(128 * KiB, 256 * KiB)]})
        second, _ = self.seed(data, content, {"A/a": [(64 * KiB, 256 * KiB)], "A/b": [(0, 256 * KiB)]})
        unrelated, _ = self.seed(other, other_content)
        self.assertEqual(held, 6)
        root = self.job()
        key = self.add(root, data)
        helper = self.add(root, other, role="contributor")
        e = self.start(root)
        e.session.apply_settings({"download_rate_limit": 20_000})
        self.connect(key, first, second)
        self.connect(helper, unrelated)

        def column(k):
            t = next(t for t in e.snapshot()["torrents"] if t["id"] == k)
            return t["needed"], t["swarm"], t["have"], t["peers"]

        # nobody holds b's second half; whatever we have isn't needed any more
        self.assertTrue(self.run_until(lambda: column(key)[3] == 2 and column(key)[:2] == (
            8 - column(key)[2], 6 - column(key)[2]), 10), column(key))
        self.assertTrue(self.run_until(lambda: column(helper)[3] == 1 and column(helper)[0], 10), column(helper))
        needed, swarm, _, _ = column(helper)
        self.assertLessEqual(needed, 4)     # pieces of B/a only, although its peer has all 8
        self.assertEqual(swarm, needed)
        e.session.apply_settings({"download_rate_limit": 0})
        self.assertTrue(self.run_until(lambda: (root / "A/a").exists(), 20))
        self.assertTrue(self.run_until(lambda: column(helper)[:2] == (0, None), 5), column(helper))

    def test_weak_candidate(self):
        """A file that may be the same counts for the bytes nobody else has."""
        data = noise(256 * KiB, 1)
        t1, c1 = self.torrent({"A/a.bin": data, "A/b.bin": noise(100 * KiB, 2)}, 64 * KiB)
        # (other piece sizes, so that the torrents' hashes can't prove anything)
        t2, c2 = self.torrent({"B/qqqq.dat": data, "B/c.dat": noise(300 * KiB, 3)}, 32 * KiB)
        s1, _ = self.seed(t1, c1, {"A/a.bin": [(192 * KiB, 256 * KiB)]})
        s2, _ = self.seed(t2, c2)
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
        e = self.start(root)
        e.session.apply_settings({"download_rate_limit": 20_000})
        self.connect(k1, s1)
        self.connect(k2, s2)
        pair = next(iter(e.pairs.values()))
        self.assertFalse(pair.linked)
        self.assertTrue(pair.usable)

        def column():
            t = next(t for t in e.snapshot()["torrents"] if t["id"] == k2)
            return t["needed"], t["swarm"]
        # its last two pieces, and nothing of c.dat
        self.assertTrue(self.run_until(lambda: column() == (2, 2), 10), column())

class Versions(Complementary):
    test_neither_swarm_is_enough = None

    def test_v2_with_v2(self):
        self.assertIn((SAME, "same v2 merkle root"), self.combine(("v2", "v2")))

    def test_v1_with_v2(self):
        self.assertEqual({s for s, _ in self.combine(("v1", "v2"))}, {SAME})

    def test_hybrid_with_v1(self):
        self.combine(("hybrid", "v1"))

    def test_v2_with_hybrid(self):
        self.assertIn((SAME, "same v2 merkle root"), self.combine(("v2", "hybrid")))

    def test_same_piece_size(self):
        pairs = self.combine(("v1", "v1"), pieces=(64 * KiB, 64 * KiB), aligned=True)
        self.assertTrue(any("identical piece hashes" in e for _, e in pairs), pairs)

    def test_magnets_v1(self):
        self.combine(("v1", "v1"), magnets=True)

    def test_magnets_v2(self):
        self.combine(("v2", "v2"), magnets=True)

    def test_magnets_v1_and_v2(self):
        self.combine(("v1", "v2"), magnets=True)

    def test_magnets_hybrid_and_v1(self):
        self.combine(("hybrid", "v1"), magnets=True)


class Albums(Complementary):
    """Many files, so pieces straddle file boundaries."""
    test_neither_swarm_is_enough = None

    def test_reordered_and_renamed(self):
        tracks = {i: noise(200_000 + 7919 * i, 100 + i) for i in range(12)}
        art = noise(30_000, 99)
        one = {f"Album/{i:02} - Song {i}.flac": tracks[i] for i in range(12)}
        one["Album/cover.jpg"] = art
        two = {"rip/info.nfo": noise(5000, 98)}
        two |= {f"rip/cd/{chr(97 + i)}_{i * 37}.flac": tracks[i] for i in (7, 2, 11, 0, 5, 9, 1, 3, 10, 4, 8, 6)}
        t1, c1 = self.torrent(one, 128 * KiB)
        t2, c2 = self.torrent(two, 32 * KiB)
        # Each swarm is missing the middle of half the tracks.
        s1, n1 = self.seed(t1, c1, {f"Album/{i:02} - Song {i}.flac": [(90_000, 110_000)]
                                    for i in range(0, 12, 2)})
        s2, n2 = self.seed(t2, c2, {p: [(85_000, 120_000)] for p in two
                                    if p.startswith("rip/cd") and int(p.split("_")[1][:-5]) // 37 % 2})
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 60), e.snapshot())
        for path, data in one.items():
            self.assertEqual((root / path).read_bytes(), data, path)
        total = sum(map(len, one.values()))
        self.assertLess(self.downloaded(), 1.3 * total)
        self.stop()
        self.check_disk(root)

    def test_two_targets_share_storage(self):
        shared, a, b = noise(900_000, 1), noise(80_000, 2), noise(90_000, 3)
        t1, c1 = self.torrent({"X/big.iso": shared, "X/a.txt": a}, 64 * KiB)
        t2, c2 = self.torrent({"Y/b.txt": b, "Y/renamed.iso": shared}, 32 * KiB)
        s1, _ = self.seed(t1, c1)
        s2, _ = self.seed(t2, c2)
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2)
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 30), e.snapshot())
        self.assertEqual((root / "X/big.iso").read_bytes(), shared)
        self.assertEqual((root / "Y/renamed.iso").read_bytes(), shared)
        self.assertTrue((root / "X/big.iso").samefile(root / "Y/renamed.iso"))
        self.assertLess(self.downloaded(), len(shared) + len(a) + len(b) + 6 * 64 * KiB)


class NotTheSame(Complementary):
    test_neither_swarm_is_enough = None

    def test_same_size_different_content(self):
        one, two = noise(700_000, 1), noise(700_000, 2)
        t1, c1 = self.torrent({"A/data.bin": one}, 64 * KiB)
        t2, c2 = self.torrent({"B/data.bin": two}, 32 * KiB)
        s1, _ = self.seed(t1, c1)
        s2, _ = self.seed(t2, c2)
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2)
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())
        self.assertEqual((root / "A/data.bin").read_bytes(), one)
        self.assertEqual((root / "B/data.bin").read_bytes(), two)
        self.assertEqual({p.status for p in e.pairs.values()} & {SAME, SIMILAR}, set())

    def overlapping(self, one, two):
        """Each swarm holds one piece, and neither piece contains the other."""
        piece = 256 * KiB
        t1, c1 = self.torrent({"A/first": noise(piece // 2, 8), "A/f.bin": one}, piece)
        t2, c2 = self.torrent({"B/g.dat": two, "B/x": b"x"}, piece)
        size = len(one)
        s1, n1 = self.seed(t1, c1, {"A/first": [(0, 1)], "A/f.bin": [(piece * 3 // 2, size)]})
        s2, n2 = self.seed(t2, c2, {"B/g.dat": [(0, 1), (2 * piece, size)]})
        self.assertEqual((n1, n2), (1, 1))
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2)
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.run_until(lambda: False, 4)
        (pair,) = e.pairs.values()
        return list(e.slots[e.torrents[k1].slots[1]].ranges), pair

    def test_overlap_is_compared(self):
        f = noise(1_000_000, 1)
        ranges, pair = self.overlapping(f, f)
        self.assertEqual((pair.status, pair.evidence), (SAME, "both verified the same data"))
        self.assertEqual(ranges, [(128 * KiB, 512 * KiB)])      # what the two hold between them

    def test_overlap_that_differs(self):
        f = noise(1_000_000, 1)
        g = f[:300_000] + b"different" + f[300_009:]
        ranges, pair = self.overlapping(f, g)
        self.assertEqual(ranges, [(128 * KiB, 384 * KiB)])
        self.assertNotEqual(pair.status, SAME)
        self.assertTrue(pair.bad.contains(300_000, 300_009))

    def near_identical(self, where, piece_b=32 * KiB):
        """Two versions of a file that differ in a few bytes."""
        one = noise(1_500_000, 1)
        two = bytearray(one)
        two[where:where + 10] = b"CHANGEDTAG"
        two = bytes(two)
        t1, c1 = self.torrent({"A/song.mp3": one}, 64 * KiB)
        t2, c2 = self.torrent({"B/song.mp3": two}, piece_b)
        return one, two, t1, c1, t2, c2

    def test_near_identical_both_wanted(self):
        # Matched early on, found to differ later, and kept apart correctly.
        for where in (5, 800_000, 1_499_000):
            with self.subTest(where=where):
                one, two, t1, c1, t2, c2 = self.near_identical(where)
                s1, _ = self.seed(t1, c1)
                s2, _ = self.seed(t2, c2)
                self.count += 1
                root = self.job(f"job{self.count}")
                k1, k2 = self.add(root, t1), self.add(root, t2)
                e = self.start(root)
                self.connect(k1, s1)
                self.connect(k2, s2)
                self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())
                self.assertEqual((root / "A/song.mp3").read_bytes(), one)
                self.assertEqual((root / "B/song.mp3").read_bytes(), two)
                self.stop()
                self.check_disk(root)

    def test_split_with_commits_in_the_same_batch(self):
        """What was saved before a split went to the old file, also if we hear of it later."""
        class Batches:
            """From the merge on, holds events back until a conflict has company."""
            def __init__(self, engine):
                self.engine, self.store = engine, engine.store
                self.waiting, self.until, self.hit = [], None, False

            def __getattr__(self, name):
                return getattr(self.store, name)

            def pop_events(self):
                self.waiting += self.store.pop_events()
                if self.until is None and len(self.engine.slots) == 1:
                    # no new plan, or it would not fetch the same bytes twice
                    self.until, self.engine.plan_at = time.monotonic() + 5, float("inf")
                exclusive = sys._getframe(2).f_code.co_name == "_exclusive"
                if self.until and not self.hit:
                    first = next((i for i, x in enumerate(self.waiting) if x[0] == "conflict"), None)
                    self.hit = first is not None and any(
                        x[:2] == ("committed", self.waiting[first][1]) for x in self.waiting[first:])
                    if self.hit or time.monotonic() > self.until:
                        self.until, self.engine.plan_at = 0, 0
                    elif not exclusive:
                        return []
                events, self.waiting = self.waiting, []
                return events

        one = noise(1_000_000, 1)
        two = one[:500_000] + b"CHANGEDTAG" + one[500_010:]
        # names without any likeness, so that both are fetched before they are compared
        t1, c1 = self.torrent({"A/qqq.one": one}, 32 * KiB)
        t2, c2 = self.torrent({"B/zzzzzzz.two": two}, 16 * KiB)
        s1, _ = self.seed(t1, c1)
        s2, _ = self.seed(t2, c2)
        for attempt in range(20):
            root = self.job(f"job{attempt}")
            k1, k2 = self.add(root, t1), self.add(root, t2)
            e = self.start(root)
            e.store = batches = Batches(e)
            e.session.apply_settings({"download_rate_limit": 1_500_000})
            self.connect(k1, s1)
            self.connect(k2, s2)
            self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())
            self.assertTrue((root / "A/qqq.one").read_bytes() == one, "first file is damaged")
            self.assertTrue((root / "B/zzzzzzz.two").read_bytes() == two, "second file is damaged")
            self.stop()
            self.check_disk(root)
            if batches.hit:
                return
        self.fail("the situation never came up")

    def test_near_identical_helper(self):
        # The only copy of the missing part is in a slightly different file.
        one, two, t1, c1, t2, c2 = self.near_identical(5)
        s1, _ = self.seed(t1, c1, {"A/song.mp3": [(700_000, 1_000_000)]})
        s2, _ = self.seed(t2, c2)
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())
        self.assertEqual((root / "A/song.mp3").read_bytes(), one)

    def holed(self, hole, piece):
        """A movie, a good helper, and one published from an incomplete
        download, with zeros for what was missing. Only the good helper has
        the last part, in the middle of that hole."""
        movie = noise(4096 * KiB, 1)
        a, b = hole
        bad = movie[:a] + bytes(b - a) + movie[b:]
        t1, c1 = self.torrent({"A/film.mkv": movie}, 32 * KiB)
        t2, c2 = self.torrent({"B/film.mkv": movie}, 512 * KiB)
        t3, c3 = self.torrent({"C/film.mkv": bad}, piece)
        s1, _ = self.seed(t1, c1, {"A/film.mkv": [(1600 * KiB, 1700 * KiB)]})
        first, _ = self.seed(t2, c2, {"B/film.mkv": [(512 * KiB, 4096 * KiB)]})
        last, _ = self.seed(t2, c2, {"B/film.mkv": [(0, 1536 * KiB), (2048 * KiB, 4096 * KiB)]})
        s3, _ = self.seed(t3, c3)
        root = self.job()
        k1 = self.add(root, t1)
        k2, k3 = (self.add(root, t, role="contributor") for t in (t2, t3))
        e = self.start(root)
        pairs = {frozenset((x[0], y[0])): p for (x, y), p in e.pairs.items()}
        return movie, root, e, (k1, k2, k3), (s1, first, last, s3), pairs

    def test_holes_are_blamed_on_the_right_torrent(self):
        for piece, hole in ((64, (1024, 2560)), (1024, (1100, 1950))):
            with self.subTest(piece=piece):
                self.tearDown()
                self.setUp()
                movie, root, e, (k1, k2, k3), (s1, first, last, s3), pairs = \
                    self.holed([x * KiB for x in hole], piece * KiB)
                # the good helper joins the one with the hole before we know better
                self.connect(k2, first)
                self.connect(k3, s3)
                self.run_until(lambda: False, 4)
                self.connect(k1, s1)
                self.run_until(lambda: False, 3)
                self.connect(k2, last)
                ok = self.run_until(lambda: e.done, 20)
                self.assertTrue(ok, (e.pairs, e.unsourced))
                self.assertNotIn(pairs[frozenset((k1, k2))].status, (SIMILAR, DIFFERENT), e.pairs)
                self.assertEqual(pairs[frozenset((k1, k3))].status, SIMILAR)
                self.assertEqual((root / "A/film.mkv").read_bytes(), movie)
                self.stop()
                self.check_disk(root)

    def test_holes_are_not_asked_for(self):
        """The hashes tell which pieces are only zeros. They are no use to a file that has data there."""
        movie = noise(2048 * KiB, 1)
        hole = 512 * KiB, 1536 * KiB
        t1, c1 = self.torrent({"A/film.mkv": movie}, 32 * KiB)
        t2, c2 = self.torrent({"B/film.mkv": movie[:hole[0]] + bytes(1024 * KiB) + movie[hole[1]:]}, 128 * KiB)
        s1, _ = self.seed(t1, c1, {"A/film.mkv": [(256 * KiB, 1700 * KiB)]})
        s2, _ = self.seed(t2, c2)
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        slot = e.slots[e.torrents[k1].slots[0]]
        self.assertTrue(self.run_until(lambda: slot.ranges.total == 1024 * KiB, 20), list(slot.ranges))
        self.run_until(lambda: False, 2)
        self.assertEqual(list(slot.ranges), [(0, hole[0]), (hole[1], 2048 * KiB)])
        helper = e.torrents[k2]
        self.assertEqual(len(helper.meta.zero_pieces), 8)
        self.assertFalse([p for p in helper.meta.zero_pieces if helper.have[p] or helper.priorities[p]])
        self.assertIn(helper.swarm, (None, (0, 0)))     # the zeros don't count as available
        (pair,) = e.pairs.values()
        self.assertEqual((pair.status, pair.holed), (SIMILAR, pair.a if pair.a[0] == k2 else pair.b))

    def test_holes_do_not_make_files_different(self):
        one, two = noise(700_000, 1), noise(700_000, 2)
        t1, _ = self.torrent({"A/data.bin": one}, 64 * KiB)
        t2, _ = self.torrent({"B/data.bin": two}, 32 * KiB)
        root = self.job()
        self.add(root, t1), self.add(root, t2)
        e = self.start(root)
        (pair,) = e.pairs.values()
        for n in range(100):
            e._contradicts(pair, n * 5000, n * 5000 + 5000, pair.b)
        self.assertEqual((pair.status, pair.usable, pair.linked), (CANDIDATE, True, False))
        for n in range(100):
            e._contradicts(pair, n * 5000, n * 5000 + 5000)
        self.assertEqual(pair.status, DIFFERENT)        # other differences do

    def test_saved_verdicts_are_checked_again(self):
        """Earlier versions could blame a file for what another one had."""
        for judged in (False, True):
            with self.subTest(judged=judged):
                self.tearDown()
                self.setUp()
                movie, t1, t2, s1, s2 = self.setup_two()
                root = self.job()
                k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
                self.start(root)
                self.stop()
                db = Database(root / STATE_DIR / "state.db")
                db.conn.execute("UPDATE pairs SET status='different', failed=12, bad=?, evidence='12 samples differ'",
                                (f"[[0, {len(movie)}]]",))
                if not judged:
                    db.conn.execute("DELETE FROM meta WHERE key='judgement'")
                db.close()
                e = self.start(root)
                self.connect(k1, s1)
                self.connect(k2, s2)
                # (a verdict of this version stands)
                self.assertEqual(self.run_until(lambda: e.done, 4 if judged else 30), not judged, e.pairs)

    def test_zeros_prove_nothing(self):
        # Different disk images that share a long run of zeros.
        one = noise(300_000, 1) + bytes(600_000) + noise(300_000, 2)
        two = noise(300_000, 3) + bytes(600_000) + noise(300_000, 4)
        t1, c1 = self.torrent({"A/disk.img": one}, 64 * KiB)
        t2, c2 = self.torrent({"B/disk.img": two}, 32 * KiB)
        s1, _ = self.seed(t1, c1)
        s2, _ = self.seed(t2, c2)
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2)
        e = self.start(root)
        self.connect(k1, s1)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())
        self.assertEqual((root / "A/disk.img").read_bytes(), one)
        self.assertEqual((root / "B/disk.img").read_bytes(), two)
        self.assertNotIn(SAME, {p.status for p in e.pairs.values()})


class BadConditions(Complementary):
    test_neither_swarm_is_enough = None

    def test_lying_peer(self):
        """A seed whose data went bad after its own check."""
        size = 2_000_000
        movie = noise(size, 1)
        t1, c1 = self.torrent({"A/m.mkv": movie}, 128 * KiB)
        t2, c2 = self.torrent({"B/n.mkv": movie}, 32 * KiB)
        liar, _ = self.seed(t1, c1)
        with open(self.tmp / f"seed{self.count}" / "A/m.mkv", "r+b") as f:
            f.seek(600_000)
            f.write(noise(900_000, 666))
        honest, _ = self.seed(t2, c2, {"B/n.mkv": [(0, 400_000)]})
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
        e = self.start(root)
        self.connect(k1, liar)
        self.connect(k2, honest)
        ok = self.run_until(lambda: e.done, 60)
        snap = e.snapshot()
        for s in e.slots.values():      # whatever happened, nothing bad got in
            for a, b in s.ranges:
                self.assertEqual(e.store.read_slot(s.id, a, b - a), movie[a:b])
        self.assertTrue(ok, snap)
        self.assertEqual((root / "A/m.mkv").read_bytes(), movie)

    def test_stalled_swarm_is_replaced(self):
        size = 1_500_000
        movie = noise(size, 1)
        t1, c1 = self.torrent({"A/m.mkv": movie}, 64 * KiB)
        t2, c2 = self.torrent({"B/m.mkv": movie}, 64 * KiB)
        # connected, has everything, and never lets us download
        slow, _ = self.seed(t1, c1, settings={"unchoke_slots_limit": 0, "allowed_fast_set_size": 0,
                                              "num_optimistic_unchoke_slots": 0})
        root = self.job()
        k1, k2 = self.add(root, t1), self.add(root, t2, role="contributor")
        e = self.start(root, stall_after=2)
        self.connect(k1, slow)
        self.run_until(lambda: False, 1)
        good, _ = self.seed(t2, c2)
        self.connect(k2, good)
        self.assertTrue(self.run_until(lambda: e.done, 40), e.snapshot())

    def test_late_arrival(self):
        """Bytes nobody has are fetched as soon as somebody shows up."""
        movie, t1, t2, s1, s2 = self.setup_two(size=3000 * KiB)
        root = self.job()
        k1 = self.add(root, t1)
        e = self.start(root)
        self.connect(k1, s1)
        self.run_until(lambda: False, 4)
        self.assertGreater(e.unsourced, 500_000)
        k2 = self.add(root, t2, role="contributor")     # added while running
        self.run_until(lambda: k2 in e.torrents, 5)
        self.connect(k2, s2)
        self.assertTrue(self.run_until(lambda: e.done, 30), e.snapshot())

    def test_three_swarms(self):
        size = 3_000_000
        movie = noise(size, 1)
        root = self.job()
        seeds = []
        for i, piece in enumerate((256, 128, 32)):
            files = {f"T{i}/pad{i}": noise(10_000 * i + 1, 50 + i), f"T{i}/m.mkv": movie}
            t, c = self.torrent(files, piece * KiB)
            keep = (i * size // 3 - 200_000, (i + 1) * size // 3 + 200_000)
            s, _ = self.seed(t, c, {f"T{i}/m.mkv": [(0, max(0, keep[0])), (min(size, keep[1]), size)]})
            seeds.append((self.add(root, t, role="target" if i == 0 else "contributor"), s))
        e = self.start(root)
        for k, s in seeds:
            self.connect(k, s)
        self.assertTrue(self.run_until(lambda: e.done, 60), e.snapshot())
        self.assertEqual((root / "T0/m.mkv").read_bytes(), movie)

    def test_web_seed(self):
        """A torrent without peers still contributes through its web seed."""
        size = 2_000_000
        movie = noise(size, 1)
        t1, c1 = self.torrent({"A/m.mkv": movie}, 128 * KiB)
        s1, _ = self.seed(t1, c1, {"A/m.mkv": [(900_000, size)]})
        web = self.tmp / "www"
        (web / "B").mkdir(parents=True)
        (web / "B/n.mkv").write_bytes(movie)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ranged_handler(web))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        from torrentweaver import _native
        t2 = _native.create_torrent(str(web), [("B/n.mkv", size)], 64 * KiB, "v1", [],
                                    [f"http://127.0.0.1:{server.server_port}/"])
        root = self.job()
        k1 = self.add(root, t1)
        self.add(root, t2, role="contributor")
        e = self.start(root)
        e.session.apply_settings({"ssrf_mitigation": False})
        self.connect(k1, s1)
        self.assertTrue(self.run_until(lambda: e.done, 60), e.snapshot())
        self.assertEqual((root / "A/m.mkv").read_bytes(), movie)


def ranged_handler(base):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            data = (base / self.path.lstrip("/")).read_bytes()
            a, b = self.headers["Range"].split("=")[1].split("-")
            a, b = int(a), min(int(b), len(data) - 1)
            self.send_response(206)
            self.send_header("Content-Length", str(b - a + 1))
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
            self.end_headers()
            self.wfile.write(data[a:b + 1])

        def log_message(self, *a):
            pass
    return Handler


if __name__ == "__main__":
    unittest.main()
