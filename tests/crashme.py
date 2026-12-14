"""Runs a download until it is done, or until the test kills it."""

import json
import sys

from torrentweaver.engine import Engine

if __name__ == "__main__":
    root, peers, settings = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3])
    e = Engine(root, settings, plan_interval=0.1, checkpoint_interval=0.15, limit_loopback=True)
    for key, port in peers:
        e.session.connect_peer(key, "127.0.0.1", port)
    print("started", flush=True)
    print("done" if e.run() else "stopped", flush=True)
    e.close()
