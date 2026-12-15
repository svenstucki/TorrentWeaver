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
from .matching import (CANDIDATE, DIFFERENT, MAX_FAILURES, SAME, SIMILAR, Pair, find_pairs)
from .metainfo import BLOCK, Metainfo, merkle_root
from .planner import Plan, Source, Want
from .ranges import RangeSet

log = logging.getLogger("torrentweaver")

STATE_DIR = ".torrentweaver"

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
        self.unhelpful = False      # in the peer class of torrents that get little upload
        self.stalled_until = 0.0
        self.piece_watch = {}       # piece -> (blocks done, since)
        self.stalled_pieces = {}    # piece -> until

    @property
    def target(self):
        return self.role == "target"

    def proven(self, idx):
        """Byte ranges of a file covered by pieces this torrent verified."""
        f = self.meta.files[idx]
        out = RangeSet()
        for p in self.meta.pieces(f):
            if self.have[p]:
                out.add(*self.meta.piece_range(f, p))
        return out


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

        self.torrents = {}
        self.slots = {}
        self.pairs = {}                     # (end, end) -> Pair
        self.pairs_of = defaultdict(list)   # (torrent key, file index) -> [Pair]
        self.next_slot = 1
        self.fresh = {}                     # slot id -> RangeSet to look at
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
        # one upload limit for all torrents whose peers have nothing we need
        self.unhelpful_class = self.session.create_peer_class("unhelpful", unhelpful_upload) \
            if unhelpful_upload else None
        for t in list(self.torrents.values()):
            if t.meta and not t.slots:
                self._set_up(t)     # the last run stopped before getting to it
            self._start(t)
        self._read_new_torrents()
        if self.peers:
            self._later(30, self._call_peers)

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
            for idx in files:
                self._split(t, idx, piece, "verified data differs")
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

    def _call_peers(self):
        # libtorrent gives up on peers after enough failures; these are wanted
        for t in self.torrents.values():
            connected = set(self.session.peers(t.key))
            for ip, port in self.peers:
                if (ip, port) not in connected:
                    self.session.connect_peer(t.key, ip, port)
        self._later(30, self._call_peers)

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
                continue        # merged; all of the result was queued again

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
            if not alt:
                self._dispute(t, piece)
                return False
            t.ambiguous.setdefault(piece, set()).add(signature)
            if len(alt) == 1 and not certain:
                (idx, sid), = alt.items()
                self._failed(t, piece, idx, sid)
        return False

    def _compare(self, s, a, b):
        """Compare newly verified bytes with those of candidates for this file.

        Hashing one torrent's data against another's pieces only says something
        about pieces the other still lacks. If both already have the stretch,
        the bytes themselves are the evidence. Returns whether slots merged.
        """
        for end in list(s.members):
            for pair in self.pairs_of[end]:
                key, idx = pair.other(end)
                o = self.slots[self.torrents[key].slots[idx]]
                if pair.status != CANDIDATE or o is s:
                    continue
                chunks = ((x, min(x + BLOCK, hi)) for lo, hi in o.ranges.inside(a, b)
                          for x in range(lo, hi, BLOCK))
                for x, y in islice(chunks, 1024):
                    if pair.bad.inside(x, y):
                        continue
                    ours, theirs = (self.store.read_slot(i, x, y - x) for i in (s.id, o.id))
                    if ours != theirs:
                        differ = [i for i in range(y - x) if ours[i] != theirs[i]]
                        self._contradicts(pair, x + differ[0], x + differ[-1] + 1)
                        break
                    if y - x >= min(BLOCK, s.size) and _native.informative(ours):
                        if self._supports(pair, "both verified the same data"):
                            self._confirm([pair])
                            return True
                        break
        return False

    def _pairs_into(self, t, idx, sid):
        return [p for p in self.pairs_of[t.key, idx] if p.usable
                and self.slots[sid].members & {p.other((t.key, idx))}]

    def _passed(self, t, piece, alt, informative):
        """A piece passed t's hash using bytes other torrents verified."""
        merge = []
        for f, off, n in t.meta.segments(piece):
            if f.index not in alt:
                continue
            for pair in self._pairs_into(t, f.index, alt[f.index]):
                # a few bytes, or a run of zeros, would fit many files
                if not informative or n < min(BLOCK, f.size):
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
        if pair.failed:
            pair.status, pair.evidence = SIMILAR, "some sampled data matches"
            return False
        pair.status, pair.evidence = SAME, evidence
        return True

    def _contradicts(self, pair, a, b):
        """Count a difference, known to lie in bytes [a, b)."""
        pair.failed += 1
        pair.bad.add(a, b)
        if pair.passed or pair.status == SIMILAR:
            pair.status = SIMILAR
        elif pair.failed >= MAX_FAILURES:
            pair.status = DIFFERENT
            pair.evidence = f"{pair.failed} samples differ"
        self.plan_at = 0

    def _confirm(self, pairs):
        log.info("confirmed %s", ", ".join(f"{self._label(p.a)} = {self._label(p.b)}" for p in pairs))
        with self._exclusive():
            self._merge(pairs)

    def _failed(self, t, piece, idx, sid):
        """Verified bytes from sid are definitely not what t has there."""
        a, b = t.meta.piece_range(t.meta.files[idx], piece)
        for pair in self._pairs_into(t, idx, sid):
            self._contradicts(pair, a, b)

    def _label(self, end):
        t = self.torrents[end[0]]
        return f"{t.meta.files[end[1]].path}"

    def _dispute(self, t, piece):
        """Shared storage holds verified bytes that fail t's hash."""
        split = False
        for f, _, _ in t.meta.segments(piece):
            split |= self._split(t, f.index, piece, "shared data fails its hash")
        if not split:
            # Nothing is shared, so the data on disk must have been damaged.
            log.error("%s: piece %d fails its hash using only its own data", t.meta.name, piece)

    def _split(self, t, idx, piece, why):
        """Stop sharing storage between t's file and the others in its slot."""
        old = self.slots[t.slots[idx]]
        if len(old.members) < 2:
            return False
        log.info("%s is not identical after all (%s); keeping it apart", self._label((t.key, idx)), why)
        bad = t.meta.piece_range(t.meta.files[idx], piece)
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
            s.ranges = t.proven(idx)
            self.store.copy_ranges(old.id, sid, list(s.ranges))
            self.store.map_file(t.key, idx, sid)
            t.slots[idx] = sid
            old.members.discard((t.key, idx))
            s.members.add((t.key, idx))
            before = old.ranges
            self._recompute(old)
            self.store.set_slot_ranges(old.id, list(old.ranges))
            for end in old.members:
                key = ((t.key, idx), end)
                pair = self.pairs.get(key) or self.pairs.get(key[::-1])
                if pair is None:
                    pair = Pair(*key)
                    self._add_pair(pair)
                pair.status = SIMILAR
                pair.evidence = why
                pair.passed = max(pair.passed, 1)
                pair.failed += 1
                pair.bad.add(*bad)
            if old.final and not old.complete:
                self._unfinish(old)
            self._save_layout()
        for a, b in before:
            self._look_at(old.id, a, b)
        for a, b in s.ranges:
            self._look_at(sid, a, b)
        self.plan_at = 0
        return True

    def _merge(self, pairs):
        """Give proven-identical files one slot. Runs inside _exclusive()."""
        stale = []
        for pair in pairs:
            ends = [self.torrents[k].slots[i] for k, i in (pair.a, pair.b)]
            if ends[0] == ends[1]:
                continue
            src, dst = sorted((self.slots[e] for e in ends),
                              key=lambda s: (s.final, s.ranges.total, -s.id))
            clash = self.store.merge_slots(src.id, dst.id)
            if clash:
                pair.status = SIMILAR
                pair.evidence = "verified data differs"
                pair.failed += 1
                for a, b in clash:
                    pair.bad.add(a, b)
                continue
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
        self._save_layout()
        # only now does nothing on record refer to the old files
        for s in stale:
            self.store.remove_slot(s.id, True)
        self.plan_at = 0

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
            self._split(t, f.index, t.meta.pieces(f)[0], "the whole-file hash differs")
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
        if self.unhelpful_class is not None:
            self._limit_uploads()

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
                for a, b in want.missing:
                    pieces.update(p for p in src.meta.pieces(f, a, b) if not src.have[p])
        for key, src in sources.items():
            pieces = needed.get(key)
            # (libtorrent keeps no count for a torrent that is complete)
            known = pieces and len(src.availability) == src.meta.num_pieces
            self.torrents[key].swarm = (len(pieces), sum(1 for p in pieces if src.availability[p])) \
                if known else None

    def _limit_uploads(self):
        """Torrents whose connected peers have nothing we need share one small
        upload limit: upload is what makes peers give, and these have nothing."""
        for t in self.torrents.values():
            unhelpful = bool(t.meta) and not (t.swarm and t.swarm[1])
            if unhelpful != t.unhelpful:
                self.session.join_peer_class(t.key, self.unhelpful_class, unhelpful)
                t.unhelpful = unhelpful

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
                    missing = [r for a, b in gaps for x, y in other.ranges.outside(a, b)
                               for r in pair.bad.outside(x, y)]
                    if missing:
                        out.append(Want(missing, [(sources[m], self.torrents[m].meta.files[j])
                                                  for m, j in other.members]))
        return out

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
        return {
            "running": True, "pid": os.getpid(), "time": time.time(),
            "wanted": sum(s.size for s in wanted),
            "verified": sum(s.ranges.total for s in wanted),
            "files": len(wanted), "files_done": sum(s.final for s in wanted),
            "unsourced": self.unsourced,
            "staged": self.store.staged_bytes(),
            "torrents": torrents,
        }


def _has_gap(layer):
    return any(layer[i:i + 32] == bytes(32) for i in range(0, len(layer), 32))
