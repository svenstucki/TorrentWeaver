"""Command line interface."""

import argparse
import ipaddress
import json
import logging
import os
import shutil
import signal
import sys
import time
from collections import Counter
from pathlib import Path

from . import __version__, _native
from .db import Database
from .matching import CANDIDATE, SAME, SIMILAR, find_pairs
from .metainfo import Metainfo
from .ranges import RangeSet
from .settings import SettingsError, default_path, load as load_settings, rate_limit


def size(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TiB"


def speed(text):
    value = int(text)
    if value < 0:
        raise ValueError
    return value


def endpoint(text):
    """127.0.0.1:6881 or [::1]:6881"""
    ip, _, port = text.rpartition(":")
    if ip.startswith("[") and ip.endswith("]"):
        ip = str(ipaddress.IPv6Address(ip[1:-1]))
    else:
        ip = str(ipaddress.IPv4Address("127.0.0.1" if ip == "localhost" else ip))
    if not 0 < int(port) < 65536:
        raise ValueError
    return ip, int(port)


def percent(part, whole):
    """Never rounds up to 100%: the last bytes are the ones that matter."""
    if not whole or part >= whole:
        return "100%"
    return f"{int(part * 1000 / whole) / 10:.1f}%"


def state_db(root, create=False):
    from .engine import STATE_DIR
    path = Path(root) / STATE_DIR / "state.db"
    if not create and not path.exists():
        raise SystemExit(f"{root} is not a TorrentWeaver download. Start one with: tw add {root} TORRENT...")
    return Database(path, create=create)


# -- commands ---------------------------------------------------------------


def cmd_add(args):
    entries = []
    for source in args.sources:
        try:
            if source.startswith("magnet:"):
                d = _native.parse_magnet(source)
                label = d["name"].decode("utf-8", "replace") or source
                entries.append((label, dict(magnet=source, v1=d["info_hash_v1"], v2=d["info_hash_v2"])))
            else:
                data = Path(source).read_bytes()
                m = Metainfo.from_torrent(data)
                entries.append((m.name, dict(torrent=data, v1=m.v1_hash, v2=m.v2_hash)))
        except (OSError, ValueError) as e:
            raise SystemExit(f"{source}: {e}")
    db = state_db(args.dir, create=True)
    role = "contributor" if args.contributor else "target"
    for label, kw in entries:
        if db.add_torrent(role, label, trackers=args.tracker, **kw) is None:
            print(f"already there: {label}")
        else:
            print(f"added as {role}: {label}")
    db.close()


def cmd_run(args):
    from .engine import Engine
    db = state_db(args.dir)
    empty = not db.rows("SELECT 1 FROM torrents")
    db.close()
    if empty:
        raise SystemExit("nothing to download; add a torrent first")

    try:
        speeds = load_settings(args.settings)
    except SettingsError as e:
        raise SystemExit(str(e))
    if args.max_up is not None:
        speeds["max_upload_speed"] = args.max_up
    if args.max_down is not None:
        speeds["max_download_speed"] = args.max_down

    settings = {"upload_rate_limit": rate_limit(speeds["max_upload_speed"]),
                "download_rate_limit": rate_limit(speeds["max_download_speed"])}
    if args.port:
        settings["listen_interfaces"] = f"0.0.0.0:{args.port},[::]:{args.port}"
    if args.no_dht:
        settings["enable_dht"] = False
    for item in args.set:
        name, _, value = item.partition("=")
        if value.lower() in ("true", "false"):
            value = value.lower() == "true"
        elif value.lstrip("-").isdigit():
            value = int(value)
        settings[name] = value

    live = sys.stdout.isatty() and not args.verbose
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    if any(speeds.values()):
        up, down = (f"{speeds[k]} KiB/s" if speeds[k] else "unlimited"
                    for k in ("max_upload_speed", "max_download_speed"))
        logging.info("speed limits: upload %s, download %s", up, down)
    screen = Screen(live)
    stopping = []

    def stop(signum, frame):
        if stopping:
            raise SystemExit(1)     # a second Ctrl-C doesn't wait
        stopping.append(signum)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    try:
        engine = Engine(args.dir, settings, stall_after=args.stall_after, peers=args.peer)
    except (BlockingIOError, KeyError, TypeError, RuntimeError) as e:
        raise SystemExit(str(e.args[0] if e.args else e))
    try:
        if args.recheck:
            print(f"rechecked; {engine.recheck_all()} damaged pieces", file=sys.stderr)
        done = engine.run(stop=lambda: bool(stopping), seed=args.seed, on_status=screen.show)
    finally:
        screen.clear()
        engine.close()
    print("complete" if done else "stopped; run the same command to continue")
    return 0 if done else 3


class Screen:
    """Status output: a redrawn block on a terminal, a line now and then otherwise."""

    def __init__(self, live):
        self.live = live
        self.lines = 0
        self.last = (None, 0)

    def clear(self):
        if self.lines:
            sys.stdout.write(f"\x1b[{self.lines}A\x1b[J")
            sys.stdout.flush()
            self.lines = 0

    def show(self, snap):
        if not self.live:
            now = time.monotonic()
            if snap["verified"] != self.last[0] and now - self.last[1] > 30:
                self.last = (snap["verified"], now)
                print(summary(snap), flush=True)
            return
        width = shutil.get_terminal_size().columns
        lines = [x[:width - 1] for x in render(snap)]
        self.clear()
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
        self.lines = len(lines)


def summary(snap):
    left = snap["wanted"] - snap["verified"]
    text = (f"{percent(snap['verified'], snap['wanted'])} of {size(snap['wanted'])}, "
            f"{snap['files_done']}/{snap['files']} files")
    if left and snap["unsourced"]:
        text += f", {size(snap['unsourced'])} not held by any connected peer"
    return text


def render(snap):
    yield summary(snap)
    for t in snap["torrents"]:
        state = "waiting for metadata" if not t["pieces"] else \
            f"{percent(t['have'], t['pieces']):>6} of its pieces"
        extra = " stalled" if t["stalled"] else ""
        if t["error"]:
            extra += f" error: {t['error']}"
        yield (f"  {t['name'][:38]:38} {t['version']:6} {t['role'][:6]:6} {state}  "
               f"{t['peers']} peers ({t['seeds']} seeds)  "
               f"↓{size(t['down'])}/s ↑{size(t['up'])}/s{extra}")


def cmd_status(args):
    db = state_db(args.dir)
    snap = db.get("live")
    slots = describe_files(db)
    waiting = db.rows("SELECT label, state, message FROM torrents WHERE state != 'active'")
    if args.json:
        print(json.dumps({"live": snap, "files": slots,
                          "other": [dict(r) for r in waiting]}, indent=2))
        return
    if snap:
        running = snap["running"] and time.time() - snap["time"] < 30
        age = "" if running else f" (not running; last seen {time.ctime(snap['time'])})"
        for i, line in enumerate(render(snap)):
            print(line + (age if i == 0 else ""))
    for r in waiting:
        print(f"  {r['label'][:60]}: {r['state']} {r['message']}")
    if args.files:
        print()
        for f in slots:
            line = f"{percent(f['verified'], f['size']):>6}  {size(f['size']):>10}  {f['path']}"
            if f["final"]:
                line += f"  [{f['proof']}]"
            elif f["missing"]:
                line += f"  missing {len(f['missing'])} range(s)"
            print(line)
            if args.ranges and not f["final"]:
                for a, b in f["missing"]:
                    print(f"          {a}-{b} ({size(b - a)})")


def describe_files(db):
    """Wanted files with their verified bytes, derived from the saved state."""
    from .verify import load
    files = {}
    for row, meta, slots in load(db):
        for f in meta.payload_files:
            slot = slots.get(f.index)
            if slot is None:
                continue
            entry = files.setdefault(slot["id"], {
                "path": None, "size": f.size, "final": bool(slot["final"]), "proof": slot["proof"],
                "ranges": RangeSet(), "torrents": []})
            entry["torrents"].append(meta.name)
            if row["role"] == "target" and entry["path"] is None:
                entry["path"] = slot["path"] if slot["final"] else f.path
            have = row["have"] or b""
            for p in meta.pieces(f):
                if p < len(have) and have[p]:
                    entry["ranges"].add(*meta.piece_range(f, p))
    out = []
    for e in files.values():
        if e["path"] is None:
            continue
        ranges = e.pop("ranges")
        e["verified"] = ranges.total
        e["missing"] = ranges.outside(0, e["size"])
        out.append(e)
    return sorted(out, key=lambda e: e["path"])


def cmd_matches(args):
    from .verify import load
    db = state_db(args.dir)
    metas = {row["id"]: (meta, slots) for row, meta, slots in load(db)}
    shown = 0
    for r in db.rows("SELECT * FROM pairs ORDER BY at, af, bt"):
        if r["at"] not in metas or r["bt"] not in metas:
            continue
        (ma, sa), (mb, sb) = metas[r["at"]], metas[r["bt"]]
        status, evidence = r["status"], r["evidence"]
        shared = sa.get(r["af"]) is not None and sb.get(r["bf"]) is not None \
            and sa[r["af"]]["id"] == sb[r["bf"]]["id"]
        if shared and status != SAME:
            status, evidence = SAME, "both match the same third file"
        print(f"{status:9}  {ma.files[r['af']].path}\n        =  {mb.files[r['bf']].path}\n"
              f"           {size(ma.files[r['af']].size)}; {evidence}")
        shown += 1
    if not shown:
        print("no file appears in more than one torrent")


def cmd_compare(args):
    """Match torrent files against each other without downloading anything."""
    metas = []
    for path in args.torrents:
        try:
            metas.append(Metainfo.from_torrent(Path(path).read_bytes()))
        except (OSError, ValueError) as e:
            raise SystemExit(f"{path}: {e}")
    for i, a in enumerate(metas):
        for j in range(i + 1, len(metas)):
            b = metas[j]
            pairs = find_pairs(i, a, j, b)
            counts = Counter(p.status for p in pairs)
            print(f"{a.name} ({a.version}, {size(a.piece_length)} pieces) / "
                  f"{b.name} ({b.version}, {size(b.piece_length)} pieces)")
            print(f"  {counts[SAME]} proven identical, {counts[SIMILAR]} partly identical, "
                  f"{counts[CANDIDATE]} possible")
            for p in pairs:
                print(f"  {p.status:9} {a.files[p.a[1]].path}  =  {b.files[p.b[1]].path}  ({p.evidence})")


def cmd_verify(args):
    from .verify import verify
    db = state_db(args.dir)
    bad = 0
    for r in verify(args.dir, db, only_recorded=not args.all):
        failed = len(r["failed"])
        # with --all, pieces that were never downloaded are expected to fail
        counts = f"{r['passed']}/{r['pieces']} pieces pass"
        if not args.all:
            bad += failed
            counts += f", {failed} recorded pieces FAIL" if failed else ""
        print(f"{r['name']} ({r['version']}, {r['role']}): {counts}")
        if args.files:
            for f in r["files"].values():
                note = {True: ", whole-file hash matches", False: ", WHOLE-FILE HASH DIFFERS", None: ""}
                print(f"  {f['passed']:>6}/{f['pieces']:<6} {f['path']}{note[f['whole_file_hash']]}")
    if bad:
        print("damaged pieces found; repair them with: tw run --recheck", file=sys.stderr)
    return 1 if bad else 0


def cmd_clean(args):
    from .engine import STATE_DIR
    db = state_db(args.dir)
    unfinished = [f for f in describe_files(db) if not f["final"]]
    live = db.get("live")
    db.close()
    if live and live["running"] and time.time() - live["time"] < 30:
        raise SystemExit("still running; stop it first")
    if unfinished and not args.force:
        raise SystemExit(f"{len(unfinished)} files are incomplete; --force deletes their data anyway")
    shutil.rmtree(Path(args.dir) / STATE_DIR)
    print("removed the working data; finished files were kept")


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="tw", description="Complete poorly seeded downloads by combining several torrents.")
    p.add_argument("--version", action="version",
                   version=f"TorrentWeaver {__version__} (libtorrent {_native.libtorrent_version})")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, fn, help):
        c = sub.add_parser(name, help=help, description=help)
        c.set_defaults(fn=fn)
        return c

    c = command("add", cmd_add, "add torrents to a download (also while it runs)")
    c.add_argument("dir", help="download directory; created if needed")
    c.add_argument("sources", nargs="+", metavar="TORRENT", help=".torrent file or magnet link")
    c.add_argument("-c", "--contributor", action="store_true",
                   help="only use these torrents to help complete files of the others")
    c.add_argument("--tracker", action="append", default=[], metavar="URL", help="extra tracker")

    c = command("run", cmd_run, "download until every wanted file is complete; resumes by itself")
    c.add_argument("dir")
    c.add_argument("--seed", action="store_true", help="keep running and uploading when complete")
    c.add_argument("--port", type=int, help="listening port (default: 6881)")
    c.add_argument("--settings", metavar="FILE", 
                   help="settings file (default: " + str(default_path()).replace("%", "%%") + ")")
    c.add_argument("--max-up", type=speed, metavar="KIB",
                   help="upload limit in KiB/s, 0 for none; overrides the settings file")
    c.add_argument("--max-down", type=speed, metavar="KIB",
                   help="download limit in KiB/s, 0 for none; overrides the settings file")
    c.add_argument("--peer", type=endpoint, action="append", default=[], metavar="IP:PORT",
                   help="always try this peer, e.g. another client on this computer; may be repeated")
    c.add_argument("--no-dht", action="store_true")
    c.add_argument("--recheck", action="store_true", help="hash everything on disk before starting")
    c.add_argument("--stall-after", type=float, default=120, metavar="SECONDS",
                   help="try another swarm when one delivers nothing for this long (default: 120)")
    c.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                   help="any libtorrent setting, e.g. outgoing_interfaces=tun0")
    c.add_argument("-v", "--verbose", action="store_true", help="log lines instead of a live display")

    c = command("status", cmd_status, "show progress, also while running")
    c.add_argument("dir")
    c.add_argument("-f", "--files", action="store_true")
    c.add_argument("-r", "--ranges", action="store_true", help="with --files, list missing byte ranges")
    c.add_argument("--json", action="store_true")

    c = command("matches", cmd_matches, "show which files were recognised as the same, and why")
    c.add_argument("dir")

    c = command("compare", cmd_compare, "match .torrent files against each other without downloading")
    c.add_argument("torrents", nargs="+", metavar="TORRENT")

    c = command("verify", cmd_verify, "hash the files on disk against every torrent independently")
    c.add_argument("dir")
    c.add_argument("-f", "--files", action="store_true")
    c.add_argument("--all", action="store_true", help="also try pieces not recorded as verified")

    c = command("clean", cmd_clean, "delete working data once a download is finished")
    c.add_argument("dir")
    c.add_argument("--force", action="store_true", help="even if files are incomplete")

    args = p.parse_args(argv)
    try:
        return args.fn(args) or 0
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
