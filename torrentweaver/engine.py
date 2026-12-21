"""Runs one logical download made of any number of torrents.

Vocabulary:

* A *slot* is one physical file. Torrent files known to be identical share it.
* A torrent *has* a piece once the piece passed that torrent's own hash check
  and its bytes were committed to slots. Verified byte ranges are derived from
  those pieces and nothing else.
* A *pair* records what is known about two files of different torrents.

The life of a byte: a peer sends it, it waits in staging, its piece passes the
hash, it is committed to a slot. Then every other torrent with a claim on that
range gets a chance to use it: a piece fully covered by shared data is hashed
locally against that torrent's metadata and, if it passes, never downloaded.
"""

import fcntl
import json
import logging
import os
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from itertools import islice, product
from pathlib import Path

from . import _native
from .db import Database
from .matching import (CANDIDATE, DIFFERENT, HOLE_PATIENCE, HOLE_SIZE, MAX_FAILURES, SAME, SIMILAR, Pair,
                       compare_hashes, find_pairs, note_holes)
from .metainfo import BLOCK, Metainfo, merkle_root
from .planner import Plan, Source, Want
from .ranges import RangeSet

log = logging.getLogger("torrentweaver")

STATE_DIR = ".torrentweaver"

# Goes up when pairs need to be judged again, because earlier verdicts can be wrong.
JUDGEMENT = 2

# Peers. Those that had pieces we need are remembered and called back, and
# every peer is tried in the swarms of the other torrents too.
PEER_SCAN = 1.0                 # seconds between looks at what connected peers have
CALL_ROUND = 30.0               # seconds between rounds of calling peers
CALL_GAP = 600.0                # longest wait between calls to a peer that is away
CALLS = 50                      # calls per round
REMEMBER = 30 * 86400           # forget a peer not seen for this long
REMEMBERED = 500                # per torrent, the most valuable ones
EMPTY_SCANS = 15                # scans without anything we need before forgetting it
PROBES = 10                     # tries in other swarms per round
LOOKS = 200                     # including peers that libtorrent knows there already
PROBE_WAIT = 120.0              # time a tried peer gets to connect
PROBE_AGAIN = 86400.0           # before trying the same peer and torrent again
DHT_ROUND = 300.0               # DHT announces for torrents whose peers lack pieces we need

# Tuned for staying connected to few, slow, unreliable peers for a long time.
SETTINGS = {
    # Say nothing about who we are. See also plain_handshake in shared_disk.cpp
    # and patches/. The user agent is the one libtorrent uses in this mode; set
    # here as well because it would use ours for private torrents.
    "anonymous_mode": True,
    "user_agent": "curl/7.81.0",
    "peer_fingerprint": "",         # makes peer IDs entirely random
    "report_redundant_bytes": False,
    # libtorrent's own default is a server that only its users contact
    "dht_bootstrap_nodes": "router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881",
    # A torrent with nothing left to ask for must keep its peers: it still
    # tells us what its swarm holds, and may be needed again.
    "close_redundant_connections": False,
    # Otherwise libtorrent knows one port per address. Local discovery and
    # trackers tell us about ourselves, which would replace another client on
    # this computer or behind the same router.
    "allow_multiple_connections_per_ip": True,
    "seeding_outgoing_connections": True,
    "announce_to_all_trackers": True,
    "announce_to_all_tiers": True,
    "max_failcount": 50,
    "min_reconnect_time": 30,
    "peer_connect_timeout": 30,
    "handshake_timeout": 30,
    "peer_timeout": 300,
    "inactivity_timeout": 3600,
    "request_timeout": 90,
    # Seconds' worth of data to ask for in advance. With a low upload limit,
    # requests wait behind the data we send to the same peer. The default of 3
    # then settles at two blocks for every one that we send.
    "request_queue_time": 30,
    "max_peerlist_size": 20000,
    "connections_limit": 500,
    "active_downloads": -1,
    "active_seeds": -1,
    "active_limit": -1,
    # give-to-get: peers that get data from us are likelier to return it
    "seed_choking_algorithm": 1,
}


class Torrent:
    def __init__(self, key, role, label, meta=None):
        self.key = key
        self.role = role
        self.label = label
        self.meta = meta
        self.have = bytearray()
        self.slots = {}             # file index -> slot id
        self.resume = None
        self.staged = {}
        self.status = {}
        self.error_since = None
        self.priorities = None      # last sent to libtorrent
        self.checked = set()        # pieces our own hash check accepted
        self.ambiguous = {}         # piece -> combinations that failed
        self.borrowed = {}          # piece -> bytes offered so far
        self.no_borrow = set()      # pieces to fetch whole, after a failure
        self.retries = {}           # piece -> times a checked piece bounced
        # stall detection
        self.downloaded = -1
        self.progress_at = 0.0
        self.sourced = False        # chosen pieces that a connected peer has
        self.swarm = None           # (pieces we need from it, how many connected peers hold)
        self.needed = None          # 1 for each piece we may ask it for; None without any
        self.scan = []              # connected peers, as the last scan saw them
        self.stalled_until = 0.0
        self.piece_watch = {}       # piece -> (blocks done, since)
        self.stalled_pieces = {}    # piece -> until

    @property
    def target(self):
        return self.role == "target"

    def proven(self, idx, a=0, b=None):
        """Which of the bytes [a, b) of a file this torrent verified itself."""
        f = self.meta.files[idx]
        b = f.size if b is None else b
        out = RangeSet()
        for p in self.meta.pieces(f, a, b):
            if self.have[p]:
                x, y = self.meta.piece_range(f, p)
                out.add(max(a, x), min(b, y))
        return out


class Holder:
    """A peer that had pieces we need from a torrent."""
    __slots__ = ("seen", "held", "sole", "empty", "calls", "next_call")

    def __init__(self, seen, held=0, sole=0):
        self.seen = seen            # time.time() it last had some
        self.held = held            # how many, and how many no other peer had
        self.sole = sole
        self.empty = 0              # scans since, connected, without anything we need
        self.calls = 0              # calls since it was last connected
        self.next_call = 0.0


class Slot:
    def __init__(self, sid, size, path, final=False, proof=""):
        self.id = sid
        self.size = size
        self.path = path            # relative to the download directory
        self.final = final
        self.proof = proof
        self.ranges = RangeSet()
        self.members = set()        # {(torrent key, file index)}
        self.full_since = None

    @property
    def complete(self):
        return self.ranges.total == self.size


class Engine:
    def __init__(self, root, settings=None, *, plan_interval=1.0, stall_after=120.0,
                 stall_retry=600.0, checkpoint_interval=60.0, peers=(), limit_loopback=False,
                 unhelpful_upload=0):
        self.root = Path(root).resolve()
        self.state_dir = self.root / STATE_DIR
        self.db = Database(self.state_dir / "state.db")
        self.lock = open(self.state_dir / "lock", "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            self.db.close()
            raise BlockingIOError(f"{self.root} is already being downloaded by another process") from None
        self.plan_interval = plan_interval
        self.stall_after = stall_after
        self.stall_retry = stall_retry
        self.checkpoint_interval = checkpoint_interval
        self.peers = list(peers)            # (ip, port) to try for every torrent
        self.holders = {}                   # (torrent key, ip, port) -> Holder
        self.probed = {}                    # (torrent key, ip, port) -> when to try again
        self.probing = {}                   # (torrent key, ip, port) -> when to give up
        self.probe_stats = [0, 0]           # peers tried in other swarms, and found there

        self.torrents = {}
        self.slots = {}
        self.pairs = {}                     # (end, end) -> Pair
        self.pairs_of = defaultdict(list)   # (torrent key, file index) -> [Pair]
        self.next_slot = 1
        self.fresh = {}                     # slot id -> RangeSet to look at
        self.regroup = True                 # files moved, so others may fit together now
        self.delayed = deque()              # (time, function)
        self.plan_at = 0.0
        self.plan_cost = 0.0
        self.unsourced = 0                  # wanted bytes no connected peer has
        self.resume_waiting = set()
        self.started = time.time()

        self.store = _native.Store()
        self.session = None
        self._load()
        self.session = _native.Session({**SETTINGS, **(settings or {})}, self.store, limit_loopback)
        # one upload limit for all peers that have nothing we need
        self.unhelpful_class = self.session.create_peer_class("unhelpful", unhelpful_upload) \
            if unhelpful_upload else None
        for t in list(self.torrents.values()):
            if t.meta and not t.slots:
                self._set_up(t)     # the last run stopped before getting to it
            self._start(t)
        self._read_new_torrents()
        self._later(PEER_SCAN, self._scan_peers)
        self._later(5, self._call_peers)
        self._later(60, self._dht_round)

    # -- loading and saving ---------------------------------------------------

    def _load(self):
        for r in self.db.rows("SELECT * FROM slots"):
            self.slots[r["id"]] = Slot(r["id"], r["size"], r["path"], bool(r["final"]), r["proof"])
            self.next_slot = max(self.next_slot, r["id"] + 1)
        mapping = defaultdict(dict)
        for r in self.db.rows("SELECT * FROM files"):
            mapping[r["torrent"]][r["idx"]] = r["slot"]
        for r in self.db.rows("SELECT * FROM torrents WHERE state = 'active'"):
            t = Torrent(r["id"], r["role"], r["label"])
            if r["torrent"]:
                t.meta = Metainfo.from_torrent(r["torrent"])
            elif r["info"]:
                t.meta = Metainfo.from_info(r["info"])
            self.torrents[t.key] = t
            if not t.meta:
                continue
            t.meta.layers.update({int(k): bytes.fromhex(v) for k, v in json.loads(r["layers"]).items()})
            t.have = bytearray(r["have"] or bytes(t.meta.num_pieces))
            t.resume = r["resume"]
            t.staged = {int(p): bytes(int(x) for x in bits)
                        for p, bits in json.loads(r["staged"] or "{}").items()}
            t.slots = mapping[t.key]
            for idx, sid in t.slots.items():
                self.slots[sid].members.add((t.key, idx))
        since = time.time() - REMEMBER
        for r in self.db.rows("SELECT * FROM peers WHERE seen > ?", since):
            if r["torrent"] in self.torrents:
                self.holders[(r["torrent"], r["ip"], r["port"])] = Holder(r["seen"], r["held"], r["sole"])
        for r in self.db.rows("SELECT * FROM pairs"):
            self._add_pair(Pair((r["at"], r["af"]), (r["bt"], r["bf"]), r["status"], r["score"],
                                r["passed"], r["failed"], r["evidence"], json.loads(r["bad"])))

        stat = {r["id"]: r["mtime_ns"] for r in self.db.rows("SELECT id, mtime_ns FROM slots")}
        suspects = []
        for s in list(self.slots.values()):
            if not s.members:
                del self.slots[s.id]
                continue
            state = self._file_state(s, stat[s.id])
            if state == "gone":
                self._forget_file(s)
            elif state == "changed":
                suspects.append(s)
        for s in self.slots.values():
            self._recompute(s)
            self.store.add_slot(s.id, str(self.root / s.path), s.size, list(s.ranges))
        for s in self.slots.values():
            if s.final and not s.complete:
                self._unfinish(s)
        for t in self.torrents.values():
            if t.slots:
                self._register(t)
        for s in suspects:
            log.warning("%s changed on disk since the last run; checking it again", s.path)
            self._recheck(s)
        if self.db.get("judgement", 1) < JUDGEMENT:
            self._judge_again()
            self.db.set("judgement", JUDGEMENT)

    def _file_state(self, s, mtime_ns):
        """Is a slot's file still what it was at the last checkpoint?"""
        if not s.size:
            return "ok"
        if not any(t.have[p] for t, f in self._members(s) for p in t.meta.pieces(f)):
            return "ok"
        try:
            st = os.stat(self.root / s.path)
        except FileNotFoundError:
            log.warning("%s is gone; its data will be fetched again", s.path)
            return "gone"
        if st.st_size != s.size:
            log.warning("%s has a different size now; leaving it alone and fetching a new copy", s.path)
            return "gone"
        # A partial file is expected to have moved on after a crash. What was
        # recorded as verified is still there, because it was synced first.
        return "changed" if s.final and mtime_ns and st.st_mtime_ns != mtime_ns else "ok"

    def _forget_file(self, s):
        for t, f in self._members(s):
            for p in t.meta.pieces(f):
                t.have[p] = 0
        if s.final:
            s.final, s.proof, s.path = False, "", self._partial_path(s.id)

    def _recheck(self, s):
        """Hash every piece recorded for a file again. Returns how many failed."""
        bad = 0
        path = s.path       # changes if the file turns out incomplete
        touched = {s.id}
        for t, f in self._members(s):
            for p in t.meta.pieces(f):
                if not t.have[p]:
                    continue
                try:
                    d = self.store.piece_digest(t.key, p, {}, t.meta.has_v2)
                except OSError:
                    d = None
                if d is None or t.meta.check(p, d[0], d[1]) is False:
                    t.have[p] = 0
                    bad += 1
                    touched.update(t.slots[g.index] for g, _, _ in t.meta.segments(p))
        if bad:
            for sid in touched:
                slot = self.slots[sid]
                self._recompute(slot)
                self.store.set_slot_ranges(sid, list(slot.ranges))
                if slot.final and not slot.complete:
                    self._unfinish(slot)
            log.warning("%s: %d pieces are damaged and will be fetched again", path, bad)
        return bad

    def recheck_all(self):
        """Hash everything on disk. Damaged pieces are fetched again."""
        before = {t.key: bytes(t.have) for t in self.torrents.values()}
        with self._exclusive():
            bad = sum(self._recheck(s) for s in list(self.slots.values()))
            self._save_layout()
        for t in list(self.torrents.values()):
            if bytes(t.have) != before[t.key]:
                self._reload(t)     # libtorrent still believes it has them
        return bad

    def _register(self, t):
        staging = self.state_dir / "staging" / str(t.key)
        self.store.add_torrent(t.key, t.meta.piece_length, t.meta.total_size,
                               t.meta.native_layout(), str(staging), t.staged)
        for idx, sid in t.slots.items():
            self.store.map_file(t.key, idx, sid)

    def _start(self, t):
        """Hand a torrent to libtorrent."""
        r = self.db.rows("SELECT * FROM torrents WHERE id=?", t.key)[0]
        kw = {}
        if r["torrent"]:
            kw["data"] = r["torrent"]
        else:
            kw["magnet"] = r["magnet"]
            if r["info"]:
                kw["info"] = r["info"]
        if t.meta:
            kw["have"] = bytes(t.have)
            # a block counts as downloaded only if it is really in staging
            kw["unfinished"] = {p: bits for p, bits in self.store.staged(t.key).items() if not t.have[p]}
        if t.resume:
            kw["resume"] = t.resume
        self.session.add(t.key, trackers=json.loads(r["trackers"]), **kw)
        for ip, port in self.peers:
            self.session.connect_peer(t.key, ip, port)
        t.priorities = None
        t.borrowed.clear()
        t.checked.clear()
        t.progress_at = time.monotonic()
        if t.meta:
            for idx, sid in t.slots.items():
                for a, b in self.slots[sid].ranges:
                    self._look_at(sid, a, b)

    def _read_new_torrents(self):
        for r in self.db.rows("SELECT * FROM torrents WHERE state = 'new'"):
            try:
                meta = Metainfo.from_torrent(r["torrent"]) if r["torrent"] else None
            except ValueError as e:
                self._set_state(r["id"], "failed", str(e))
                continue
            t = Torrent(r["id"], r["role"], r["label"], meta)
            self.torrents[t.key] = t
            log.info("added %s (%s)", meta.name if meta else t.label, t.role)
            if meta:
                self._set_up(t)
            self._set_state(t.key, "active")
            self._start(t)

    def _set_state(self, key, state, message=""):
        self.db.conn.execute("UPDATE torrents SET state=?, message=? WHERE id=?", (state, message, key))

    def _partial_path(self, sid):
        return f"{STATE_DIR}/partial/{sid}"

    def _set_up(self, t):
        """Create slots for a new torrent and match its files to the others."""
        t.have = bytearray(t.meta.num_pieces)
        with self._exclusive():
            for f in t.meta.payload_files:
                sid = self.next_slot
                self.next_slot += 1
                s = self.slots[sid] = Slot(sid, f.size, self._partial_path(sid))
                s.members.add((t.key, f.index))
                t.slots[f.index] = sid
                self.store.add_slot(sid, str(self.root / s.path), s.size, [])
            self._register(t)
            same = []
            for other in self.torrents.values():
                if other is t or not other.meta:
                    continue
                for pair in find_pairs(t.key, t.meta, other.key, other.meta):
                    self._add_pair(pair)
                    if pair.status == SAME:
                        same.append(pair)
            self._merge(same)
        counts = defaultdict(int)
        for end in t.slots:
            for p in self.pairs_of[t.key, end]:
                counts[p.status] += 1
        if counts:
            log.info("%s: %s", t.meta.name,
                     ", ".join(f"{n} {what} matches" for what, n in sorted(counts.items())))

    def _judge_again(self):
        """Forget verdicts that came from data. What is on disk is compared
        again anyway when we start, so this costs time but no downloads."""
        wrong = []
        for pair in self.pairs.values():
            (ta, fa), (tb, fb) = ((self.torrents[k], self.torrents[k].meta.files[i]) for k, i in (pair.a, pair.b))
            if pair.settled or compare_hashes(ta.meta, fa, tb.meta, fb) is not None:
                continue
            shared = ta.slots[fa.index] == tb.slots[fb.index]
            if not shared:
                pair.status, pair.evidence = CANDIDATE, "same size"
                pair.passed = pair.failed = 0
                pair.bad = RangeSet()
            if note_holes(pair, ta.meta, fa, tb.meta, fb) and shared:
                pair.status = SIMILAR
                wrong.append(pair)
        for pair in wrong:
            k, i = end = pair.holed
            s = self.slots[self.torrents[k].slots[i]]
            if pair.other(end) in s.members:
                self._evict(s, {end})

    def _pair(self, x, y):
        pair = self.pairs.get((x, y)) or self.pairs.get((y, x))
        if pair is None:
            pair = Pair(x, y, evidence="same size")
            self._add_pair(pair)
        return pair

    def _add_pair(self, pair):
        self.pairs[pair.a, pair.b] = pair
        self.pairs_of[pair.a].append(pair)
        self.pairs_of[pair.b].append(pair)

    @contextmanager
    def _exclusive(self):
        """No disk job runs, and all earlier commits have been accounted for."""
        self.store.hold()
        try:
            self._store_events(only_commits=True)
            yield
        finally:
            self.store.release()

    def _save_layout(self):
        """Record slots, mappings and passed pieces as one consistent state."""
        self.store.flush()
        with self.db.transaction() as c:
            c.execute("DELETE FROM slots")
            c.execute("DELETE FROM files")
            c.execute("DELETE FROM pairs")
            for s in self.slots.values():
                mtime = 0
                if s.final and s.size:
                    try:
                        mtime = os.stat(self.root / s.path).st_mtime_ns
                    except OSError:
                        pass
                c.execute("INSERT INTO slots VALUES (?,?,?,?,?,?)",
                          (s.id, s.size, s.path, int(s.final), mtime, s.proof))
            for t in self.torrents.values():
                if not t.meta:
                    continue
                c.executemany("INSERT INTO files VALUES (?,?,?)",
                              [(t.key, i, s) for i, s in t.slots.items()])
                staged = {p: "".join("1" if x else "0" for x in bits)
                          for p, bits in self.store.staged(t.key).items()}
                layers = {} if t.meta.from_file else {i: h.hex() for i, h in t.meta.layers.items()}
                c.execute("UPDATE torrents SET have=?, staged=?, resume=?, layers=? WHERE id=?",
                          (bytes(t.have), json.dumps(staged), t.resume, json.dumps(layers), t.key))
            c.executemany("INSERT INTO pairs VALUES (?,?,?,?,?,?,?,?,?,?)", [
                (*p.a, *p.b, p.status, p.score, p.passed, p.failed, p.evidence, json.dumps(list(p.bad)))
                for p in self.pairs.values()])
            c.execute("DELETE FROM peers")
            c.executemany("INSERT INTO peers VALUES (?,?,?,?,?,?)", [
                (*where, h.seen, h.held, h.sole) for where, h in self._most_valuable()])

    def checkpoint(self):
        with self._exclusive():
            self._save_layout()

    # -- bookkeeping ----------------------------------------------------------

    def _members(self, s):
        return [(self.torrents[k], self.torrents[k].meta.files[i]) for k, i in s.members]

    def _wanted(self, s):
        return any(self.torrents[k].target for k, _ in s.members)

    def _recompute(self, s):
        s.ranges = RangeSet()
        for t, f in self._members(s):
            s.ranges.update(t.proven(f.index))

    def _look_at(self, sid, a, b):
        self.fresh.setdefault(sid, RangeSet()).add(a, b)

    def _later(self, seconds, fn):
        self.delayed.append((time.monotonic() + seconds, fn))

    # -- events ---------------------------------------------------------------

    def _store_events(self, only_commits=False):
        # Account for all commits before acting on any trouble. They are in the
        # files as mapped now, and a split only copies what we know of.
        later = []
        for kind, key, piece, files, message in self.store.pop_events():
            t = self.torrents.get(key)
            if t is None or t.meta is None:
                continue
            if kind == "committed":
                self._committed(t, piece)
            else:
                later.append((kind, t, piece, files, message))
        if only_commits and later:
            self._later(0, lambda: [self._trouble(*x) for x in later])
        elif later:
            for x in later:
                self._trouble(*x)

    def _committed(self, t, piece):
        if t.have[piece]:
            return
        t.have[piece] = 1
        for d in (t.ambiguous, t.borrowed, t.retries, t.piece_watch, t.stalled_pieces):
            d.pop(piece, None)
        t.checked.discard(piece)
        t.no_borrow.discard(piece)
        for f, off, n in t.meta.segments(piece):
            sid = t.slots[f.index]
            for a, b in self.slots[sid].ranges.add(off, off + n):
                self._look_at(sid, a, b)

    def _trouble(self, kind, t, piece, files, message):
        if kind == "conflict":
            # The piece passed t's hash, yet differs from bytes another torrent
            # verified. Both are right, so these are different files.
            with self._exclusive():
                for idx in files:
                    self._conflict(t, idx, piece)
            self.store.commit(t.key, piece)
        elif kind == "lost":
            log.warning("%s: data of piece %d went missing; reloading the torrent", t.meta.name, piece)
            t.have[piece] = 0
            self._reload(t)
        elif kind == "io_error":
            log.error("%s: cannot store piece %d: %s", t.meta.name, piece, message)
            self._later(30, lambda: self.store.commit(t.key, piece))

    def _reload(self, t):
        peers = self.session.peers(t.key)
        with self._exclusive():
            self.session.remove(t.key)
        self._start(t)
        for ip, port in peers:
            self.session.connect_peer(t.key, ip, port)

    # -- peers ----------------------------------------------------------------

    def _scan_peers(self):
        """Note which connected peers have pieces we need. Those that have none
        share the small upload limit."""
        began, wall = time.monotonic(), time.time()
        cls = -1 if self.unhelpful_class is None else self.unhelpful_class
        for t in self.torrents.values():
            if not t.meta:
                continue
            try:
                t.scan = self.session.scan_peers(t.key, t.needed or b"", cls)
            except KeyError:
                continue                    # being re-added
            for ip, port, reachable, held, sole, _ in t.scan:
                where = (t.key, ip, port)
                if self.probing.pop(where, None) is not None:
                    self.probe_stats[1] += 1
                if not reachable:
                    continue                # no port to call it back on
                h = self.holders.get(where)
                if held:
                    if h is None:
                        h = self.holders[where] = Holder(wall)
                    h.seen, h.held, h.sole, h.empty, h.calls, h.next_call = wall, held, sole, 0, 0, 0.0
                elif h is not None and t.needed is not None:
                    # (a peer's list of pieces arrives just after it connects)
                    h.empty += 1
                    if h.empty >= EMPTY_SCANS:
                        del self.holders[where]
        self._later(max(PEER_SCAN, 20 * (time.monotonic() - began)), self._scan_peers)

    def _call_peers(self):
        now, wall = time.monotonic(), time.time()
        connected = {t.key: {(ip, port) for ip, port, *_ in t.scan} for t in self.torrents.values()}
        for t in self.torrents.values():
            # libtorrent gives up on peers after enough failures; these are wanted
            if self.peers:
                addresses = set(self.session.peers(t.key))
                for ip, port in self.peers:
                    if (ip, port) not in addresses:
                        self.session.connect_peer(t.key, ip, port)
        # Peers that had pieces we need: soon after they leave, then less often.
        self.holders = {where: h for where, h in self._most_valuable()
                        if where[0] in self.torrents and wall - h.seen < REMEMBER}
        due = (x for x in self.holders.items() if now >= x[1].next_call
               and self.torrents[x[0][0]].needed and x[0][1:] not in connected[x[0][0]])
        for where, h in islice(due, CALLS):
            self.session.call_peer(*where)
            h.calls += 1
            h.next_call = now + min(CALL_ROUND * 2 ** min(h.calls, 10), CALL_GAP)
        self._probe(now, connected)
        self._later(CALL_ROUND, self._call_peers)

    def _most_valuable(self):
        """The peers to remember, those with something no other peer had first."""
        count = defaultdict(int)
        for where, h in sorted(self.holders.items(), key=lambda x: (-x[1].sole, -x[1].seen)):
            count[where[0]] += 1
            if count[where[0]] <= REMEMBERED:
                yield where, h

    def _probe(self, now, connected):
        """Try peers of each torrent in the swarms of the others: whoever shares
        one version of something often has another."""
        for where, until in list(self.probing.items()):
            if now >= until and (where[0] not in self.torrents or self.session.forget_peer(*where)):
                del self.probing[where]
        for where, again in list(self.probed.items()):
            if now >= again:
                del self.probed[where]
        # Private torrents keep to their own swarms.
        public = [t for t in self.torrents.values() if t.meta and not t.meta.private]
        # the torrents whose peers have the least of what we need first
        targets = sorted((t for t in public if t.needed), key=lambda t: t.swarm[1] / t.swarm[0])
        # the peers that have the most first
        share = {}
        for t in public:
            for ip, port, reachable, _, _, part in t.scan:
                if reachable and (ip, port) not in self.peers:
                    share[(ip, port)] = max(part, share.get((ip, port), 0))
        budget, looks = PROBES, LOOKS
        full = set()                        # torrents without room for more connections
        for (ip, port), _ in sorted(share.items(), key=lambda x: -x[1]):
            for t in targets:
                where = (t.key, ip, port)
                if (t.key in full or where in self.holders or (ip, port) in connected[t.key]
                        or now < self.probed.get(where, 0)):
                    continue
                tried = self.session.try_peer(*where)
                if tried is None:
                    full.add(t.key)
                    continue
                self.probed[where] = now + PROBE_AGAIN
                if tried:
                    self.probing[where] = now + PROBE_WAIT
                    self.probe_stats[0] += 1
                    budget -= 1
                looks -= 1
                if not budget or not looks:
                    return

    def _dht_round(self):
        """Look for peers more often for torrents whose connected peers lack
        pieces we need. Trackers are left at their own pace."""
        for t in self.torrents.values():
            if not t.meta or (t.swarm and t.swarm[1] < t.swarm[0]):
                self.session.dht_announce(t.key)
        self._later(DHT_ROUND, self._dht_round)

    # -- news from libtorrent -------------------------------------------------

    def _alerts(self):
        for a in self.session.pop_alerts():
            t = self.torrents.get(a.get("torrent"))
            kind = a["type"]
            if kind == "listen_failed":
                log.warning("%s", a["message"])
            if t is None:
                continue
            if kind == "metadata":
                self._got_metadata(t)
            elif kind == "resume":
                t.resume = a["data"]
                self.resume_waiting.discard(t.key)
            elif kind == "resume_failed":
                self.resume_waiting.discard(t.key)
            elif kind == "hash_failed":
                self._hash_failed(t, a["piece"])
            elif kind == "duplicate":
                self._duplicate(t, self.torrents.get(a["other"]))
            elif kind in ("file_error", "torrent_error"):
                log.error("%s", a["message"])
                # e.g. a full disk: try again every minute
                if t.error_since is None:
                    t.error_since = time.monotonic()
                    self._later(60, lambda t=t: self._clear_error(t))
            elif kind == "peer_banned":
                log.info("%s", a["message"])

    def _clear_error(self, t):
        t.error_since = None
        if t.key in self.torrents:
            self.session.clear_error(t.key)

    def _got_metadata(self, t):
        if t.meta:
            return
        info = self.session.info_section(t.key)
        if info is None:
            return
        meta = Metainfo.from_info(info)
        for other in self.torrents.values():
            if other is not t and other.meta and (
                    (meta.v1_hash and meta.v1_hash == other.meta.v1_hash)
                    or (meta.v2_hash and meta.v2_hash == other.meta.v2_hash)):
                self._duplicate(t, other)
                return
        t.meta = meta
        self.db.conn.execute("UPDATE torrents SET info=?, v1_hash=?, v2_hash=? WHERE id=?",
                             (info, meta.v1_hash, meta.v2_hash, t.key))
        log.info("got metadata for %s (%s, %d files)", meta.name, meta.version, len(meta.payload_files))
        self._set_up(t)
        self.checkpoint()

    def _duplicate(self, a, b):
        """Two magnet links turned out to name the same torrent."""
        if b is None:
            return
        keep, drop = (a, b) if a.meta and not b.meta else (b, a)
        if drop.key not in self.torrents or drop.meta:
            return
        log.info("%s is the same torrent as %s", drop.label, keep.label)
        self.session.remove(drop.key)
        del self.torrents[drop.key]
        if drop.target and not keep.target:
            keep.role = "target"
            self.db.conn.execute("UPDATE torrents SET role='target' WHERE id=?", (keep.key,))
        self._set_state(drop.key, "duplicate", f"same as {keep.label}")
        # libtorrent stops both sides of such a conflict
        self._reload(keep)

    def _hash_failed(self, t, piece):
        if not t.meta:
            return
        if piece in t.checked:
            # We know the stored data is right, so a peer's bad block got in.
            # It has been discarded by now; offer the stored data again.
            n = t.retries[piece] = t.retries.get(piece, 0) + 1
            if n <= 5:
                self._later(1, lambda: self._borrow(t, piece))
            return
        if t.borrowed.pop(piece, 0):
            # Either a peer lied or the shared data isn't this torrent's after
            # all. Fetching the whole piece tells the two apart.
            t.no_borrow.add(piece)

    # -- using one torrent's data for another -----------------------------------

    def _borrow(self, t, piece):
        if t.key in self.torrents and not t.have[piece]:
            self.session.borrow(t.key, piece)

    def _share(self, budget=0.3):
        """Offer newly verified ranges to every torrent that may use them."""
        deadline = time.monotonic() + budget
        if self.regroup:
            self.regroup = False
            self._reunite()
        while self.fresh and time.monotonic() < deadline:
            sid = next(iter(self.fresh))
            ranges = self.fresh[sid]
            s = self.slots.get(sid)
            work = next(iter(ranges), None)
            if s is None or work is None:
                del self.fresh[sid]
                continue
            a, b = work
            b = min(b, a + (64 << 20))      # stay responsive on big files
            ranges.remove(a, b)
            if self._compare(s, a, b):
                continue

            ends = set(s.members)
            for end in s.members:
                ends.update(p.other(end) for p in self.pairs_of[end] if p.usable)
            for key, idx in ends:
                t = self.torrents.get(key)
                if t is None or t.meta is None:
                    continue
                for p in t.meta.pieces(t.meta.files[idx], a, b):
                    if not t.have[p] and p not in t.checked:
                        self._try_piece(t, p)
                        if sid not in self.slots:
                            break
                if sid not in self.slots:
                    break       # merged away; its ranges were queued again

    def _try_piece(self, t, piece):
        """Try to complete a piece from data that is already on disk."""
        certain = {}    # segments only our own slot is needed for
        options = []    # [(file index, [slot ids])] for the rest
        for f, off, n in t.meta.segments(piece):
            own = self.slots[t.slots[f.index]]
            if own.ranges.contains(off, off + n):
                certain[f.index] = (off, n)
                continue
            gaps = own.ranges.outside(off, off + n)
            found = []
            for pair in sorted(self.pairs_of[t.key, f.index], key=lambda p: -p.score):
                if not pair.usable or pair.bad.inside(off, off + n):
                    continue
                key, idx = pair.other((t.key, f.index))
                sid = self.torrents[key].slots[idx]
                if sid != own.id and sid not in found and \
                        all(self.slots[sid].ranges.contains(a, b) for a, b in gaps):
                    found.append(sid)
            if not found:
                return False
            options.append((f.index, found))

        tried = t.ambiguous.get(piece, set())
        for combo in islice(product(*(sids for _, sids in options)), 32):
            alt = {idx: sid for (idx, _), sid in zip(options, combo)}
            signature = tuple(sorted(alt.items()))
            if signature in tried:
                continue
            d = self.store.piece_digest(t.key, piece, alt, t.meta.has_v2)
            if d is None:
                return False
            sha1, blocks, informative, borrowed = d
            if len(borrowed) != len(alt):
                # Our own slot has gained some of these bytes since we looked,
                # so this is no test of the other slot. We will be back when
                # the commit is reported.
                return False
            verdict = t.meta.check(piece, sha1, blocks)
            if verdict is None:
                # A v2 hash we haven't learned yet. libtorrent can still check
                # the piece, as long as the data is in our own slots.
                if not alt and piece not in t.no_borrow:
                    t.borrowed[piece] = t.meta.piece_length
                    self._borrow(t, piece)
                return False
            if verdict:
                if alt:
                    self.store.stage_from(t.key, piece, alt)
                else:
                    self.store.discard_staged(t.key, piece)
                t.checked.add(piece)
                t.ambiguous.pop(piece, None)
                self._borrow(t, piece)
                if alt:
                    self._passed(t, piece, alt, informative)
                return True
            t.ambiguous.setdefault(piece, set()).add(signature)
            if not alt:
                self._dispute(t, piece)
                return False
            self._failed(t, piece, alt, certain)
        return False

    def _verifiers(self, s, a, b, but=None):
        """Who verified the bytes [a, b) of a slot: {end: the ranges}.

        Files in one slot are taken to be the same, which can turn out wrong.
        So evidence is only held against, or in favour of, these.
        """
        out = {}
        for end in s.members:
            if end != but and (proven := self.torrents[end[0]].proven(end[1], a, b)):
                out[end] = proven
        return out

    def _compare(self, s, a, b):
        """Compare newly verified bytes with those of candidates for this file.

        Hashing one torrent's data against another's pieces only says something
        about pieces the other still lacks. If both already have the stretch,
        the bytes themselves are the evidence. Returns whether slots changed;
        the stretch is queued again then.
        """
        others = {self.torrents[k].slots[i] for end in s.members for pair in self.pairs_of[end]
                  if pair.status == CANDIDATE for k, i in (pair.other(end),)}
        for sid in others - {s.id}:
            o = self.slots[sid]
            ours_by = {end: self.torrents[end[0]].proven(end[1], a, b) for end in s.members}
            theirs_by = {end: self.torrents[end[0]].proven(end[1], a, b) for end in o.members}
            chunks = ((x, min(x + BLOCK, hi)) for lo, hi in o.ranges.inside(a, b)
                      for u, v in s.ranges.inside(lo, hi) for x in range(u, v, BLOCK))
            # (two files of one torrent may well be in different slots)
            undecided = {self._pair(m, n): (r, q) for m, r in ours_by.items() if r
                         for n, q in theirs_by.items() if q and m[0] != n[0]}
            for x, y in islice(chunks, 1024):
                undecided = {p: by for p, by in undecided.items() if p.status == CANDIDATE}
                if not undecided:
                    break
                pairs = [p for p, (r, q) in undecided.items()
                         if r.contains(x, y) and q.contains(x, y) and not p.bad.inside(x, y)]
                if not pairs:
                    continue
                ours, theirs = (self.store.read_slot(i, x, y - x) for i in (s.id, o.id))
                first, last, count, zeros, other_zeros = _native.compare(ours, theirs)
                if count:
                    hole = count >= HOLE_SIZE and count in (zeros, other_zeros)
                    for p in pairs:
                        end = p.a if (p.a in s.members) == (count == zeros) else p.b
                        self._contradicts(p, x + first, x + last, end if hole else None)
                        if not hole:
                            del undecided[p]    # one sample per stretch; a hole isn't any
                elif y - x >= min(BLOCK, s.size) and _native.informative(ours):
                    merge = [p for p in pairs if self._supports(p, "both verified the same data")]
                    if merge:
                        self._confirm(merge)
                        if s.id in self.slots:
                            self._look_at(s.id, a, b)   # other files may have moved out
                        return True
        return False

    def _passed(self, t, piece, alt, informative):
        """A piece passed t's hash using bytes other torrents verified."""
        merge = []
        for f, off, n in t.meta.segments(piece):
            # a few bytes, or a run of zeros, would fit many files
            if f.index not in alt or not informative or n < min(BLOCK, f.size):
                continue
            s = self.slots[alt[f.index]]
            used = RangeSet(self.slots[t.slots[f.index]].ranges.outside(off, off + n))
            for end, proven in self._verifiers(s, off, off + n).items():
                mine = [r for a, b in used for r in proven.inside(a, b)]
                if end[0] == t.key or sum(b - a for a, b in mine) < min(BLOCK, f.size):
                    continue
                pair = self._pair((t.key, f.index), end)
                if pair.status == CANDIDATE and not any(
                        _native.informative(self.store.read_slot(s.id, a, b - a)) for a, b in mine):
                    continue
                if self._supports(pair, "sampled data passes both torrents' hashes"):
                    merge.append(pair)
        if merge:
            self._confirm(merge)

    def _supports(self, pair, evidence):
        """Count a match. Returns whether it proves the files identical."""
        pair.passed += 1
        if pair.status != CANDIDATE:
            return False
        if pair.failed or pair.bad:
            self._similar(pair)
            return False
        pair.status, pair.evidence, pair.doubted = SAME, evidence, False
        return True

    def _similar(self, pair, evidence="some sampled data matches"):
        pair.status = SIMILAR
        pair.passed = max(pair.passed, 1)
        if not pair.holed:
            pair.evidence = evidence

    def _differ(self, pair, evidence):
        """The files are not the same, but it isn't known where they differ."""
        pair.failed += 1
        self._similar(pair, evidence)

    def _contradicts(self, pair, a, b, hole=None, evidence="some sampled data matches"):
        """The files differ within [a, b). `hole` is the end with only zeros there."""
        if hole:
            pair.add_hole(hole, a, b)
        else:
            pair.bad.add(a, b)
            pair.failed += 1
        if pair.passed or pair.status in (SAME, SIMILAR):
            self._similar(pair, evidence)
        elif pair.failed >= MAX_FAILURES * (HOLE_PATIENCE if any(
                p.holed == end for end in (pair.a, pair.b) for p in self.pairs_of[end]) else 1):
            pair.status = DIFFERENT
            pair.evidence = f"{pair.failed} samples differ"
        self.plan_at = 0

    def _confirm(self, pairs):
        with self._exclusive():
            self._merge(pairs)
        for p in pairs:
            if p.status == SAME:
                log.info("confirmed %s = %s", self._label(p.a), self._label(p.b))

    def _failed(self, t, piece, alt, certain):
        """A piece failed t's hash with bytes from other slots."""
        for idx, sid in alt.items():
            f = t.meta.files[idx]
            a, b = t.meta.piece_range(f, piece)
            s, me = self.slots[sid], (t.key, idx)
            for end in s.members:
                if end[0] != t.key:
                    self._pair(me, end).doubted = True
            self.plan_at = 0
            if len(alt) > 1 or certain or self.slots[t.slots[idx]].ranges.inside(a, b):
                continue    # something else in the piece could be what is wrong
            for end, proven in self._verifiers(s, a, b).items():
                if end[0] != t.key and proven.contains(a, b):
                    zeros = not any(self.store.read_slot(sid, a, b - a))
                    self._contradicts(self._pair(me, end), a, b, end if zeros else None)

    def _label(self, end):
        t = self.torrents[end[0]]
        return f"{t.meta.files[end[1]].path}"

    def _dispute(self, t, piece):
        """Shared storage holds verified bytes that fail t's hash."""
        with self._exclusive():
            if t.have[piece]:
                return
            by = {}         # file index -> who verified its part of the piece
            holed = defaultdict(set)    # file index -> whose part has a run of zeros
            for f, off, n in t.meta.segments(piece):
                me = (t.key, f.index)
                s = self.slots[t.slots[f.index]]
                by[f.index] = ends = self._verifiers(s, off, off + n, but=me)
                if t.meta.zeros(f):
                    continue    # t is the one with holes
                for end, proven in ends.items():
                    if self.torrents[end[0]].target:
                        continue
                    alone = proven.copy()
                    for other, r in ends.items():
                        if other != end:
                            for a, b in r:
                                alone.remove(a, b)
                    if any(y - x >= HOLE_SIZE and not any(self.store.read_slot(s.id, x, y - x))
                           for a, b in alone for x in range(a, b, BLOCK) for y in (min(x + BLOCK, b),)):
                        holed[f.index].add(end)
            if not any(by.values()):
                # Nothing is shared, so the data on disk must have been damaged.
                log.error("%s: piece %d fails its hash using only its own data", t.meta.name, piece)
                return
            why = "shared data fails its hash"
            if holed:
                # The likeliest culprits by far. If it wasn't them, we'll be back.
                for idx, ends in holed.items():
                    for end in ends:
                        self._differ(self._pair((t.key, idx), end), why)
                    self._part(t, idx, ends, ends)
            elif len(by) == 1:
                (idx, ends), = by.items()
                a, b = t.meta.piece_range(t.meta.files[idx], piece)
                sure = {end for end, proven in ends.items() if proven.contains(a, b)}
                for end in sure:
                    self._contradicts(self._pair((t.key, idx), end), a, b, None, why)
                for end in () if sure else ends:
                    self._differ(self._pair((t.key, idx), end), why)
                self._part(t, idx, sure or set(ends))
            elif t.target:
                # One of these files differs, but there is no telling which.
                # Give t storage of its own for all, or it never gets the piece.
                for idx, ends in by.items():
                    for end in ends:
                        self._differ(self._pair((t.key, idx), end), why)
                    if ends:
                        self._part(t, idx, set(ends))
            # Any other torrent can do without this piece. What it says about
            # the files will show in a piece that holds only one of them.

    def _conflict(self, t, idx, piece):
        """A piece passed t's hash, but differs from what its slot has."""
        me = (t.key, idx)
        s = self.slots[t.slots[idx]]
        f = t.meta.files[idx]
        a, b = t.meta.piece_range(f, piece)
        data = self.store.read_piece(t.key, piece)
        if not data:
            return
        start = f.offset - piece * t.meta.piece_length      # of the file in the piece
        found = defaultdict(lambda: [0, 0, 0, []])          # end -> differing bytes, zero here, there, ranges
        for lo, hi in s.ranges.inside(a, b):
            ends = self._verifiers(s, lo, hi, but=me)
            for x in range(lo, hi, BLOCK):
                y = min(x + BLOCK, hi)
                first, last, count, zeros, other_zeros = _native.compare(
                    data[start + x:start + y], self.store.read_slot(s.id, x, y - x))
                if count:
                    for end, proven in ends.items():
                        if proven.inside(x + first, x + last):
                            for i, n in enumerate((count, zeros, other_zeros)):
                                found[end][i] += n
                            found[end][3].append((x + first, x + last))
        if not found:
            # Something has changed since, or the store counts bytes as
            # verified that nobody vouches for.
            have = RangeSet(self.store.slot_ranges(s.id))
            self.store.set_slot_ranges(s.id, [r for x, y in s.ranges for r in have.inside(x, y)])
            return
        holed = set()
        for end, (count, zeros, other_zeros, ranges) in found.items():
            hole = None
            if count >= HOLE_SIZE and count in (zeros, other_zeros):
                hole = me if count == zeros else end
                holed.add(hole)
            for x, y in ranges:
                self._contradicts(self._pair(me, end), x, y, hole, "verified data differs")
        self._part(t, idx, set(found), holed)

    def _part(self, t, idx, others, holed=()):
        """t's file and others in its slot are not the same: move some out.

        Which of them the rest of the slot belongs with isn't known. It had
        better not be the one with a hole, and better be the one we want.
        """
        me = (t.key, idx)
        s = self.slots[t.slots[idx]]
        if holed and me not in holed:
            leave = set(holed)
        elif not holed and t.target and not any(self.torrents[k].target for k, _ in others):
            leave = set(others)
        else:
            leave = {me}
        self._evict(s, leave)

    def _evict(self, old, leave):
        """Give some of the files in a slot storage of their own."""
        # files that their hashes prove the same stay together
        queue = list(leave)
        while queue:
            end = queue.pop()
            for pair in self.pairs_of[end]:
                other = pair.other(end)
                if pair.settled and other in old.members and other not in leave:
                    leave.add(other)
                    queue.append(other)
        stay = old.members - leave
        if not stay:
            return
        log.info("%s is not identical to %s after all; keeping it apart",
                 ", ".join(self._label(x) for x in sorted(leave)), self._label(min(stay)))
        with self._exclusive():
            # Pieces being assembled from the shared bytes must not lose them.
            for m, f in self._members(old):
                for p in m.meta.pieces(f):
                    if not m.have[p] and (p in m.checked or p in m.borrowed):
                        self.store.stage_available(m.key, p)
            sid = self.next_slot
            self.next_slot += 1
            s = self.slots[sid] = Slot(sid, old.size, self._partial_path(sid))
            self.store.add_slot(sid, str(self.root / s.path), s.size, [])
            for k, i in leave:
                s.ranges.update(self.torrents[k].proven(i))
            self.store.copy_ranges(old.id, sid, list(s.ranges))
            for k, i in leave:
                self.store.map_file(k, i, sid)
                self.torrents[k].slots[i] = sid
            old.members = stay
            s.members = set(leave)
            before = old.ranges
            self._recompute(old)
            self.store.set_slot_ranges(old.id, list(old.ranges))
            for x in leave:
                for y in stay:
                    if x[0] != y[0] and (pair := self._pair(x, y)).status == SAME:
                        self._similar(pair)
            if old.final and not old.complete:
                self._unfinish(old)
            self._save_layout()
        for slot, ranges in ((old, before), (s, s.ranges)):
            for a, b in ranges:
                self._look_at(slot.id, a, b)
        self.regroup = True
        # what failed so far may have been the others' data
        for t in self.torrents.values():
            t.ambiguous.clear()
        for end in leave | stay:
            for pair in self.pairs_of[end]:
                pair.doubted = False
        self.plan_at = 0

    def _reunite(self):
        """Merge what was kept apart only because of files that have moved out since.

        Nothing is moved out to make room here, or this could go on forever.
        So the files we want come first, and those with holes last.
        """
        def order(pair):
            ends = pair.a, pair.b
            return (sum(any(p.holed == end for p in self.pairs_of[end]) for end in ends),
                    not any(self.torrents[k].target for k, _ in ends))
        for p in sorted((p for p in self.pairs.values() if p.status == SIMILAR and p.agrees), key=order):
            slots = [self.slots[self.torrents[k].slots[i]] for k, i in (p.a, p.b)]
            if p.status == SIMILAR and p.agrees and self._obstacle(*slots) is None:
                p.status, p.evidence = SAME, "sampled data passes both torrents' hashes"
                self._confirm([p])

    def _merge(self, pairs):
        """Give proven-identical files one slot. Runs inside _exclusive()."""
        stale = []
        for pair in pairs:
            while True:
                ends = [self.slots[self.torrents[k].slots[i]] for k, i in (pair.a, pair.b)]
                if ends[0] is ends[1]:
                    break
                src, dst = sorted(ends, key=lambda s: (s.final, s.ranges.total, -s.id))
                if not self._make_compatible(pair, src, dst):
                    self._similar(pair)
                    break
                clash = self.store.merge_slots(src.id, dst.id)
                if clash:
                    if self._clash(src, dst, *clash[0]):
                        continue
                    self._similar(pair)
                    break
                for k, i in src.members:
                    self.torrents[k].slots[i] = dst.id
                dst.members |= src.members
                before = dst.ranges.copy()
                dst.ranges.update(src.ranges)
                for a, b in dst.ranges:
                    self._look_at(dst.id, a, b)
                if dst.final and before.total != dst.ranges.total:
                    dst.full_since = None
                del self.slots[src.id]
                self.fresh.pop(src.id, None)
                stale.append(src)
                break
        self._save_layout()
        # only now does nothing on record refer to the old files
        for s in stale:
            self.store.remove_slot(s.id, True)
        self.plan_at = 0

    def _make_compatible(self, pair, *slots):
        """Two files are the same, but some in their slots may be known to
        differ. Moves those out of the way, or returns False if it can't."""
        while True:
            known = self._obstacle(*slots)
            if known is None:
                return True
            odd = known.holed
            if not odd:
                helpers = [x for x in (known.a, known.b) if not self.torrents[x[0]].target]
                odd = helpers[0] if len(helpers) == 1 else None
            if odd is None or odd in (pair.a, pair.b):
                return False
            s = self.slots[self.torrents[odd[0]].slots[odd[1]]]
            self._evict(s, {odd})
            if odd in s.members or not {pair.a, pair.b} <= slots[0].members | slots[1].members:
                return False

    def _obstacle(self, s, o):
        """A pair with one file in each slot that is known to differ."""
        return next((p for x in s.members for p in self.pairs_of[x] if p.other(x) in o.members
                     and p.status in (SIMILAR, DIFFERENT) and not p.agrees), None)

    def _clash(self, s, o, a, b):
        """Two slots that were to be merged have verified different bytes in
        [a, b). Returns whether that says anything about the files in them."""
        told = False
        for x in range(a, b, BLOCK):
            y = min(x + BLOCK, b)
            first, last, count, zeros, other_zeros = _native.compare(
                self.store.read_slot(s.id, x, y - x), self.store.read_slot(o.id, x, y - x))
            if not count:
                continue
            hole = count >= HOLE_SIZE and count in (zeros, other_zeros)
            for m in self._verifiers(s, x + first, x + last):
                for n in self._verifiers(o, x + first, x + last):
                    pair = self._pair(m, n)
                    self._contradicts(pair, x + first, x + last,
                                      (m if count == zeros else n) if hole else None, "verified data differs")
                    self._similar(pair, "verified data differs")
                    told = True
        return told

    # -- finishing files --------------------------------------------------------

    def _finish_files(self):
        """Move complete files to their final place."""
        if self.fresh:
            return      # a pending comparison could still reject something
        now = time.monotonic()
        done = []
        for s in self.slots.values():
            if s.final or not s.complete or not self._wanted(s):
                s.full_since = None
                continue
            s.full_since = s.full_since or now
            if now - s.full_since < 5 and not self._settled(s):
                continue
            done.append(s)
        if not done:
            return
        with self._exclusive():
            for s in done:
                if s.complete and self._stored(s) and not self._refuted(s):
                    self._finish(s)
            self._save_layout()

    def _stored(self, s):
        """Does the store agree that every byte was verified? Its word is better than ours."""
        if RangeSet(self.store.slot_ranges(s.id)).total == s.size:
            return True
        log.error("%s: the records don't match what was stored; checking it again", s.path)
        before = {t: bytes(t.have) for t, _ in self._members(s)}
        self._recheck(s)
        for t, have in before.items():
            if bytes(t.have) != have:
                self._later(0, lambda t=t: self._reload(t))
        return False

    def _settled(self, s):
        """Has every member checked every piece that lies inside this file?"""
        return all(t.have[p] for t, f in self._members(s) for p in t.meta.interior_pieces(f))

    def _refuted(self, s):
        """Check a complete file against the whole-file hashes v2 gives us."""
        members = [(t, f) for t, f in self._members(s) if f.root]
        if not members or not s.size:
            return False
        root = merkle_root(self.store.slot_block_hashes(s.id))
        wrong = [(t, f) for t, f in members if f.root != root]
        for t, f in wrong:
            me = (t.key, f.index)
            for other in s.members - {me}:
                self._differ(self._pair(me, other), "the whole-file hash differs")
            self._evict(s, {me})
        if len(wrong) < len(members):
            s.proof = "whole-file v2 hash of " + next(t.meta.name for t, f in members if f.root == root)
        return bool(wrong)

    def _proof(self, s):
        """How sure are we that a complete file is right, and why?"""
        if s.proof:
            return s.proof
        members = self._members(s)
        for t, f in members:
            if all(t.have[p] for p in t.meta.pieces(f)):
                return f"every piece of {t.meta.name}"
        return "stitched"

    def _finish(self, s):
        targets = sorted((k, i) for k, i in s.members if self.torrents[k].target)
        paths = [self._output_path(end) for end in targets]
        s.proof = self._proof(s) if s.size else "empty"
        self.store.flush()
        self.store.rename_slot(s.id, str(self.root / paths[0]))
        s.path, s.final = paths[0], True
        log.info("finished %s (%s)", s.path, s.proof)
        # the same file in another target's tree costs a directory entry
        for extra in dict.fromkeys(paths[1:]):
            if extra == s.path:
                continue
            try:
                (self.root / extra).parent.mkdir(parents=True, exist_ok=True)
                os.link(self.root / s.path, self.root / extra)
            except OSError as e:
                log.warning("could not link %s: %s", extra, e)

    def _output_path(self, end):
        """Where a target's file goes, without overwriting anything."""
        t = self.torrents[end[0]]
        parts = [p for p in t.meta.files[end[1]].path.split("/") if p not in ("", ".", "..")]
        if not parts or parts[0] == STATE_DIR:
            parts.insert(0, "_")
        path = Path(*parts)
        n = 1
        while os.path.lexists(self.root / path):
            path = Path(*parts[:-1], f"{Path(parts[-1]).stem} ({n}){Path(parts[-1]).suffix}")
            n += 1
        return str(path)

    def _unfinish(self, s):
        path = self._partial_path(s.id)
        self.store.rename_slot(s.id, str(self.root / path))
        s.path, s.final, s.proof = path, False, ""

    def _improve_proofs(self):
        for s in self.slots.values():
            if s.final and s.proof == "stitched":
                for t, f in self._members(s):
                    if all(t.have[p] for p in t.meta.pieces(f)):
                        s.proof = f"every piece of {t.meta.name}"
                        break

    # -- planning ---------------------------------------------------------------

    def _groups(self):
        """Slots to plan as one file: shared ones, plus plausible candidates."""
        group = {sid: [sid] for sid in self.slots}
        torrents = {sid: {k for k, _ in s.members} for sid, s in self.slots.items()}
        for pair in sorted((p for p in self.pairs.values() if p.linked), key=lambda p: -p.score):
            a, b = (group[self.torrents[k].slots[i]] for k, i in (pair.a, pair.b))
            if a is b:
                continue
            ta = set().union(*(torrents[s] for s in a))
            tb = set().union(*(torrents[s] for s in b))
            if ta & tb:
                continue    # would equate two files of one torrent
            if any(p.suspect and self.torrents[k].slots[i] in b for sid in a for end in self.slots[sid].members
                   for p in self.pairs_of[end] for k, i in (p.other(end),)):
                continue    # two of these are known to differ, so one link must be wrong
            a += b
            for sid in b:
                group[sid] = a
        seen, out = set(), []
        for g in group.values():
            if id(g) not in seen:
                seen.add(id(g))
                out.append(g)
        return out

    def _source(self, t, now):
        session = self.session
        st = t.status = session.status(t.key)
        partial = session.partial_pieces(t.key)
        self._watch(t, st, partial, now)
        availability = session.piece_availability(t.key)

        def covered(piece):
            return sum(b - a for f, off, n in t.meta.segments(piece)
                       for a, b in self.slots[t.slots[f.index]].ranges.inside(off, off + n))
        # a piece that passed our own check only awaits libtorrent's
        have = bytearray(t.have)
        for p in t.checked:
            have[p] = 1
        return Source(
            t.key, t.meta, have, availability, partial, covered,
            peers=st["peers"] * 10 + min(st["known_peers"], 1000), web_seeds=st["web_seeds"],
            rate=st["download_rate"], stalled=now < t.stalled_until,
            stalled_pieces=frozenset(p for p, until in t.stalled_pieces.items() if now < until))

    def _watch(self, t, st, partial, now):
        """Notice swarms and pieces that were chosen but aren't delivering."""
        active = t.sourced
        if st["downloaded"] != t.downloaded or not active:
            t.downloaded = st["downloaded"]
            t.progress_at = max(now, t.progress_at)
        elif now - t.progress_at > self.stall_after and now >= t.stalled_until:
            t.stalled_until = now + self.stall_retry
            t.progress_at = t.stalled_until
        for p, (done, _) in partial.items():
            seen = t.piece_watch.get(p)
            if seen is None or seen[0] != done or not (active and t.priorities[p]):
                t.piece_watch[p] = (done, now)
            elif now - seen[1] > 2 * self.stall_after:
                t.stalled_pieces[p] = now + self.stall_retry
                t.piece_watch[p] = (done, now + self.stall_retry)
        for p in [p for p in t.piece_watch if p not in partial]:
            del t.piece_watch[p]

    def plan(self):
        began = time.monotonic()
        sources = {t.key: self._source(t, began) for t in self.torrents.values() if t.meta}
        plan = Plan()

        wants, owners = [], []
        for group in self._groups():
            slots = [self.slots[sid] for sid in group]
            if not any(self._wanted(s) and not s.complete for s in slots):
                continue
            have = RangeSet()
            for s in slots:
                have.update(s.ranges)
            members = [(sources[k], self.torrents[k].meta.files[i]) for s in slots for k, i in s.members]
            missing = have.outside(0, slots[0].size)
            if missing:
                wants.append(Want(missing, members))
                owners.append(slots)
            elif len(slots) > 1 and not self.fresh:
                # The candidates complete each other, but nothing could prove
                # they are the same file. Fall back to each one's own swarms.
                for s in slots:
                    if self._wanted(s) and not s.complete:
                        own = [(sources[k], self.torrents[k].meta.files[i]) for k, i in s.members]
                        wants.append(Want(s.ranges.outside(0, s.size), own))
                        owners.append([s])
        unsourced = plan.add(wants)
        self.unsourced = sum(b - a for u in unsourced for a, b in u)

        # Last resort for bytes no swarm of the same file has: a file that is
        # similar, or may be the same. Its data must still pass our hashes.
        extra = []
        for slots, gaps in zip(owners, unsourced):
            if gaps:
                extra += self._long_shots(slots, gaps, sources)
        if extra:
            plan.add(extra)
        self._count_swarms(sources, wants + extra)

        picks = plan.finish()
        for key, src in sources.items():
            t = self.torrents[key]
            chosen = picks.get(key, {})
            t.sourced = any(src.availability[p] for p in chosen if p < len(src.availability))
            prio = bytearray(t.meta.num_pieces)
            for p, value in chosen.items():
                prio[p] = value
            prio = bytes(prio)
            if prio != t.priorities:
                t.priorities = prio
                self.session.set_piece_priorities(key, prio)
            for p in chosen:
                # fetch only the blocks that shared storage doesn't have
                if p not in t.no_borrow:
                    n = src.covered(p)
                    if n > t.borrowed.get(p, 0):
                        t.borrowed[p] = n
                        self._borrow(t, p)
        self.plan_cost = time.monotonic() - began
        self.plan_at = time.monotonic() + max(self.plan_interval, 5 * self.plan_cost)

    def _count_swarms(self, sources, wants):
        """Per torrent, the pieces with bytes we may ask it for, and how many
        of those its connected peers hold. Candidates and similar files count
        for the bytes they are asked for."""
        needed = {}
        for want in wants:
            for src, f in want.members:
                pieces = needed.setdefault(src.key, set())
                for a, b in want.asks(src, f):
                    pieces.update(p for p in src.meta.pieces(f, a, b) if not src.have[p])
        for key, src in sources.items():
            t = self.torrents[key]
            pieces = needed.get(key)
            # (libtorrent keeps no count for a torrent that is complete)
            if pieces and len(src.availability) == src.meta.num_pieces:
                t.swarm = (len(pieces), sum(1 for p in pieces if src.availability[p]))
                mask = bytearray(src.meta.num_pieces)
                for p in pieces:
                    mask[p] = 1
                t.needed = bytes(mask)
            else:
                t.swarm = t.needed = None

    def _long_shots(self, slots, gaps, sources):
        out = []
        group = {s.id for s in slots}
        for s in slots:
            for end in s.members:
                for pair in self.pairs_of[end]:
                    if not pair.usable:
                        continue
                    k, i = pair.other(end)
                    other = self.slots[self.torrents[k].slots[i]]
                    if other.id in group:
                        continue
                    have, useless = self._worth_asking(end, other)
                    missing = [r for a, b in gaps for r in have.outside(a, b)]
                    if missing:
                        out.append(Want(missing, [(sources[m], self.torrents[m].meta.files[j])
                                                  for m, j in other.members], useless))
        return out

    def _worth_asking(self, end, s):
        """For a file and the slot of another like it: the data there that
        may be of use, and per member of the slot what not to ask it for."""
        known = {m: self.pairs.get((end, m)) or self.pairs.get((m, end)) for m in s.members}
        known = {m: p for m, p in known.items() if p and (p.bad or p.doubted)}
        if not known:
            return s.ranges, {}
        have, useless = RangeSet(), {}
        for k, i in s.members:
            t, pair = self.torrents[k], known.get((k, i))
            proven = t.proven(i)
            if pair is None:
                have.update(proven)
                continue
            skip = useless[k, i] = pair.bad.copy()
            if pair.holed == (k, i):
                skip.update(t.meta.zeros(t.meta.files[i]))
            if pair.doubted:
                skip.update(proven)     # we have it, and it didn't help
            else:
                for a, b in proven:
                    have.update(pair.bad.outside(a, b))
        return have, useless

    def _learn_layers(self):
        """Pick up v2 piece hashes libtorrent got from peers (magnet links)."""
        for t in self.torrents.values():
            m = t.meta
            if not m or not m.has_v2:
                continue
            unknown = [f for f in m.files if f.root and f.size > m.piece_length
                       and (f.index not in m.layers or _has_gap(m.layers[f.index]))]
            if not unknown:
                continue
            layers = self.session.piece_layers(t.key)
            for f in unknown:
                if f.index < len(layers) and layers[f.index].strip(b"\0") \
                        and layers[f.index] != m.layers.get(f.index):
                    m.layers[f.index] = layers[f.index]
                    for a, b in self.slots[t.slots[f.index]].ranges:
                        self._look_at(t.slots[f.index], a, b)

    # -- main loop ----------------------------------------------------------------

    @property
    def done(self):
        targets = [t for t in self.torrents.values() if t.target]
        # (helpers may never get their metadata)
        return (bool(targets) and all(t.meta for t in targets)
                and all(s.final for s in self.slots.values() if self._wanted(s)))

    def tick(self, wait_ms=200):
        self.session.wait(wait_ms)
        self._alerts()
        self._store_events()
        now = time.monotonic()
        for _ in range(len(self.delayed)):
            due, fn = self.delayed.popleft()
            if due <= now:
                fn()
            else:
                self.delayed.append((due, fn))
        self._share()
        self._finish_files()
        if now >= self.plan_at:
            self.plan()

    def run(self, stop=lambda: False, seed=False, on_status=None):
        """Work until everything wanted is complete. Returns whether it is."""
        next_slow = next_status = 0.0
        next_save = time.monotonic() + self.checkpoint_interval
        while not stop():
            self.tick()
            now = time.monotonic()
            if now >= next_slow:
                next_slow = now + 5
                self._read_new_torrents()
                self._learn_layers()
                self._improve_proofs()
            if now >= next_status:
                next_status = now + 2
                snapshot = self.snapshot()
                self.db.set("live", snapshot)
                if on_status:
                    on_status(snapshot)
            if now >= next_save:
                next_save = now + self.checkpoint_interval
                self._ask_resume()
                self.checkpoint()
            if self.done and not seed:
                break
        return self.done

    def _ask_resume(self):
        # The answers arrive as alerts and are stored by the next checkpoint.
        # They only hold peers, trackers and hash trees, so lagging is fine.
        for t in self.torrents.values():
            self.session.save_resume(t.key)
            self.resume_waiting.add(t.key)

    def close(self):
        if self.session is None:
            return
        self._ask_resume()
        deadline = time.monotonic() + 10
        while self.resume_waiting and time.monotonic() < deadline:
            self.session.wait(200)
            self._alerts()
        self.store.drain()
        self._store_events(only_commits=True)
        self._improve_proofs()
        self.checkpoint()
        live = self.snapshot()
        live["running"] = False
        self.db.set("live", live)
        self.last_snapshot = live
        self.session.close()
        self.session = None
        self.db.close()
        self.lock.close()

    def snapshot(self):
        """Progress as plain data, for the status command and the display."""
        wanted = [s for s in self.slots.values() if self._wanted(s)]
        torrents = []
        for t in self.torrents.values():
            st = t.status if t.meta else self.session.status(t.key)
            torrents.append({
                "id": t.key, "name": t.meta.name if t.meta else t.label, "role": t.role,
                "version": t.meta.version if t.meta else "?",
                "pieces": t.meta.num_pieces if t.meta else 0, "have": sum(t.have),
                # of the pieces we still need from it, how many connected peers hold
                "needed": t.swarm[0] if t.swarm else 0,
                "swarm": t.swarm[1] if t.swarm else None,
                "peers": st.get("peers", 0), "seeds": st.get("seeds", 0),
                "down": st.get("download_rate", 0), "up": st.get("upload_rate", 0),
                "downloaded": st.get("downloaded", 0), "uploaded": st.get("uploaded", 0),
                "downloaded_ever": st.get("downloaded_ever", 0), "uploaded_ever": st.get("uploaded_ever", 0),
                "failed": st.get("failed_bytes", 0), "redundant": st.get("redundant_bytes", 0),
                "stalled": time.monotonic() < t.stalled_until,
                "asking": sum(1 for p in t.priorities or () if p),
                "error": st.get("error", ""),
            })
        connected = known = 0
        for t in self.torrents.values():
            if t.needed:
                connected += sum(1 for _, _, _, held, *_ in t.scan if held)
                here = {(ip, port) for ip, port, *_ in t.scan}
                known += sum(1 for k, ip, port in self.holders if k == t.key and (ip, port) not in here)
        return {
            "running": True, "pid": os.getpid(), "time": time.time(),
            # peers with pieces we need, connected or remembered; tries in other swarms
            "holders": {"connected": connected, "away": known,
                        "tried": self.probe_stats[0], "found": self.probe_stats[1]},
            "wanted": sum(s.size for s in wanted),
            "verified": sum(s.ranges.total for s in wanted),
            "files": len(wanted), "files_done": sum(s.final for s in wanted),
            "unsourced": self.unsourced,
            "staged": self.store.staged_bytes(),
            "torrents": torrents,
        }


def _has_gap(layer):
    return any(layer[i:i + 32] == bytes(32) for i in range(0, len(layer), 32))
