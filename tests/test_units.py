"""The parts that can be tested without a network."""

import hashlib
import os
import random
import time
import unittest

from torrentweaver import _native
from torrentweaver.matching import CANDIDATE, SAME, SIMILAR, find_pairs
from torrentweaver.metainfo import BLOCK, Metainfo, merkle_root
from torrentweaver.planner import Plan, Source, Want
from torrentweaver.ranges import RangeSet

from .swarm import KiB, SwarmCase, noise


def bencode(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, (bytes, str)):
        x = x.encode() if isinstance(x, str) else x
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(x[k]) for k in sorted(x)) + b"e"


def fake(piece_length, files, name="t"):
    """A v1 torrent with made-up hashes. files: [(path, size)]"""
    total = sum(n for _, n in files)
    num = -(-total // piece_length)
    out, offset = [], 0
    for path, n in files:
        out.append((path.encode(), offset, n, False, None))
        offset += n
    return Metainfo(dict(
        name=name.encode(), piece_length=piece_length, num_pieces=num, total_size=total, private=False,
        info_hash_v1=hashlib.sha1(name.encode()).digest(), info_hash_v2=None,
        piece_hashes=random.Random(name).randbytes(20 * min(num, 1000)) + bytes(20 * max(0, num - 1000)),
        info=b"", files=out))


class Ranges(unittest.TestCase):
    def test_against_plain_sets(self):
        rnd = random.Random(1)
        for _ in range(300):
            r, model = RangeSet(), set()
            for _ in range(40):
                a = rnd.randrange(60)
                b = a + rnd.randrange(15)
                if rnd.random() < 0.6:
                    new = r.add(a, b)
                    self.assertEqual({i for x, y in new for i in range(x, y)}, set(range(a, b)) - model)
                    model |= set(range(a, b))
                else:
                    r.remove(a, b)
                    model -= set(range(a, b))
                self.assertEqual({i for x, y in r for i in range(x, y)}, model)
                self.assertEqual(r.total, len(model))
                pieces = list(r)
                self.assertTrue(all(x < y for x, y in pieces))
                self.assertTrue(all(p[1] < q[0] for p, q in zip(pieces, pieces[1:])))
                a = rnd.randrange(60)
                b = a + rnd.randrange(15)
                self.assertEqual(r.contains(a, b), set(range(a, b)) <= model)
                self.assertEqual({i for x, y in r.inside(a, b) for i in range(x, y)}, set(range(a, b)) & model)
                self.assertEqual({i for x, y in r.outside(a, b) for i in range(x, y)}, set(range(a, b)) - model)


class Planner(unittest.TestCase):
    def source(self, key, meta, available):
        return Source(key, meta, bytearray(meta.num_pieces), available)

    def test_random_plans_are_complete_and_minimal(self):
        rnd = random.Random(2)
        for _ in range(300):
            size = rnd.randint(1, 2000)
            members = []
            for key in range(rnd.randint(1, 4)):
                before = rnd.randrange(300)
                m = fake(rnd.choice([64, 100, 256]), [("x", before), ("f", size), ("y", rnd.randrange(300))], f"t{key}")
                s = self.source(key, m, [rnd.choice([0, 0, 1, 2]) for _ in range(m.num_pieces)])
                members.append((s, m.files[1]))
            plan = Plan()
            (unsourced,) = plan.add([Want([(0, size)], members)])
            picks = plan.finish()

            def reach(choose):
                out = RangeSet()
                for s, f in members:
                    for p in s.meta.pieces(f):
                        if s.availability[p] and choose(s.key, p):
                            out.add(*s.meta.piece_range(f, p))
                return out
            everything = reach(lambda k, p: True)
            chosen = {(k, p) for k, ps in picks.items() for p in ps}
            self.assertEqual(reach(lambda k, p: (k, p) in chosen), everything)
            self.assertEqual(RangeSet(unsourced), RangeSet(everything.outside(0, size)))
            for drop in chosen:     # no pick that others make unnecessary
                s = members[drop[0]][0]
                if s.availability[drop[1]]:
                    rest = reach(lambda k, p: (k, p) in chosen - {drop})
                    self.assertNotEqual(rest, everything)

    def test_rare_pieces_come_first(self):
        a, b = fake(100, [("f", 1000)], "a"), fake(100, [("f", 1000)], "b")
        sa = self.source(0, a, [5] * 5 + [0] * 5)
        sb = self.source(1, b, [5] * 4 + [1] * 6)
        plan = Plan()
        plan.add([Want([(0, 1000)], [(sa, a.files[0]), (sb, b.files[0])])])
        picks = plan.finish()
        self.assertTrue(all(picks[1][p] == 7 for p in range(5, 10)))   # one copy anywhere
        common = [prio for k in picks for p, prio in picks[k].items() if p < 5]
        self.assertLess(max(common), 7)

    def test_big_torrents(self):
        size = 50 << 30
        a, b = fake(4 << 20, [("f", size), ("n", 10)], "a"), fake(1 << 20, [("n", 10), ("f", size)], "b")
        rnd = random.Random(3)
        sa = self.source(0, a, [rnd.randrange(3) for _ in range(a.num_pieces)])
        sb = self.source(1, b, [rnd.randrange(3) for _ in range(b.num_pieces)])
        t = time.monotonic()
        plan = Plan()
        plan.add([Want([(0, size)], [(sa, a.files[0]), (sb, b.files[1])])])
        plan.finish()
        took = time.monotonic() - t
        print(f"\n  planned 50 GiB, {a.num_pieces} + {b.num_pieces} pieces, in {took:.2f}s")
        self.assertLess(took, 10)


class Matching(SwarmCase):
    def metas(self, one, two, p1=32 * KiB, p2=32 * KiB, v1="v1", v2="v1"):
        return [Metainfo.from_torrent(self.torrent(f, p, v)[0]) for f, p, v in ((one, p1, v1), (two, p2, v2))]

    def statuses(self, a, b):
        return {(a.files[p.a[1]].path.split("/")[-1], b.files[p.b[1]].path.split("/")[-1]): p.status
                for p in find_pairs(1, a, 2, b)}

    def test_aligned_v1(self):
        x, y = noise(200_000, 1), noise(200_000, 2)
        z = x[:100_000] + y[100_000:]
        self.assertEqual(self.statuses(*self.metas({"A/x": x, "A/pad": b"1"}, {"B/z": z, "B/q": b"2"})),
                         {("x", "z"): SIMILAR, ("pad", "q"): CANDIDATE})
        self.assertEqual(self.statuses(*self.metas({"A/x": x, "A/p": b"12"}, {"B/z": x, "B/q": b"2"})),
                         {("x", "z"): SAME})
        self.assertEqual(self.statuses(*self.metas({"A/x": x, "A/p": b"12"}, {"B/y": y, "B/q": b"2"})), {})

    def test_v2_roots_ignore_piece_size(self):
        x, y = noise(200_000, 1), noise(200_000, 2)
        a, b = self.metas({"A/one": x, "A/two": y}, {"B/three": y, "B/four": x}, 16 * KiB, 256 * KiB, "v2", "hybrid")
        self.assertEqual(self.statuses(a, b), {("one", "four"): SAME, ("two", "three"): SAME})

    def test_thousands_of_equal_sizes(self):
        files = [(f"d/{i:05}.dat", 1000) for i in range(5000)]
        a, b = fake(4096, files, "a"), fake(8192, [("x", 5)] + files[::-1], "b")
        t = time.monotonic()
        pairs = find_pairs(1, a, 2, b)
        self.assertLess(time.monotonic() - t, 5)
        self.assertEqual(len(pairs), 5000)
        self.assertTrue(all(a.files[p.a[1]].path == b.files[p.b[1]].path for p in pairs))


class Hashes(SwarmCase):
    def test_every_version(self):
        rnd = random.Random(5)
        for version in ("v1", "v2", "hybrid"):
            for _ in range(12):
                files = {f"T/{i}": rnd.randbytes(rnd.choice([0, 1, 16384, 16385, 50_000, 131_072, 300_001]))
                         for i in range(rnd.randint(2, 6))}
                if not any(files.values()):
                    continue
                m = Metainfo.from_torrent(self.torrent(files, rnd.choice([16, 32, 128]) * KiB, version)[0])
                for p in range(m.num_pieces):
                    size = min(m.piece_length, m.total_size - p * m.piece_length)
                    data, used = bytearray(size), 0
                    for f, off, n in m.segments(p):
                        at = f.offset + off - p * m.piece_length
                        data[at:at + n] = files[f.path][off:off + n]
                        used = at + n

                    def check():
                        return m.check(p, hashlib.sha1(data).digest(),
                                       [hashlib.sha256(data[i:min(i + BLOCK, used)]).digest()
                                        for i in range(0, used, BLOCK)])
                    self.assertTrue(check(), (version, p))
                    if used:
                        data[rnd.randrange(used)] ^= 1
                        self.assertFalse(check(), (version, p))

    def test_merkle_root(self):
        h = lambda b: hashlib.sha256(b).digest()
        a, b, c, zero = h(b"a"), h(b"b"), h(b"c"), bytes(32)
        self.assertEqual(merkle_root([a]), a)
        self.assertEqual(merkle_root([a, b, c]), h(h(a + b) + h(c + zero)))
        self.assertEqual(merkle_root([a], 4), h(h(a + zero) + h(zero + zero)))


class Hostile(SwarmCase):
    def test_paths_cannot_escape(self):
        bodies = [noise(50_000, i) for i in range(4)]
        paths = [["..", "..", "evil1"], ["/etc", "evil2"], [".torrentweaver", "state.db"], ["a/../../evil3"]]
        blob = b"".join(bodies)
        info = {"name": "..", "piece length": 32 * KiB,
                "pieces": b"".join(hashlib.sha1(blob[i:i + 32 * KiB]).digest() for i in range(0, len(blob), 32 * KiB)),
                "files": [{"length": len(b), "path": p} for b, p in zip(bodies, paths)]}
        data = bencode({"info": info})
        m = Metainfo.from_torrent(data)
        base = self.tmp / "evil"
        for f, body in zip(m.payload_files, bodies):
            self.assertNotIn("..", f.path.split("/"))
            self.assertFalse(f.path.startswith("/"))
            (base / f.path).parent.mkdir(parents=True, exist_ok=True)
            (base / f.path).write_bytes(body)
        ses, _ = self.seed(data, base)
        root = self.job()
        key = self.add(root, data)
        before = {p for p in self.tmp.rglob("*") if root not in p.parents}
        e = self.start(root)
        self.connect(key, ses)
        self.assertTrue(self.run_until(lambda: e.done, 20), e.snapshot())
        for s in e.slots.values():
            path = (root / s.path).resolve()
            self.assertIn(root.resolve(), path.parents)
            self.assertNotIn(".torrentweaver", path.relative_to(root.resolve()).parts[:1])
        self.assertEqual(before, {p for p in self.tmp.rglob("*") if root not in p.parents})

    def test_garbage_is_refused(self):
        good, _ = self.torrent({"T/a": noise(100_000, 1), "T/b": b"x"}, 32 * KiB)
        rnd = random.Random(6)
        for bad in (b"", b"d", b"le", os.urandom(500), good[:-50], bencode({"info": {}})):
            with self.assertRaises(ValueError):
                Metainfo.from_torrent(bad)
        for _ in range(500):
            data = bytearray(good)
            data[rnd.randrange(len(data))] = rnd.randrange(256)
            try:
                Metainfo.from_torrent(bytes(data))
            except ValueError:
                pass
        for bad in ("magnet:", "magnet:?xt=urn:btih:zz", "http://example.invalid/"):
            with self.assertRaises(ValueError):
                _native.parse_magnet(bad)


if __name__ == "__main__":
    unittest.main()
