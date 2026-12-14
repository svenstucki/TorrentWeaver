"""Deciding which files in different torrents are the same file.

Evidence comes in three strengths:

* Metadata that settles it. Equal v2 merkle roots mean equal files, whatever
  the piece size; different roots mean different files. Two v1 torrents with
  the same piece size and alignment can be compared piece hash by piece hash.
* Metadata that suggests it: same size, similar name. This makes a *candidate*.
* Data. As soon as one torrent has verified some bytes, they can be run through
  the other torrent's piece hashes. That needs no peers in the other swarm. It
  is how candidates are confirmed or rejected, and it keeps running for
  confirmed pairs, so a wrong match is caught rather than trusted.
"""

from collections import defaultdict
from difflib import SequenceMatcher
from os.path import basename, splitext

from .ranges import RangeSet

CANDIDATE = "candidate"  # same size, nothing proven
SAME = "same"            # share storage
SIMILAR = "similar"      # some pieces match, some don't: share data per piece
DIFFERENT = "different"

# a candidate this plausible is scheduled as if it were the same file
LINK_SCORE = 3.0
# failed samples, with none passing, before a pair is dropped
MAX_FAILURES = 12
# same-size partners worth considering per file and torrent
MAX_PARTNERS = 4


class Pair:
    """The relation between two files, (torrent, file index) each."""

    __slots__ = ("a", "b", "status", "score", "passed", "failed", "evidence", "bad")

    def __init__(self, a, b, status=CANDIDATE, score=0.0, passed=0, failed=0, evidence="", bad=()):
        self.a, self.b = a, b
        self.status = status
        self.score = score
        self.passed = passed      # data samples that matched the other's hashes
        self.failed = failed
        self.evidence = evidence
        self.bad = RangeSet(bad)  # byte ranges known to differ

    def other(self, end):
        return self.b if end == self.a else self.a

    @property
    def linked(self):
        return self.status == CANDIDATE and not self.failed and self.score >= LINK_SCORE

    @property
    def usable(self):
        return self.status in (CANDIDATE, SIMILAR)

    def __repr__(self):
        return f"Pair({self.a}, {self.b}, {self.status}, {self.evidence})"


def compare_hashes(m1, f1, m2, f2):
    """Compare two same-size files by metadata alone.

    Returns (status, evidence, differing ranges), or None if it can't tell.
    """
    if f1.root and f2.root:
        if f1.root == f2.root:
            return SAME, "same v2 merkle root", []
        return DIFFERENT, "different v2 merkle roots", []
    pl = m1.piece_length
    if not (m1.has_v1 and m2.has_v1 and pl == m2.piece_length
            and f1.offset % pl == f2.offset % pl):
        return None
    shift = (f2.offset - f1.offset) // pl
    inner1, inner2 = m1.interior_pieces(f1), m2.interior_pieces(f2)
    same, bad = 0, []
    for p in range(max(inner1.start, inner2.start - shift), min(inner1.stop, inner2.stop - shift)):
        # a trailing piece only compares if both hash the same number of bytes
        a, b = m1.piece_range(f1, p)
        if b - a < pl and not _same_tail(m1, p, m2, p + shift):
            continue
        if m1.v1_piece_hash(p) == m2.v1_piece_hash(p + shift):
            same += 1
        else:
            bad.append((a, b))
    if not same and not bad:
        return None
    if not bad:
        return SAME, f"{same} identical piece hashes", []
    if same:
        return SIMILAR, f"{same} of {same + len(bad)} piece hashes identical", bad
    return DIFFERENT, "different piece hashes", []


def _same_tail(m1, p1, m2, p2):
    def size(m, p):
        return min(m.piece_length, m.total_size - p * m.piece_length)
    return size(m1, p1) == size(m2, p2)


def name_score(f1, f2, unique):
    n1, n2 = basename(f1.path).casefold(), basename(f2.path).casefold()
    (s1, e1), (s2, e2) = splitext(n1), splitext(n2)
    score = 3.0 if n1 == n2 else 2.0 * SequenceMatcher(None, s1, s2, autojunk=False).ratio()
    if e1 == e2:
        score += 1.0
    if unique:
        # nothing else in either torrent has this size
        score += 2.0
        if f1.size > 1 << 20:
            score += 1.0
    return score


def find_pairs(k1, m1, k2, m2):
    """Every relation worth tracking between the files of two torrents."""
    by_size = defaultdict(lambda: ([], []))
    for i, m in enumerate((m1, m2)):
        for f in m.payload_files:
            if f.size:
                by_size[f.size][i].append(f)

    pairs = []
    for left, right in by_size.values():
        if not left or not right:
            continue
        unique = len(left) == 1 and len(right) == 1
        crowded = len(left) * len(right) > 256
        names = defaultdict(list)
        roots = defaultdict(list)
        for f in right:
            names[basename(f.path).casefold()].append(f)
            roots[f.root].append(f)
        for f1 in left:
            if not crowded:
                choices = right
            elif f1.root and f1.root in roots:
                choices = roots[f1.root][:MAX_PARTNERS]
            else:
                # thousands of equally sized files: rely on names
                choices = names.get(basename(f1.path).casefold(), [])[:MAX_PARTNERS]
            found = []
            for f2 in choices:
                verdict = compare_hashes(m1, f1, m2, f2)
                score = name_score(f1, f2, unique)
                a, b = (k1, f1.index), (k2, f2.index)
                if verdict is None:
                    found.append(Pair(a, b, CANDIDATE, score, evidence="same size"))
                elif verdict[0] != DIFFERENT:
                    found.append(Pair(a, b, verdict[0], score + 10, evidence=verdict[1], bad=verdict[2]))
            found.sort(key=lambda p: -p.score)
            settled = [p for p in found if p.status == SAME]
            # one proven match is enough; identical twins resolve through it
            pairs += settled[:1] or found[:MAX_PARTNERS]
    return pairs
