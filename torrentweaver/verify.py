"""Check a download against every torrent's hashes, independently of the engine.

This shares no code with the part that stores data: it maps pieces to files
from the saved state, reads the files with plain Python I/O and hashes them
with hashlib.
"""

import json
from collections import defaultdict
from hashlib import sha1, sha256
from pathlib import Path

from .metainfo import BLOCK, Metainfo, merkle_root


def load(db):
    """[(row, Metainfo, {file index: slot row})] for torrents with metadata."""
    slots = {r["id"]: r for r in db.rows("SELECT * FROM slots")}
    mapping = defaultdict(dict)
    for r in db.rows("SELECT * FROM files"):
        mapping[r["torrent"]][r["idx"]] = slots[r["slot"]]
    out = []
    for r in db.rows("SELECT * FROM torrents WHERE state = 'active' ORDER BY id"):
        if r["torrent"]:
            meta = Metainfo.from_torrent(r["torrent"])
        elif r["info"]:
            meta = Metainfo.from_info(r["info"])
            meta.layers.update({int(k): bytes.fromhex(v) for k, v in json.loads(r["layers"]).items()})
        else:
            continue
        out.append((r, meta, mapping[r["id"]]))
    return out


def piece_payload(root, meta, slots, piece):
    """(bytes for the v1 hash, bytes for the v2 hash), or None if unreadable."""
    start = piece * meta.piece_length
    size = min(meta.piece_length, meta.total_size - start)
    buf = bytearray(size)
    used = 0
    for f, off, n in meta.segments(piece):
        slot = slots.get(f.index)
        try:
            with open(Path(root) / slot["path"], "rb") as fh:
                fh.seek(off)
                data = fh.read(n)
        except (OSError, TypeError):
            return None
        if len(data) != n:
            return None
        at = f.offset + off - start
        buf[at:at + n] = data
        used = at + n
    return bytes(buf), bytes(buf[:used])


def verify(root, db, only_recorded=True, progress=None):
    """Hash pieces from disk. Yields one summary dict per torrent."""
    for row, meta, slots in load(db):
        have = row["have"] or bytes(meta.num_pieces)
        good, bad, unknown = 0, [], 0
        passed = bytearray(meta.num_pieces)
        for p in range(meta.num_pieces):
            if only_recorded and not have[p]:
                continue
            data = piece_payload(root, meta, slots, p)
            if data is None:
                verdict = False
            else:
                blocks = [sha256(data[1][i:i + BLOCK]).digest() for i in range(0, len(data[1]), BLOCK)]
                verdict = meta.check(p, sha1(data[0]).digest(), blocks if meta.has_v2 else [])
            if verdict:
                good += 1
                passed[p] = 1
            elif verdict is None:
                unknown += 1
            else:
                bad.append(p)
            if progress:
                progress(meta, p)
        files = {}
        for f in meta.payload_files:
            ps = meta.pieces(f)
            n = sum(passed[p] for p in ps)
            whole = None
            slot = slots.get(f.index)
            if f.root and slot is not None and n == len(ps):
                whole = file_root(Path(root) / slot["path"]) == f.root
            files[f.index] = {"path": f.path, "size": f.size, "pieces": len(ps), "passed": n,
                              "whole_file_hash": whole, "slot": slot}
        yield {"torrent": row["id"], "role": row["role"], "name": meta.name, "version": meta.version,
               "pieces": meta.num_pieces, "passed": good, "failed": bad, "unknown": unknown,
               "files": files}


def file_root(path):
    leaves = []
    with open(path, "rb") as fh:
        while chunk := fh.read(BLOCK):
            leaves.append(sha256(chunk).digest())
    return merkle_root(leaves)
