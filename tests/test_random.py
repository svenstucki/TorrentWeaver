"""Random torrents and swarms, checked against what is theoretically possible.

TW_ROUNDS and TW_SEED choose how many cases run and where they start.
"""

import os
import random
import unittest

from torrentweaver import _native
from torrentweaver.metainfo import BLOCK, Metainfo
from torrentweaver.ranges import RangeSet

from .swarm import KiB, SwarmCase
from .test_swarms import Complementary


def name(path):
    return path.split("/")[-1]


def held(meta, idx, availability):
    """Bytes of a file inside pieces that a swarm holds."""
    out = RangeSet()
    f = meta.files[idx]
    for p in meta.pieces(f):
        if availability[p]:
            out.add(*meta.piece_range(f, p))
    return out


class RandomSwarms(Complementary):
    test_neither_swarm_is_enough = None

    def test_random(self):
        first = int(os.environ.get("TW_SEED", 1))
        for n in range(first, first + int(os.environ.get("TW_ROUNDS", 8))):
            with self.subTest(seed=n):
                self.tearDown()
                self.setUp()
                self.one_round(n)

    def test_holes(self):
        """Helpers made from incomplete downloads must not spoil the good ones."""
        first = int(os.environ.get("TW_SEED", 1))
        for n in range(first, first + int(os.environ.get("TW_ROUNDS", 6))):
            with self.subTest(seed=n):
                self.tearDown()
                self.setUp()
                self.holes_round(n)

    def holes_round(self, n):
        rnd = random.Random(n)
        files = {x: rnd.randbytes(rnd.randint(1_000_000, 3_000_000)) for x in ("one.mkv", "two.mkv")}
        good, bad = rnd.randint(2, 3), rnd.randint(1, 2)
        unit = rnd.choice([16, 64, 256]) * KiB      # pieces of the torrent the holes come from
        torrents, held_by_good = [], {x: RangeSet() for x in files}
        for t in range(good + bad):
            mine = dict(files)
            if t >= good:
                for file, data in files.items():
                    data = bytearray(data)
                    for at in range(-rnd.randrange(unit), len(data), unit):
                        if rnd.random() < 0.3:
                            x, y = max(at, 0), min(at + unit, len(data))
                            data[x:y] = bytes(y - x)
                    mine[file] = bytes(data)
            mine = {f"T{t}/{x}": data for x, data in mine.items()}
            if rnd.random() < 0.5:
                mine = {f"T{t}/info.txt": rnd.randbytes(rnd.randint(1, 50_000)), **mine}
            data, base = self.torrent(mine, rnd.choice([32, 64, 256, 512]) * KiB)
            meta = Metainfo.from_torrent(data)
            lacking = {}
            for path, body in mine.items():
                if rnd.random() < 0.8:
                    a = rnd.randrange(len(body))
                    lacking[path] = [(a, min(len(body), a + rnd.randrange(len(body)) // 2 + 1))]
            if t < good:
                for f in meta.payload_files:
                    if name(f.path) in files:
                        have = [not any(RangeSet(lacking.get(g.path, [])).inside(a, a + size)
                                        for g, a, size in meta.segments(p)) for p in range(meta.num_pieces)]
                        held_by_good[name(f.path)].update(held(meta, f.index, have))
            torrents.append((data, base, lacking))
        order = list(range(len(torrents)))
        rnd.shuffle(order)
        root = self.job()
        keys = {}
        for t in order:
            keys[t] = self.add(root, torrents[t][0], role="target" if t == 0 else "contributor")
        sessions = {}
        for t in order:
            try:
                sessions[t], _ = self.seed(*torrents[t])
            except AssertionError:
                sessions[t] = self.seeds[-1]
        e = self.start(root, stall_after=3)
        for t in order:     # not all at once, so that any of them can come first
            self.connect(keys[t], sessions[t])
            self.run_until(lambda: False, rnd.choice([0, 0.5, 1.5]))

        wanted = {name(f.path): f for f in e.torrents[keys[0]].meta.payload_files if name(f.path) in files}

        def missing():
            return {x: [r for a, b in held_by_good[x] for r in
                        e.slots[e.torrents[keys[0]].slots[f.index]].ranges.outside(a, b)] for x, f in wanted.items()}
        self.run_until(lambda: not any(missing().values()), 40)
        self.assertFalse(any(missing().values()), (n, missing(), e.pairs))
        for x, f in wanted.items():
            slot = e.slots[e.torrents[keys[0]].slots[f.index]]
            for a, b in slot.ranges:
                self.assertTrue(e.store.read_slot(slot.id, a, b - a) == files[x][a:b], (n, x))
        fine = {keys[t] for t in range(good)}
        wrong = [p for p in e.pairs.values() if p.status in ("similar", "different")
                 and {p.a[0], p.b[0]} <= fine and name(e._label(p.a)) == name(e._label(p.b))]
        print(f"  seed {n}: {good} good, {bad} with holes; "
              + ("; ".join(map(str, wrong)) or "no good ones marked as different"))
        self.assertFalse(wrong)

    def one_round(self, n):
        rnd = random.Random(n)
        contents = []
        for i in range(rnd.randint(1, 6)):
            kind = rnd.random()
            size = rnd.choice([0, 1, 100, 16384, 70_000]) if kind < 0.3 else rnd.randint(1, 900_000)
            contents.append(rnd.randbytes(size) if rnd.random() < 0.9 else bytes(size))

        root = self.job()
        torrents = []
        for t in range(rnd.randint(2, 4)):
            chosen = [i for i in range(len(contents)) if t == 0 or rnd.random() < 0.8]
            rnd.shuffle(chosen)
            files, names = {}, []
            if rnd.random() < 0.5:
                files[f"T{t}/extra{t}.txt"] = rnd.randbytes(rnd.randint(1, 50_000))
            for i in chosen:
                names.append((f"T{t}/{rnd.choice('abc')}/{rnd.randrange(10**6)}.{i}", i))
                files[names[-1][0]] = contents[i]
                if rnd.random() < 0.1:
                    files[f"T{t}/x{i}.txt"] = rnd.randbytes(rnd.randint(1, 50_000))
            if not any(files.values()):
                files[f"T{t}/something"] = b"x" * 10
            version = rnd.choice(["v1", "v1", "v2", "hybrid"])
            data, base = self.torrent(files, rnd.choice([16, 32, 64, 128, 256]) * KiB, version)
            meta = Metainfo.from_torrent(data)
            lacking = {}
            for path, body in files.items():
                if body and rnd.random() < 0.6:
                    a, b = sorted((rnd.randrange(len(body)), rnd.randrange(len(body))))
                    lacking[path] = [(a, b + 1)]
            # a torrent of one file drops the folder, so go by the last part
            torrents.append((data, base, meta, {name(p): r for p, r in lacking.items()},
                             {name(p): i for p, i in names}, lacking))

        sessions = []
        for data, base, _, _, _, lacking in torrents:
            try:
                s, _ = self.seed(data, base, lacking)
            except AssertionError:
                s = self.seeds[-1]      # a seed with nothing is fine here
            sessions.append(s)
        keys = [self.add(root, t[0], role="target" if i == 0 else "contributor")
                for i, t in enumerate(torrents)]
        e = self.start(root, stall_after=3)
        for k, s in zip(keys, sessions):
            self.connect(k, s)

        # What the swarms hold between them, per distinct content.
        have = []
        for (_, _, meta, lacking, _, _), s in zip(torrents, sessions):
            gone = {f.index: RangeSet(lacking.get(name(f.path), [])) for f in meta.payload_files}
            have.append([not any(gone[f.index].inside(a, a + size) for f, a, size in meta.segments(p))
                         for p in range(meta.num_pieces)])
            # (a destroyed byte can by chance be what it was before)
            self.assertLessEqual(abs(sum(have[-1]) - s.status(1)["num_pieces_have"]), 1)
        possible = {i: RangeSet() for i in range(len(contents))}
        for (_, _, meta, _, names, _), bits in zip(torrents, have):
            for f in meta.payload_files:
                if name(f.path) in names:
                    possible[names[name(f.path)]].update(held(meta, f.index, bits))
        meta, names = torrents[0][2], torrents[0][4]
        limits = {f.index: possible[names[name(f.path)]] if name(f.path) in names
                  else held(meta, f.index, have[0]) for f in meta.payload_files}
        complete = all(limits[f.index].total == f.size for f in meta.payload_files)

        describe = (f"seed {n}: " + ", ".join(f"{m.version}/{m.piece_length // KiB}K" for _, _, m, *_ in torrents)
                    + f"; {'completable' if complete else 'not completable'}")
        self.run_until(lambda: e.done, 30 if complete else 6)
        wanted = [(f, e.slots[e.torrents[keys[0]].slots[f.index]]) for f in meta.payload_files]
        lost = {}
        for f, slot in wanted:
            limit = limits[f.index]
            if slot.ranges.total < limit.total:
                lost[f.path] = why = self.excuse(f, slot, names, contents, torrents, have, limit)
                self.assertTrue(why, (n, f.path, list(slot.ranges), list(limit)))
        # No wrong byte, ever, finished or not.
        for f, slot in wanted:
            if name(f.path) in names:
                for a, b in slot.ranges:
                    self.assertEqual(e.store.read_slot(slot.id, a, b - a), contents[names[name(f.path)]][a:b])
        print(f"  {describe}; {'done' if e.done else 'incomplete'}"
              + (f"; short of possible: {lost}" if lost else ""))
        if complete:
            self.assertTrue(e.done, (describe, lost, [(p.status, p.evidence, p.a, p.b) for p in e.pairs.values()]))
        self.stop()
        self.check_disk(root)


    def excuse(self, f, slot, names, contents, torrents, have, limit):
        """Why bytes that other swarms hold could not be credited to this file.

        Some verified data must show that it is the same file. Returns None if
        there was enough of that, which makes the shortfall a bug.
        """
        i = names[name(f.path)]
        body = contents[i]
        if not _native.informative(body):
            return "repetitive content"
        missing = limit.copy()
        for a, b in slot.ranges:
            missing.remove(a, b)
        for (_, _, meta, _, theirs, _), bits in zip(torrents[1:], have[1:]):
            for g in meta.payload_files:
                if theirs.get(name(g.path)) != i:
                    continue
                other = held(meta, g.index, bits)
                if not any(other.inside(a, b) for a, b in missing):
                    continue    # not one of those that could have helped
                common = [r for a, b in slot.ranges for r in other.inside(a, b)]
                if any(b - a >= min(BLOCK, f.size) for a, b in common):
                    return None
        return "no common data to prove a match"


if __name__ == "__main__":
    unittest.main()
