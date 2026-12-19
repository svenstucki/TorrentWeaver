"""What we need to know about a torrent: its layout and its hashes."""

from bisect import bisect_right
from functools import cached_property
from hashlib import sha1, sha256
from typing import NamedTuple

from . import _native
from .ranges import RangeSet

BLOCK = _native.BLOCK
ZERO_HASH = bytes(32)


def _parent(a, b):
    return sha256(a + b).digest()


def merkle_root(leaves, width=None):
    """Root of a BEP 52 tree. `width` leaves (a power of two), zero-filled."""
    level = list(leaves)
    if width is None:
        width = 1
        while width < len(level):
            width *= 2
    pad = ZERO_HASH
    while width > 1:
        if len(level) % 2:
            level.append(pad)
        level = [_parent(level[i], level[i + 1]) for i in range(0, len(level), 2)]
        pad = _parent(pad, pad)
        width //= 2
    return level[0] if level else pad


class File(NamedTuple):
    index: int
    path: str
    offset: int
    size: int
    pad: bool
    root: bytes | None  # v2 merkle root

    @property
    def end(self):
        return self.offset + self.size


class Metainfo:
    def __init__(self, d):
        self.name = d["name"].decode("utf-8", "replace")
        self.piece_length = d["piece_length"]
        self.num_pieces = d["num_pieces"]
        self.total_size = d["total_size"]
        self.private = d["private"]
        self.v1_hash = d["info_hash_v1"]
        self.v2_hash = d["info_hash_v2"]
        self.piece_hashes = d["piece_hashes"]
        self.info = d["info"]
        self.files = [File(i, path.decode("utf-8", "replace"), off, size, pad, root)
                      for i, (path, off, size, pad, root) in enumerate(d["files"])]
        self._ends = [f.end for f in self.files]
        # magnet links don't come with v2 piece hashes; peers supply them later
        self.from_file = "piece_layers" in d
        # file index -> concatenated v2 piece hashes
        self.layers = {}
        by_root = d.get("piece_layers", {})
        for f in self.files:
            if f.root and f.root in by_root:
                self.layers[f.index] = by_root[f.root]
        self.trackers = d.get("trackers", [])
        self.url_seeds = d.get("url_seeds", [])

    @classmethod
    def from_torrent(cls, data):
        return cls(_native.parse_torrent(data))

    @classmethod
    def from_info(cls, info):
        return cls(_native.parse_info(info))

    @property
    def has_v1(self):
        return self.v1_hash is not None

    @property
    def has_v2(self):
        return self.v2_hash is not None

    @property
    def version(self):
        if self.has_v1 and self.has_v2:
            return "hybrid"
        return "v2" if self.has_v2 else "v1"

    @property
    def payload_files(self):
        return [f for f in self.files if not f.pad]

    def native_layout(self):
        return [(f.offset, f.size, f.pad) for f in self.files]

    def segments(self, piece):
        """[(file, offset in file, length)] for the real data in a piece."""
        a = piece * self.piece_length
        b = min(a + self.piece_length, self.total_size)
        out = []
        i = bisect_right(self._ends, a)
        while i < len(self.files) and self.files[i].offset < b:
            f = self.files[i]
            if f.size and not f.pad:
                lo = max(a, f.offset)
                out.append((f, lo - f.offset, min(b, f.end) - lo))
            i += 1
        return out

    def pieces(self, f, a=0, b=None):
        """Pieces touching bytes [a, b) of a file."""
        if b is None:
            b = f.size
        if a >= b:
            return range(0)
        return range((f.offset + a) // self.piece_length,
                     (f.offset + b - 1) // self.piece_length + 1)

    def piece_range(self, f, piece):
        """The bytes of file f that a piece covers."""
        a = max(0, piece * self.piece_length - f.offset)
        return a, min(f.size, (piece + 1) * self.piece_length - f.offset)

    def interior_pieces(self, f):
        """Pieces that hold data from this file and no other."""
        ps = self.pieces(f)
        first, last = ps.start, ps.stop
        if first < last and len(self.segments(first)) > 1:
            first += 1
        if first < last and len(self.segments(last - 1)) > 1:
            last -= 1
        return range(first, last)

    def v1_piece_hash(self, piece):
        return self.piece_hashes[piece * 20:piece * 20 + 20]

    @cached_property
    def zero_pieces(self):
        """Pieces that are nothing but zeros, going by their v1 hash."""
        if not self.has_v1:
            return frozenset()
        hashes = {}
        out = []
        for p in range(self.num_pieces):
            n = min(self.piece_length, self.total_size - p * self.piece_length)
            if n not in hashes:
                hashes[n] = sha1(bytes(n)).digest()
            if self.v1_piece_hash(p) == hashes[n]:
                out.append(p)
        return frozenset(out)

    def zeros(self, f):
        """The bytes of a file that its hashes show to be zeros."""
        return RangeSet(self.piece_range(f, p) for p in self.pieces(f) if p in self.zero_pieces)

    def v2_piece_hash(self, piece):
        """(expected hash, leaves in its tree), or None while it is unknown."""
        segs = self.segments(piece)
        if not segs or segs[0][0].root is None:
            return None
        f = segs[0][0]
        if f.size <= self.piece_length:
            return f.root, None
        layer = self.layers.get(f.index)
        if layer is None:
            return None
        i = piece - f.offset // self.piece_length
        h = layer[i * 32:i * 32 + 32]
        if len(h) != 32 or h == ZERO_HASH:
            return None
        return h, self.piece_length // BLOCK

    def check(self, piece, sha1, blocks):
        """Does this data hash to what the torrent promises?

        Returns None when the torrent's hash for the piece isn't known yet,
        which only happens for v2 magnet links. A hybrid torrent must satisfy
        both hashes.
        """
        verdict = None
        if self.has_v1:
            if sha1 != self.v1_piece_hash(piece):
                return False
            verdict = True
        if self.has_v2:
            expected = self.v2_piece_hash(piece)
            if expected is not None:
                if merkle_root(blocks, expected[1]) != expected[0]:
                    return False
                verdict = True
        return verdict
