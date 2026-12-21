"""What people see: `tw run` and `tw add -i` in a pseudo terminal."""

import fcntl
import io
import os
import pty
import re
import select
import signal
import struct
import subprocess
import termios
import time
import unittest
from unittest import mock

from torrentweaver.cli import Screen, cells, fit, hunt, outlook, progress, render, report, sources_in, summary
from torrentweaver.db import Database
from torrentweaver.engine import STATE_DIR
from torrentweaver.metainfo import Metainfo

from . import test_recovery
from .swarm import KiB, noise


class Terminal:
    """A program on a terminal that understands what we print, and no more."""

    def __init__(self, args, cwd, rows=24, columns=80):
        self.lines, self.y, self.x = [""], 0, 0
        self.columns = columns
        self.code = None
        self.pid, self.fd = pty.fork()
        if not self.pid:
            os.chdir(cwd)
            os.environ["TERM"] = "xterm"
            time.sleep(0.3)     # until the window has its size
            os.execv(str(test_recovery.PROJECT / "tw"), ["tw", *map(str, args)])
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    def feed(self, text):
        for m in re.finditer(r"\x1b\[[\d;?]*([A-Za-z])|\r|\n|\x08|\x07|[^\x1b\r\n\x08\x07]+", text):
            s = m.group()
            if s == "\r":
                self.x = 0
            elif s == "\n":
                self.y += 1
                if self.y == len(self.lines):
                    self.lines.append("")
            elif s == "\x08":
                self.x = max(0, self.x - 1)
            elif m.group(1) == "A":
                self.y = max(0, self.y - int(s[2:-1] or 1))
            elif m.group(1) == "J":
                self.lines[self.y] = self.lines[self.y][:self.x]
                del self.lines[self.y + 1:]
            elif m.group(1) or s == "\x07":
                pass    # colours and the like, from the line editor
            else:
                old = self.lines[self.y].ljust(self.x)
                self.lines[self.y] = old[:self.x] + s + old[self.x + len(s):]
                self.x += len(s)

    def read(self, seconds, until=None):
        """Follow the output for a time, or until a text is on the screen, or the end."""
        end = time.monotonic() + seconds
        while time.monotonic() < end and self.code is None and not (until and until in self.text):
            if select.select([self.fd], [], [], 0.1)[0]:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    data = b""
                if data:
                    self.feed(data.decode("utf-8", "replace"))
                else:
                    self.code = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
        return self.text

    @property
    def text(self):
        return "\n".join(self.lines)

    def type(self, text):
        data = text.encode()
        while data:
            data = data[os.write(self.fd, data[:200]):]
            self.read(0.01)

    def close(self):
        # first the terminal: an exiting program on macOS waits until its output was read
        os.close(self.fd)
        if self.code is None:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)


class OnATerminal(test_recovery.CommandLine):
    test_whole_story = test_ctrl_c = test_low_limit_on_open_files = None

    def terminal(self, *args, **kw):
        t = Terminal(args, self.tmp, **kw)
        self.addCleanup(t.close)
        return t

    def swarm(self):
        self.tracker = test_recovery.Tracker()
        self.addCleanup(self.tracker.close)
        self.movie = noise(3_000_000, 1)
        self.make("one", {"Film/info.txt": b"i" * 500, "Film/film.mkv": self.movie}, 128 * KiB,
                  {"Film/film.mkv": [(1_500_000, 3_000_000)]})
        self.make("two", {"X/x264-film.mkv": self.movie, "X/y.bin": noise(40_000, 3)}, 32 * KiB,
                  {"X/x264-film.mkv": [(0, 1_200_000)]})
        self.tw("add", "dl", "one.torrent", "--tracker", self.tracker.url)

    def make(self, name, files, piece_size, lacking=None):
        data, content = self.torrent(files, piece_size)
        (self.tmp / f"{name}.torrent").write_bytes(data)
        s, _ = self.seed(data, content, lacking)
        self.tracker.peers[Metainfo.from_torrent(data).v1_hash] = [s.listen_port()]

    def check_display(self, text, files):
        """One status block, messages above it, nothing left over from earlier ones."""
        lines = text.rstrip("\n").split("\n")
        self.assertEqual(sum(files in x for x in lines), 1, text)
        self.assertEqual(sum(x.lstrip().startswith("pieces") for x in lines), 1, text)
        block = next(i for i, x in enumerate(lines) if files in x)
        for x in lines[:block]:
            self.assertRegex(x, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ", text)
        for x in lines[block:]:
            self.assertLessEqual(sum(map(cells, x)), 79, text)

    def test_run_until_stopped(self):
        self.swarm()
        self.tw("add", "-c", "dl", "two.torrent", "--tracker", self.tracker.url)
        # (asking only seconds ahead, so the small file comes well before the film)
        t = self.terminal("run", "dl", "--max-down", 200, *self.LOCAL_ARGS, "--set", "request_queue_time=3")
        t.read(30, until="finished Film/info.txt")
        t.read(3)
        self.check_display(t.text, "1/2 files")
        for message in ("added Film (target)", "added X (contributor)", "finished Film/info.txt"):
            self.assertEqual(t.text.count(message), 1, t.text)
        t.type("\x03")
        t.read(20)
        self.assertEqual(t.code, 3, t.text)
        self.check_display(t.text, "1/2 files")
        self.assertNotIn("^C", t.text)
        self.assertRegex(t.text, r"\nstopped at \d+\.\d% of 2\.9 MiB, 1/2 files")
        self.assertRegex(t.text, r"\nreceived \d.* and sent \d.* in \d+ s\n")
        self.assertIn("tw status -f dl", t.text)

        # and to the end; a small window still works
        t = self.terminal("run", "dl", *self.LOCAL_ARGS, rows=4, columns=50)
        t.read(30)
        self.assertEqual(t.code, 0, t.text)
        self.assertIn("complete: 100% of 2.9 MiB, 2/2 files", t.text)
        self.assertIn("The files are in dl", t.text)

    def test_add_lines_while_running(self):
        self.swarm()
        run = subprocess.Popen([str(test_recovery.PROJECT / "tw"), "run", "dl", *self.LOCAL_ARGS], cwd=self.tmp,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(run.wait)
        self.addCleanup(run.kill)
        db = None

        def states():
            return {r["label"]: (r["state"], r["role"]) for r in db.rows("SELECT * FROM torrents")}

        def wait(label):
            deadline = time.monotonic() + 10
            while states().get(label, ("",))[0] != "active" and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(states().get(label), ("active", "contributor"))

        db = Database(self.tmp / "dl" / STATE_DIR / "state.db")
        self.addCleanup(db.close)
        deadline = time.monotonic() + 10
        while not (db.get("live") or {}).get("running") and time.monotonic() < deadline:
            time.sleep(0.1)

        t = self.terminal("add", "-i", "dl", "--tracker", self.tracker.url)
        t.read(10, until="helper> ")
        # it is taken up while the prompt waits for the next line
        long = "magnet:?xt=urn:btih:{}&dn={}" + "".join(f"&tr=udp://tracker{i}.invalid:80/announce" for i in range(60))
        self.assertGreater(len(long), 2000)
        t.type(long.format("1" * 40, "first") + "\r")
        self.assertIn("added as contributor: first", t.read(5, until=": first"))
        self.assertNotIn("starts with", t.text)
        wait("first")
        # several at once, among them one that doesn't exist and one there already
        t.type("".join(x + "\r" for x in (
            long.format("2" * 40, "second"), "", "no such.torrent", long.format("3" * 40, "third"),
            long.format("1" * 40, "first"), str(self.tmp / "two.torrent"))))
        t.read(10, until="contributor: X")
        self.assertIn("already there: first", t.text)
        self.assertIn("No such file", t.text)
        for label in ("second", "third", "X"):
            self.assertIn(f"added as contributor: {label}", t.text)
            wait(label)
        link = db.rows("SELECT magnet FROM torrents WHERE label='third'")[0][0]
        self.assertEqual(link, long.format("3" * 40, "third"))
        t.type("\x04")
        t.read(5)
        self.assertEqual(t.code, 0)
        self.assertEqual(run.wait(30), 0)       # with the help of X, the film is complete
        self.assertEqual((self.tmp / "dl/Film/film.mkv").read_bytes(), self.movie)

    def test_add_lines_from_a_pipe(self):
        data, _ = self.torrent({"A/a": noise(1000, 1), "A/b": b"x"}, 16 * KiB)
        (self.tmp / "my file.torrent").write_bytes(data)

        def add(text):
            r = subprocess.run([str(test_recovery.PROJECT / "tw"), "add", "-i", "dl"], cwd=self.tmp, input=text,
                               capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout + r.stderr
        code, out = add("my file.torrent\n")
        self.assertEqual(code, 1)
        self.assertIn("not a TorrentWeaver download", out)      # helpers of what?
        self.tw("add", "dl", f"magnet:?xt=urn:btih:{'1' * 40}&dn=wanted")
        self.assertEqual(add("my file.torrent"), (0, "added as contributor: A  (starts with: tw run dl)\n"))
        code, out = add(f"nonsense\nmagnet:?xt=urn:btih:{'2' * 40}\n")
        self.assertEqual(code, 1)
        self.assertIn("NOT added: nonsense", out)
        self.assertIn(f"added as contributor: magnet {'2' * 40}", out)


class Pieces(unittest.TestCase):
    def test_sources_in(self):
        a, b = "magnet:?xt=urn:btih:a&dn=x+y", "magnet:?xt=urn:btih:b&tr=http://t/a"
        home = os.path.expanduser("~")
        for line, expected in (
                ("", []), ("  \t", []), (a, [a]), (f" {a}\r", [a]), (f"{a} {b}", [a, b]),
                (f"'{a}' \"{b}\"", [a, b]), (f"{a}  /x/y.torrent", [a, "/x/y.torrent"]),
                (f"/x/y.torrent {a}", ["/x/y.torrent", a]),
                (r"/x/a\ b.torrent '/x/c d.torrent'", ["/x/a b.torrent", "/x/c d.torrent"]),
                ("~/x.torrent", [home + "/x.torrent"]), ("it's.torrent", ["it's.torrent"])):
            self.assertEqual(sources_in(line), expected, line)

    def test_fit(self):
        self.assertEqual(fit("abcdef", 6), "abcdef")
        self.assertEqual(fit("abcdef", 5), "abcd…")
        self.assertEqual(fit("日本語字幕", 10), "日本語字幕")
        self.assertEqual(fit("日本語字幕", 8), "日本語…")
        self.assertEqual(fit("a\x1b[2Jb\nc", 20), "a?[2Jb c")
        for n in range(1, 12):
            self.assertLessEqual(sum(map(cells, fit("e\u0301日x本e\u0301語", n))), n)

    def snap(self, **kw):
        t = {"name": "m", "role": "target", "pieces": 100, "have": 40, "stalled": False, "error": "",
             "downloaded": 0, "uploaded": 0, "down": 0, "up": 0, "peers": 1, "seeds": 0,
             "needed": 60, "swarm": 45}
        t.update(kw.pop("torrent", {}))
        snap = {"wanted": 1000 * 1024 * 1024, "verified": 400 * 1024 * 1024, "files": 4, "files_done": 1,
                "unsourced": 0, "torrents": [t]}
        snap.update(kw)
        return snap

    def test_time_left(self):
        mib = 1024 * 1024
        self.assertEqual(progress(self.snap(torrents=[])), "40.0% of 1000.0 MiB, 1/4 files, down 0 B/s, up 0 B/s")
        self.assertIsNone(outlook(self.snap(torrents=[])))
        fast = self.snap(torrent={"down": 2 * mib, "up": 3 * 1024})
        self.assertEqual(progress(fast), "40.0% of 1000.0 MiB, 1/4 files, down 2.0 MiB/s, up 3.0 KiB/s")
        self.assertEqual(outlook(fast), "5 min left")
        part = self.snap(torrent={"down": 2 * mib}, unsourced=480 * mib)
        self.assertEqual(outlook(part), "480.0 MiB not available in any swarm, 1 min left for the available pieces")
        # first and last line of the display, in one line for logs
        self.assertEqual(summary(part), "40.0% of 1000.0 MiB, 1/4 files, down 2.0 MiB/s, up 0 B/s, "
                                        "480.0 MiB not available in any swarm, 1 min left for the available pieces")
        lines = list(render(part))
        self.assertEqual((lines[0], lines[-1]), (progress(part), outlook(part)))
        # a run that ended has no speed
        self.assertEqual(summary(fast, live=False), "40.0% of 1000.0 MiB, 1/4 files")
        self.assertEqual(summary(part, live=False), "40.0% of 1000.0 MiB, 1/4 files, "
                                                    "480.0 MiB not available in any swarm")
        done = self.snap(torrent={"down": 2 * mib}, verified=1000 * mib, files_done=4)
        self.assertEqual(summary(done), "100% of 1000.0 MiB, 4/4 files, down 2.0 MiB/s, up 0 B/s")
        self.assertEqual(len(list(render(done))), 3)

    def test_peers_with_needed_pieces(self):
        def line(**kw):
            snap = self.snap(holders={"connected": 0, "away": 0, "tried": 0, "found": 0, **kw})
            return hunt(snap), list(render(snap)), list(render(snap, live=False))
        text, live, ended = line(connected=3, away=9)
        self.assertEqual(text, "peers with needed pieces: 3 connected, 9 away")
        self.assertIn(text, live)
        self.assertNotIn(text, ended)
        self.assertEqual(line(connected=1, tried=40, found=2)[0],
                         "peers with needed pieces: 1 connected, 0 away; "
                         "2 of 40 peers tried in other swarms had the torrent")
        self.assertIsNone(line()[0])
        self.assertIsNone(hunt(self.snap()))        # written by an older version

    def test_swarm_column(self):
        header, line = list(render(self.snap()))[1:]
        self.assertEqual(header.split(), ["pieces", "swarm", "download", "upload", "total", "rcvd",
                                          "total", "sent", "seeds", "peers", "role", "torrent"])
        self.assertEqual(line.split()[:3], ["40.0%", "75.0%", "0"])
        nothing = list(render(self.snap(torrent={"needed": 0, "swarm": None})))[2]
        self.assertEqual(nothing.split()[:3], ["40.0%", "-", "0"])

    def test_totals(self):
        snap = self.snap(torrent={"downloaded_ever": 5 * 1024 * 1024, "uploaded_ever": 3 * 1024 * 1024,
                                  "seeds": 2, "peers": 7})
        self.assertEqual(list(render(snap))[2].split()[6:12], ["5.0", "MiB", "3.0", "MiB", "2", "7"])
        snap["torrents"].append({**snap["torrents"][0], "downloaded_ever": 0, "uploaded_ever": 1024 * 1024})
        self.assertEqual(progress(snap, live=False), "40.0% of 1000.0 MiB, 1/4 files, ratio 0.800")
        # nothing received yet: no ratio
        self.assertNotIn("ratio", progress(self.snap(torrent={"uploaded_ever": 1024})))

    def test_cut_to_the_terminal(self):
        """The line under the table stays when the rows don't fit."""
        snap = self.snap(torrent={"down": 2 * 1024 * 1024})
        snap["torrents"] *= 10
        screen = Screen(True)
        out = io.StringIO()
        with mock.patch("shutil.get_terminal_size", return_value=(200, 8)), mock.patch("sys.stdout", out):
            screen.replace(list(render(snap)), footer=1)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 7)     # the cursor is on the last line
        self.assertEqual(lines[-2:], ["  ... and 7 more", outlook(snap)])

    def test_report_without_a_file_list(self):
        t = {"name": "m", "role": "target", "pieces": 0, "have": 0, "stalled": False, "error": "",
             "downloaded": 0, "uploaded": 0}
        snap = {"wanted": 0, "verified": 0, "files": 0, "files_done": 0, "unsourced": 0, "torrents": [t]}
        text = "\n".join(report(snap, False, "my dl", 90061))
        self.assertIn("stopped; no file list yet", text)
        self.assertIn("in 1 d 1 h 1 min", text)
        self.assertIn("'my dl'", text)


if __name__ == "__main__":
    unittest.main()
