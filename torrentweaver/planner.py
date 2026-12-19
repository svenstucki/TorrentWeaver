"""Choosing which pieces to fetch, from which swarm.

The unit of planning is the byte range, not the piece. Swarms cut the same file
at different places, so each file's missing bytes are split at every piece
boundary of every torrent that has the file. Within one such interval nothing
changes: a fixed set of (torrent, piece) choices can supply it, and its rarity
is the number of peers across *all* swarms that hold one of those pieces.

Intervals are handled rarest first. Each goes to the piece that wastes the least
bandwidth, and a chosen piece covers every other interval it touches. Forced
choices come first this way, and what they cover for free is not fetched again.

Bytes nobody currently has are still planned: one torrent is left asking for
them, so a peer that shows up is used immediately.
"""

from dataclasses import dataclass, field

BLOCK = 0x4000


@dataclass
class Source:
    """One torrent, as the planner sees it."""

    key: int
    meta: object
    have: bytearray
    availability: list            # connected peers holding each piece
    partial: dict = field(default_factory=dict)  # piece -> (blocks done, blocks requested)
    covered: object = None        # f(piece) -> bytes of it already in shared storage
    peers: int = 0                # connected + known; used when nobody has a piece
    web_seeds: int = 0
    rate: int = 0                 # bytes/s
    stalled: bool = False
    stalled_pieces: frozenset = frozenset()


@dataclass
class Want:
    """Missing byte ranges of one file, and the torrents that contain it."""

    missing: list                 # [(a, b)]
    members: list                 # [(Source, File)]
    useless: dict = field(default_factory=dict)  # (source key, file index) -> RangeSet not to ask it for

    def asks(self, src, f):
        """The missing ranges that this member may supply."""
        skip = self.useless.get((src.key, f.index))
        return [r for a, b in self.missing for r in (skip.outside(a, b) if skip else [(a, b)])]


def priority(sources):
    """libtorrent priority (1-7) for a piece held by `sources` peers."""
    for limit, prio in ((1, 7), (2, 6), (3, 5), (5, 4), (9, 3), (20, 2)):
        if sources <= limit:
            return prio
    return 1


class Plan:
    def __init__(self):
        self._sources = {}
        self._length = []     # per interval
        self._choices = []    # per interval: [(key, piece)]
        self._owner = []      # per interval: index of the Want it came from
        self._range = []      # per interval: (a, b) in the file
        self._touches = {}    # (key, piece) -> [interval]
        self._picked = {}     # (key, piece) -> rarity
        self._load = {}       # key -> bytes assigned
        self._cost = {}
        self._wants = 0

    # -- input ------------------------------------------------------------

    def add(self, wants):
        """Plan some more files. Returns, per Want, the ranges nobody has."""
        first = len(self._length)
        base = self._wants
        for n, want in enumerate(wants):
            for src, _ in want.members:
                self._sources[src.key] = src
            for a, b in want.missing:
                self._split(base + n, a, b, want)
        self._wants += len(wants)
        fresh = range(first, len(self._length))
        rarity = {i: self._rarity(i) for i in fresh}

        unsourced = [[] for _ in wants]
        for i in sorted(fresh, key=lambda i: (rarity[i] == 0, rarity[i], i)):
            if rarity[i] == 0:
                unsourced[self._owner[i] - base].append(self._range[i])
            if not self._choices[i] or self._is_covered(i):
                continue
            self._pick(self._best(i, rarity[i]), rarity[i])
        for i in fresh:
            for c in self._choices[i]:
                if c in self._picked:
                    self._picked[c] = min(self._picked[c], rarity[i])
        return unsourced

    def _split(self, owner, a, b, want):
        """Cut [a, b) at every member's piece boundaries."""
        cuts = {a, b}
        for src, f in want.members:
            pl = src.meta.piece_length
            cuts.update(range(a + (pl - (f.offset + a) % pl), b, pl))
        for skip in want.useless.values():
            cuts.update(x for r in skip.inside(a, b) for x in r)
        cuts = sorted(cuts)
        for x, y in zip(cuts, cuts[1:]):
            choices = [(src, (f.offset + x) // src.meta.piece_length) for src, f in want.members
                       if not ((skip := want.useless.get((src.key, f.index))) and skip.contains(x, y))]
            if not choices:
                continue
            if any(src.have[p] for src, p in choices):
                continue    # on its way into the store already
            choices = list(dict.fromkeys((src.key, p) for src, p in choices))
            i = len(self._length)
            self._length.append(y - x)
            self._choices.append(choices)
            self._owner.append(owner)
            self._range.append((x, y))
            for c in choices:
                self._touches.setdefault(c, []).append(i)

    # -- choosing -----------------------------------------------------------

    def _available(self, c):
        avail = self._sources[c[0]].availability
        return avail[c[1]] if c[1] < len(avail) else 0

    def _stalled(self, c):
        src = self._sources[c[0]]
        return src.stalled or c[1] in src.stalled_pieces

    def _is_covered(self, i):
        """Has a piece been picked that is as good as this interval can get?"""
        choices = self._choices[i]
        for usable in (lambda c: self._available(c) and not self._stalled(c), self._available):
            best = [c for c in choices if usable(c)]
            if best:
                return any(c in self._picked for c in best)
        return any(c in self._picked for c in choices)

    def _rarity(self, i):
        return sum(self._available(c) for c in self._choices[i])

    def cost(self, c):
        """Bytes that fetching this piece would still take off the network."""
        if c not in self._cost:
            src = self._sources[c[0]]
            payload = sum(n for _, _, n in src.meta.segments(c[1]))
            done, requested = src.partial.get(c[1], (0, 0))
            cost = payload - done * BLOCK
            if src.covered:
                cost -= src.covered(c[1])
            # blocks already asked for are half paid: don't hop between swarms
            cost -= requested * BLOCK // 2
            self._cost[c] = max(cost, 1)
        return self._cost[c]

    def _gain(self, c):
        return sum(self._length[i] for i in self._touches[c]
                   if not any(o in self._picked for o in self._choices[i]))

    def _best(self, i, rarity):
        choices = self._choices[i]
        if rarity:
            live = [c for c in choices if self._available(c)]
            choices = [c for c in live if not self._stalled(c)] or live

            def score(c):
                src = self._sources[c[0]]
                waste = self.cost(c) / max(self._gain(c), 1)
                eta = self._load.get(c[0], 0) / max(src.rate, 10_000)
                return round(waste, 1), eta, -self._available(c), c
        else:
            # Nobody has it. Web seeds are only contacted by a torrent that
            # still wants something, so leave one of those asking if there is
            # one; failing that, the torrent with the most people around it.
            def score(c):
                src = self._sources[c[0]]
                return self._stalled(c), -src.web_seeds, -src.peers, self.cost(c), c
        return min(choices, key=score)

    def _pick(self, c, rarity):
        self._picked[c] = rarity
        self._load[c[0]] = self._load.get(c[0], 0) + self.cost(c)

    def _prune(self):
        """Drop picks that later picks made unnecessary."""
        def live(c):
            return self._available(c) and not self._stalled(c)

        cover = [sum(1 for c in choices if c in self._picked and live(c))
                 for choices in self._choices]
        for c in sorted(self._picked, key=lambda c: -self.cost(c)):
            touched = self._touches[c]
            if all(cover[i] - (1 if live(c) else 0) >= 1 for i in touched):
                del self._picked[c]
                if live(c):
                    for i in touched:
                        cover[i] -= 1

    # -- output -------------------------------------------------------------

    def finish(self):
        """{torrent key: {piece: priority}} for everything worth fetching."""
        self._prune()
        out = {}
        for (key, piece), rarity in self._picked.items():
            out.setdefault(key, {})[piece] = priority(rarity)
        for key, piece in self._anchors(out):
            out[key] = {piece: 1}
        return out

    def _anchors(self, picks):
        """One piece each for torrents that are useful but have no work.

        libtorrent calls a torrent that wants nothing finished, and a finished
        torrent never connects to a seed. Left alone, a swarm we pass over now
        would be gone when we need it. So let it ask for a useful piece none of
        its peers has, which keeps it looking for peers and costs nothing until
        one arrives. With every useful piece available there is no need to.
        """
        idle = {}
        for c in self._touches:
            if c[0] not in picks and not self._available(c):
                idle.setdefault(c[0], []).append(c)
        for choices in idle.values():
            # the piece other swarms are least likely to fail on
            yield max(choices, key=lambda c: (min(self._rarity(i) for i in self._touches[c]), -c[1]))

    @property
    def picked(self):
        return self._picked
