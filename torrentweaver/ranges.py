"""Sets of half-open byte ranges."""

from bisect import bisect_left, bisect_right


class RangeSet:
    """Disjoint, sorted, non-touching ranges [a, b)."""

    __slots__ = ("_a", "_b", "_total")

    def __init__(self, ranges=()):
        self._a = []
        self._b = []
        self._total = 0
        for a, b in ranges:
            self.add(a, b)

    def add(self, a, b):
        """Add [a, b) and return the parts that were not there before."""
        if a >= b:
            return []
        new = self.outside(a, b)
        if not new:
            return new
        self._total += sum(y - x for x, y in new)
        # every range that overlaps or touches [a, b) is folded into it
        i = bisect_left(self._b, a)
        j = bisect_right(self._a, b)
        if i < j:
            a = min(a, self._a[i])
            b = max(b, self._b[j - 1])
        self._a[i:j] = [a]
        self._b[i:j] = [b]
        return new

    def remove(self, a, b):
        for x, y in self.inside(a, b):
            i = bisect_right(self._a, x) - 1
            lo, hi = self._a[i], self._b[i]
            left = [(lo, x)] if lo < x else []
            right = [(y, hi)] if y < hi else []
            self._a[i:i + 1] = [r[0] for r in left + right]
            self._b[i:i + 1] = [r[1] for r in left + right]
            self._total -= y - x

    def contains(self, a, b):
        if a >= b:
            return True
        i = bisect_right(self._a, a) - 1
        return i >= 0 and self._b[i] >= b

    def inside(self, a, b):
        """The parts of [a, b) that are in the set."""
        out = []
        if a >= b:
            return out
        i = bisect_right(self._b, a)
        while i < len(self._a) and self._a[i] < b:
            out.append((max(a, self._a[i]), min(b, self._b[i])))
            i += 1
        return out

    def outside(self, a, b):
        """The parts of [a, b) that are not in the set."""
        out = []
        for x, y in self.inside(a, b):
            if a < x:
                out.append((a, x))
            a = y
        if a < b:
            out.append((a, b))
        return out

    def copy(self):
        r = RangeSet()
        r._a, r._b, r._total = self._a[:], self._b[:], self._total
        return r

    def update(self, other):
        for a, b in other:
            self.add(a, b)

    @property
    def total(self):
        return self._total

    def __iter__(self):
        return iter(list(zip(self._a, self._b)))

    def __len__(self):
        return len(self._a)

    def __eq__(self, other):
        return isinstance(other, RangeSet) and self._a == other._a and self._b == other._b

    def __repr__(self):
        return f"RangeSet({list(self)})"
