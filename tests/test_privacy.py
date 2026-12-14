"""What the program tells others about itself, taken from the raw bytes it sends."""

import getpass
import hashlib
import os
import re
import socket
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from torrentweaver import _native

from .swarm import LOCAL, KiB, SwarmCase, noise
from .test_units import bencode

TELLTALE = re.compile(
    rb"torrentweaver|libtorrent|rasterbar|python|boost|-LT|LT\x02|" + re.escape(_native.libtorrent_version[:5].encode())
    + b"|" + re.escape(getpass.getuser().encode()) + b"|" + re.escape(socket.gethostname().split(".")[0].encode()),
    re.IGNORECASE)


def bdecode(data):
    def value(i):
        c = data[i:i + 1]
        if c == b"i":
            end = data.index(b"e", i)
            return int(data[i + 1:end]), end + 1
        if c in (b"l", b"d"):
            items, i = [], i + 1
            while data[i:i + 1] != b"e":
                item, i = value(i)
                items.append(item)
            return (items if c == b"l" else dict(zip(items[::2], items[1::2]))), i + 1
        colon = data.index(b":", i)
        end = colon + 1 + int(data[i:colon])
        return data[colon + 1:end], end
    return value(0)[0]


class Recorder:
    """A TCP server that keeps every byte it gets and answers with `reply`."""

    def __init__(self, reply):
        self.heard = []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.reply = reply
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.talk, args=(conn,), daemon=True).start()

    def talk(self, conn):
        with conn:
            conn.settimeout(3)
            try:
                self.reply(self, conn)
            except OSError:
                pass

    def read_until(self, conn, done):
        data = b""
        while not done(data) and (more := conn.recv(65536)):
            data += more
        self.heard.append(data)
        return data


def http_reply(body):
    def reply(recorder, conn):
        recorder.read_until(conn, lambda d: b"\r\n\r\n" in d)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
    return reply


class Privacy(SwarmCase):
    def make(self, private, trackers=(), web=()):
        body = noise(100_000, 1)
        pieces = b"".join(hashlib.sha1(body[i:i + 32 * KiB]).digest() for i in range(0, len(body), 32 * KiB))
        info = {"name": "file.bin", "length": len(body), "piece length": 32 * KiB, "pieces": pieces}
        if private:
            info["private"] = 1
        return bencode({"info": info, "announce-list": [[t] for t in trackers], "url-list": list(web)})

    def observe(self, private):
        """Let the engine meet a tracker, a peer and a web seed. Returns what each heard."""
        def peer(recorder, conn):
            # both handshakes, then the first message: the extension handshake
            data = recorder.read_until(conn, lambda d: len(d) >= 68)
            conn.sendall(data[:20] + b"\0\0\0\0\0\x10\0\x04" + data[28:48] + b"-XX0000-" + b"x" * 12)
            rest = data[68:]
            while len(rest) < 4 or len(rest) < 4 + int.from_bytes(rest[:4], "big"):
                rest += conn.recv(65536)
            recorder.heard.append(rest)
            recorder.extended = rest[:4 + int.from_bytes(rest[:4], "big")]
            time.sleep(0.5)

        tracker = Recorder(http_reply(b"d8:intervali900e5:peers0:e"))
        web = Recorder(http_reply(b""))
        other = Recorder(peer)
        for r in (tracker, web, other):
            self.addCleanup(r.sock.close)
        torrent = self.make(private, [f"http://127.0.0.1:{tracker.port}/announce"], [f"http://127.0.0.1:{web.port}/f"])
        root = self.job(f"job{private}")
        key = self.add(root, torrent)
        # 2: plain text only, or there would be nothing to read
        with mock.patch.dict(LOCAL, out_enc_policy=2, ssrf_mitigation=False):
            e = self.start(root)
        e.session.connect_peer(key, "127.0.0.1", other.port)
        self.run_until(lambda: tracker.heard and web.heard and hasattr(other, "extended"), 15)
        self.assertTrue(tracker.heard and web.heard and hasattr(other, "extended"),
                        (tracker.heard, web.heard, other.heard))
        self.stop()
        if os.environ.get("TW_SHOW"):
            print(f"\nprivate={private}\ntracker: {tracker.heard[0]}\nweb seed: {web.heard[0]}\n"
                  f"peer: {other.heard[0]}\nextensions: {other.extended}")
        return tracker.heard, web.heard, other

    def check(self, private):
        tracker, web, peer = self.observe(private)
        for what, heard in (("tracker", tracker), ("web seed", web), ("peer", peer.heard)):
            for data in heard:
                # the random parts could contain anything by chance
                data = re.sub(rb"peer_id=[^&]*|info_hash=[^&]*|key=[^&]*", b"", data)
                if what == "peer" and data.startswith(b"\x13BitTorrent protocol"):
                    data = data[:28] + data[68:]
                found = TELLTALE.search(data)
                self.assertIsNone(found, (what, found and found.group(), data))

        query = dict(x.split(b"=", 1) for x in tracker[0].split()[1].split(b"?")[1].split(b"&"))
        self.assertLessEqual({b"ip", b"ipv4", b"ipv6", b"redundant"} & set(query), set())
        agent = re.search(rb"(?i)user-agent: (.*?)\r\n", tracker[0])
        self.assertEqual(agent and agent.group(1), b"curl/7.81.0")
        self.assertNotIn(b"user-agent", web[0].lower())

        ids = [urllib.parse.unquote_to_bytes(query[b"peer_id"]), peer.heard[0][48:68]]
        for i in ids:
            self.assertEqual(len(i), 20)
            self.assertIsNone(re.match(rb"-..\d{4}-|[A-Z]\d-\d", i), i)

        self.assertEqual(peer.extended[4:6], b"\x14\x00")
        shake = bdecode(peer.extended[6:])
        self.assertLessEqual(set(shake), {b"m", b"p", b"yourip", b"reqq", b"metadata_size", b"upload_only"})
        self.assertLessEqual(set(shake[b"m"]), {b"ut_metadata", b"ut_pex", b"upload_only", b"ut_holepunch"})
        self.assertEqual(shake[b"reqq"], 250)
        return ids

    def test_public_torrent(self):
        self.check(False)

    def test_private_torrent(self):
        self.check(True)

    def test_dht(self):
        node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(node.close)
        node.bind(("127.0.0.1", 0))
        node.settimeout(0.5)
        root = self.job()
        self.add(root, self.make(False))
        # our socket is the only DHT node it will ever hear of
        with mock.patch.dict(LOCAL, enable_dht=True, dht_bootstrap_nodes=f"127.0.0.1:{node.getsockname()[1]}"):
            e = self.start(root)
        ping = bencode({"t": "aa", "y": "q", "q": "ping", "a": {"id": b"i" * 20}})
        seen = []
        for _ in range(20):
            self.run_until(lambda: False, 0.2)
            node.sendto(ping, ("127.0.0.1", e.session.listen_port()))
            try:
                while True:
                    seen.append(bdecode(node.recv(65536)))
            except TimeoutError:
                pass
            if {b"q", b"r"} <= {m[b"y"] for m in seen}:
                break
        if os.environ.get("TW_SHOW"):
            print("\nDHT:", *seen[:3], sep="\n  ")
        self.assertIn(b"r", {m[b"y"] for m in seen}, "it never answered")
        for m in seen:
            self.assertNotIn(b"v", m)


if __name__ == "__main__":
    unittest.main()
