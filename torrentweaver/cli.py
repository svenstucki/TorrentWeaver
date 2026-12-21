"""Command line interface."""

import argparse
import ipaddress
import json
import logging
import os
import re
import resource
import shlex
import shutil
import signal
import sys
import time
import unicodedata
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


def read_source(source):
    """A .torrent file or magnet link, as (label, what the database stores)."""
    if source.startswith("magnet:"):
        d = _native.parse_magnet(source)
        v1, v2 = d["info_hash_v1"], d["info_hash_v2"]
        label = d["name"].decode("utf-8", "replace") or f"magnet {(v1 or v2).hex()}"
        return label, dict(magnet=source, v1=v1, v2=v2)
    data = Path(source).read_bytes()
    m = Metainfo.from_torrent(data)
    return m.name, dict(torrent=data, v1=m.v1_hash, v2=m.v2_hash)


def add_entry(db, role, label, kw, trackers):
    if db.add_torrent(role, label, trackers=trackers, **kw) is None:
        return f"already there: {printable(label)}"
    return f"added as {role}: {printable(label)}"


def cmd_add(args):
    if not args.sources and not args.interactive:
        raise SystemExit("name at least one torrent, or use -i to paste them one by one")
    entries = []
    for source in args.sources:
        try:
            entries.append(read_source(source))
        except (OSError, ValueError) as e:
            raise SystemExit(f"{source}: {e}")
    # helpers alone make no download, so -i needs one that exists
    db = state_db(args.dir, create=not args.interactive)
    role = "contributor" if args.contributor or args.interactive else "target"
    for label, kw in entries:
        print(add_entry(db, role, label, kw, args.tracker))
    db.close()
    return add_lines(args) if args.interactive else 0


def sources_in(line):
    """The file paths and magnet links in a pasted line."""
    line = line.strip()
    if not line:
        return []
    if line.startswith("magnet:"):
        first, *rest = re.split(r"\s+(?=magnet:|[/~'\"])", line, maxsplit=1)
        return [first] + sources_in("".join(rest))
    if os.path.exists(os.path.expanduser(line)):
        return [os.path.expanduser(line)]       # copied from somewhere, spaces and all
    try:
        # files dropped on the terminal arrive quoted, several to a line
        return [x if x.startswith("magnet:") else os.path.expanduser(x) for x in shlex.split(line)]
    except ValueError:
        return [line]


def add_lines(args):
    """Add helpers as they are typed or pasted, each before the next is read."""
    asking = sys.stdin.isatty() and sys.stdout.isatty()
    if asking:
        try:
            import readline     # noqa: F401  input() uses it; without it, terminals cut lines at 1024 characters
        except ImportError:
            pass
        print("Paste .torrent paths or magnet links of helper torrents, one or more at a time.\n"
              "Each is added at once. Ctrl-D ends this; the download carries on.")
    failed = 0
    try:
        while True:
            try:
                line = input("helper> " if asking else "")
            except UnicodeDecodeError as e:
                print(f"unreadable input: {e}")
                failed += 1
                continue
            for source in sources_in(line):
                try:
                    label, kw = read_source(source)
                except (OSError, ValueError) as e:
                    reason = getattr(e, "strerror", None) or e
                    print(f"NOT added: {printable(source)[:200]}: {reason}", flush=True)
                    failed += 1
                    continue
                db = state_db(args.dir)
                text = add_entry(db, "contributor", label, kw, args.tracker)
                if not is_running(db.get("live")):
                    text += f"  (starts with: tw run {shlex.quote(args.dir)})"
                db.close()
                print(text, flush=True)
    except (EOFError, KeyboardInterrupt):
        if asking:
            print()
    return 1 if failed and not asking else 0


def cmd_run(args):
    from .engine import Engine
    db = state_db(args.dir)
    wanted = db.rows("SELECT 1 FROM torrents WHERE role = 'target'")
    db.close()
    if not wanted:
        raise SystemExit("nothing to download; add a torrent first, without -c")

    try:
        ours = load_settings(args.settings)
    except SettingsError as e:
        raise SystemExit(str(e))
    if args.max_up is not None:
        ours["max_upload_speed"] = args.max_up
    if args.max_down is not None:
        ours["max_download_speed"] = args.max_down

    settings = {"upload_rate_limit": rate_limit(ours["max_upload_speed"]),
                "download_rate_limit": rate_limit(ours["max_download_speed"]),
                "rate_limit_ip_overhead": ours["rate_limit_ip_overhead"]}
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
    screen = Screen(live)
    logging.basicConfig(level=logging.INFO, handlers=[LogAroundScreen(screen)],
                        format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    speeds = ours["max_upload_speed"], ours["max_download_speed"]
    if any(speeds):
        logging.info("speed limits: upload %s, download %s%s",
                     *(f"{x} KiB/s" if x else "unlimited" for x in speeds),
                     "" if settings["rate_limit_ip_overhead"] else ", without protocol overhead")
    if ours["unhelpful_upload_speed"]:
        logging.info("peers that have nothing we need: upload %d KiB/s together",
                     ours["unhelpful_upload_speed"])
    allow_open_files()
    stopping = []

    def stop(signum, frame):
        if stopping:
            raise SystemExit(1)     # a second Ctrl-C doesn't wait
        stopping.append(signum)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    try:
        engine = Engine(args.dir, settings, stall_after=args.stall_after, peers=args.peer,
                        limit_loopback=args.limit_loopback,
                        unhelpful_upload=rate_limit(ours["unhelpful_upload_speed"]))
    except (BlockingIOError, KeyError, TypeError, RuntimeError) as e:
        raise SystemExit(str(e.args[0] if e.args else e))
    try:
        if args.recheck:
            print(f"rechecked; {engine.recheck_all()} damaged pieces", file=sys.stderr)
        done = engine.run(stop=lambda: bool(stopping), seed=args.seed, on_status=screen.show)
    finally:
        # (can take a few seconds)
        screen.replace(["saving..."])
        engine.close()
        screen.replace([])
    print("\n".join(report(engine.last_snapshot, done, args.dir, time.time() - engine.started)))
    return 0 if done else 3


def allow_open_files(wanted=10240):
    """Every connection is an open file, and terminals on macOS allow 256."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY:
        wanted = min(wanted, hard)
    if soft == resource.RLIM_INFINITY or soft >= wanted:
        return
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    except (OSError, ValueError) as e:
        logging.warning("only %d files can be open at once, which limits connections: %s", soft, e)


class Screen:
    """Status output: a redrawn block on a terminal, a line now and then otherwise."""

    def __init__(self, live):
        self.live = live
        self.block = []
        self.footer = 0     # last lines of the block, kept when it doesn't fit
        self.drawn = 0      # lines on the screen, above the cursor
        self.last = (None, 0)

    def clear(self):
        if self.drawn:
            # from the line's start: a Ctrl-C leaves "^C" there
            sys.stdout.write(f"\r\x1b[{self.drawn}A\x1b[J")
            sys.stdout.flush()
            self.drawn = 0

    def draw(self):
        if not self.live or not self.block:
            return
        columns, rows = shutil.get_terminal_size()
        lines = self.block
        if len(lines) >= rows:
            # what scrolls off the top could not be redrawn
            footer = lines[len(lines) - self.footer:] if self.footer else []
            keep = max(rows - 2 - len(footer), 1)
            lines = lines[:keep] + [f"  ... and {len(lines) - keep - len(footer)} more"] + footer
        sys.stdout.write("".join(fit(x, columns - 1) + "\n" for x in lines))
        sys.stdout.flush()
        self.drawn = len(lines)

    def replace(self, lines, footer=0):
        self.clear()
        self.block = lines
        self.footer = footer
        self.draw()

    def show(self, snap):
        if self.live:
            self.replace(list(render(snap)), footer=1 if outlook(snap) else 0)
            return
        now = time.monotonic()
        if snap["verified"] != self.last[0] and now - self.last[1] > 30:
            self.last = (snap["verified"], now)
            print(summary(snap), flush=True)


class LogAroundScreen(logging.StreamHandler):
    """Puts messages above the status block instead of into it."""

    def __init__(self, screen):
        super().__init__(sys.stderr)
        self.screen = screen

    def emit(self, record):
        self.screen.clear()
        super().emit(record)
        self.screen.draw()


def printable(text):
    """Names come from strangers, and could hold terminal commands."""
    return "".join(c if c.isprintable() else " " if c.isspace() else "?" for c in text)


def cells(c):
    """How many columns of a terminal a character takes."""
    if unicodedata.category(c) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def fit(text, width):
    """Cut a line to the width of the terminal, so that it stays one line."""
    text = printable(text)
    if sum(map(cells, text)) <= width:
        return text
    out, used = "", 1
    for c in text:
        used += cells(c)
        if used > width:
            break
        out += c
    return out + "…"


def ratio(snap):
    """Sent per received, in all runs together; none before anything arrived."""
    received = sum(t.get("downloaded_ever", 0) for t in snap["torrents"])
    if received:
        return f"ratio {sum(t.get('uploaded_ever', 0) for t in snap['torrents']) / received:.3f}"


def progress(snap, live=True):
    """The first line of the status: how far, the ratio, and live, how fast."""
    if not snap["files"]:
        return "no file list yet"
    text = (f"{percent(snap['verified'], snap['wanted'])} of {size(snap['wanted'])}, "
            f"{snap['files_done']}/{snap['files']} files")
    if share := ratio(snap):
        text += f", {share}"
    if live:
        text += (f", down {size(sum(t['down'] for t in snap['torrents']))}/s"
                 f", up {size(sum(t['up'] for t in snap['torrents']))}/s")
    return text


def outlook(snap, live=True):
    """The last line of the status: what no swarm has, and live, the time left."""
    left = snap["wanted"] - snap["verified"] if snap["files"] else 0
    if not left:
        return None
    parts = []
    if snap["unsourced"]:
        parts.append(f"{size(snap['unsourced'])} not available in any swarm")
    rate = sum(t["down"] for t in snap["torrents"]) if live else 0
    if left > snap["unsourced"] and rate >= 1024:
        eta = duration((left - snap["unsourced"]) / rate)
        parts.append(f"{eta} left for the available pieces" if snap["unsourced"] else f"{eta} left")
    return ", ".join(parts) or None


def hunt(snap):
    """Peers that have pieces we need, and what trying peers in other swarms found."""
    h = snap.get("holders")
    if not h:
        return None
    parts = []
    if h["connected"] or h["away"]:
        parts.append(f"peers with needed pieces: {h['connected']} connected, {h['away']} away")
    if h["tried"]:
        parts.append(f"{h['found']} of {h['tried']} peers tried in other swarms had the torrent")
    return "; ".join(parts) or None


def summary(snap, live=True):
    """All of it in one line, for logs."""
    return ", ".join(x for x in (progress(snap, live), outlook(snap, live)) if x)


def row(t, *columns):
    """One torrent. The name comes last, where it can be cut to fit."""
    note = "" if t["pieces"] else "[waiting for metadata] "
    if t["stalled"]:
        note += "[stalled] "
    if t["error"]:
        note += f"[error: {t['error']}] "
    done = percent(t["have"], t["pieces"]) if t["pieces"] else "-"
    role = "target" if t["role"] == "target" else "helper"
    return "  ".join([f"{done:>6}", *columns, role, note + t["name"]])


def in_swarm(t):
    """How much of what we still need from a torrent its connected peers hold."""
    if t.get("swarm") is None:
        return f"{'-':>6}"
    return f"{percent(t['swarm'], t['needed']):>6}"


def render(snap, live=True):
    """The status: progress and speeds, a line per torrent, what no swarm has and the time left."""
    yield progress(snap, live)
    yield (f"{'pieces':>6}  {'swarm':>6}  {'download':>12}  {'upload':>12}  {'total rcvd':>10}  {'total sent':>10}"
           "  seeds  peers  role    torrent")
    for t in snap["torrents"]:
        yield row(t, in_swarm(t), f"{size(t['down']) + '/s':>12}", f"{size(t['up']) + '/s':>12}",
                  f"{size(t.get('downloaded_ever', 0)):>10}", f"{size(t.get('uploaded_ever', 0)):>10}",
                  f"{t['seeds']:>5}", f"{t['peers']:>5}")
    if live and (line := hunt(snap)):
        yield line
    if line := outlook(snap, live):
        yield line


def duration(seconds):
    minutes = int(seconds) // 60
    if minutes < 1:
        return f"{int(seconds)} s"
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    return (f"{days} d " if days else "") + (f"{hours} h " if days or hours else "") + f"{minutes} min"


def report(snap, done, root, seconds):
    """What to say when a run ends."""
    yield ("complete: " if done else "stopped at " if snap["files"] else "stopped; ") + summary(snap, live=False)
    yield (f"received {size(sum(t['downloaded'] for t in snap['torrents']))} and "
           f"sent {size(sum(t['uploaded'] for t in snap['torrents']))} in {duration(seconds)}")
    yield ""
    yield f"{'pieces':>6}  {'received':>10}  {'sent':>10}  role    torrent"
    for t in snap["torrents"]:
        yield printable(row(t, f"{size(t['downloaded']):>10}", f"{size(t['uploaded']):>10}"))
    yield ""
    if done:
        yield f"The files are in {root}"
    else:
        yield "Run the same command to continue. To see each file: tw status -f " + shlex.quote(str(root))


def is_running(snap):
    return bool(snap and snap["running"] and time.time() - snap["time"] < 30)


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
        running = is_running(snap)
        age = "" if running else f" (not running; last seen {time.ctime(snap['time'])})"
        lines = list(render(snap, live=running))
        for i, line in enumerate(lines):
            line += age if i == 0 else ""
            print(fit(line, shutil.get_terminal_size().columns) if sys.stdout.isatty() else printable(line))
    for r in waiting:
        print(f"  {r['label'][:60]}: {r['state']} {r['message']}")
    if args.files:
        print()
        # finished first, then the most complete
        for f in sorted(slots, key=lambda f: (not f["final"], -(f["verified"] / f["size"] if f["size"] else 1))):
            line = f"{percent(f['verified'], f['size']):>6}  {size(f['size']):>10}  {f['path']}"
            if f["missing"] and not f["final"]:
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
    if is_running(live):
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
    c.add_argument("sources", nargs="*", metavar="TORRENT", help=".torrent file or magnet link")
    c.add_argument("-c", "--contributor", action="store_true",
                   help="only use these torrents to help complete files of the others")
    c.add_argument("-i", "--interactive", action="store_true",
                   help="paste contributors one after the other; each is added at once")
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
    c.add_argument("--limit-loopback", action="store_true",
                   help="apply the speed limits to other programs on this computer as well")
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
