# TorrentWeaver

Completes poorly seeded downloads by combining several torrents.

Popular files often exist in several torrents: under other names, in other folders,
or with other piece sizes. When each swarm is missing something, an ordinary client
gets stuck in all of them. TorrentWeaver treats the torrents as sources for one
download. Data verified in one torrent is used by all of them.

It handles v1, v2 and hybrid torrents, and magnet links. It aims to finish a
download, not to be fast.

## Build

Needs a C++17 compiler, CMake, Ninja, `patch`, OpenSSL 3, Python 3.11+ and
[uv](https://docs.astral.sh/uv/). Built and tested on macOS (arm64) with Python
3.13 only.

```bash
scripts/build.sh
```

This fetches the libtorrent and Boost sources and pybind11 into the project
folder and installs nothing elsewhere. The first build takes one to two minutes.

## Use

```bash
./tw add ~/dl/film one.torrent                  # a target: you want its files
./tw add -c ~/dl/film two.torrent 'magnet:?…'   # contributors: they only help
./tw run ~/dl/film                              # until complete; Ctrl-C any time
```

| Command | Purpose |
|---|---|
| `tw add DIR TORRENT...` | Add targets, or contributors with `-c`. Works while `run` is active. |
| `tw add -i DIR` | Paste contributors one after the other; each is added at once. |
| `tw run DIR` | Download until every wanted file is complete. Running it again resumes. |
| `tw status DIR [-f] [-r]` | Progress per torrent, per file (`-f`), and missing byte ranges (`-r`). |
| `tw matches DIR` | Which files were recognised as the same, and on what evidence. |
| `tw compare FILES...` | Match `.torrent` files against each other without downloading. |
| `tw verify DIR` | Hash the files on disk against every torrent again. |
| `tw clean DIR` | Delete the working data when you are done. |

Finished files appear under the target torrent's own names. Everything else is in
`DIR/.torrentweaver`. Existing files are never overwritten.

### Status

`tw status DIR` shows the progress, and so does `tw run` while it is running:

```
70.7% of 4.0 GiB, 5/78 files, ratio 0.005, down 1.2 MiB/s, up 4.5 KiB/s
pieces   swarm      download        upload  total rcvd  total sent  seeds  peers  role    torrent
 70.7%   12.0%     1.2 MiB/s     4.0 KiB/s     2.8 GiB    12.3 MiB      0      5  target  Film
 27.2%    0.0%         0 B/s       512 B/s    40.1 MiB     1.1 MiB      0      2  helper  Film.Remux
peers with needed pieces: 3 connected, 9 away; 2 of 40 peers tried in other swarms had the torrent
940.0 MiB not available in any swarm, 3 min left for the available pieces
```

The ratio is what all torrents sent, divided by what they received, over all runs.
The line below the torrents is about [finding peers](#peers). The last line says how
much of your files no connected peer has right now. `tw run` keeps looking for it. The
time left covers the rest, at the current speed.

| Column | Meaning |
|---|---|
| `pieces` | Share of this torrent's pieces that are verified |
| `swarm` | Share of the pieces still needed from this torrent that its connected peers have; `-` if nothing more is needed from it |
| `total rcvd` | Downloaded for this torrent over all runs, without protocol overhead |
| `total sent` | Uploaded from this torrent over all runs, without protocol overhead |

With `-f`, `tw status` also lists every wanted file, finished ones first, then the most
complete.

### Adding torrents

`tw run` can stay up for weeks. If you find another torrent with a file you are
missing, `tw add -c` it to the running download. To add several over time, keep
`tw add -i DIR` open in a second window and paste paths or magnet links.

You can add targets at any time too, even to a finished download: add the torrent
without `-c`, then `tw run` again. A target means all of its files. Single files
can't be picked, and a contributor can't be turned into a target later.

### Settings

`tw run` reads `~/.config/torrentweaver/settings.toml` when it starts, if the file
exists:

```toml
# Speed limits in KiB/s (1 KiB = 1024 bytes). 0, or leaving a line out, means no limit.
max_upload_speed = 500
max_download_speed = 5000

# false: protocol overhead doesn't count towards the limits.
rate_limit_ip_overhead = false

# Upload for all peers together that have nothing you need.
unhelpful_upload_speed = 1
```

The limits apply to all peers of one running `tw run` together, including peers on
your local network, but not to other programs on the same computer. If you run
several downloads at once, each gets its own limit.

By default they cover protocol overhead. A very low upload limit then slows downloads
too, because acknowledging received data counts as upload: in tests, downloads reached
15 to 30 times the upload limit. With `rate_limit_ip_overhead = false` they are not
held back, and the real upload is somewhat above the limit while downloading fast.

Peers mainly upload to peers that upload to them. With `unhelpful_upload_speed`, all
peers that have nothing you still need share that upload limit, and those that do have
something get the rest. It takes about a second to find out what a new peer has, and
a peer leaves the group when it gets something you need. Other programs on the same
computer are exempt here too.

`--max-up` and `--max-down` override the file for one run, and `--settings FILE` reads
another file. A misspelt or invalid setting is an error. Changes take effect at the next
`tw run`.

### Other options for `tw run`

| Option | Effect |
|---|---|
| `--peer IP:PORT` | Always try this peer, for every torrent. Use it for another client on the same computer, which is often not found otherwise: `--peer 127.0.0.1:43231`, with the port that client accepts incoming connections on. |
| `--seed` | Keep running and uploading when the download is complete. |
| `--recheck` | Hash everything on disk before starting. |
| `--stall-after SECONDS` | Try another swarm when one delivers nothing for this long (default 120). |
| `--port PORT` | Listening port (default 6881). |
| `--no-dht` | Don't use the DHT. |
| `--limit-loopback` | Apply the speed limits to other programs on the same computer as well. |
| `--set NAME=VALUE` | Any libtorrent setting, for example `--set outgoing_interfaces=tun0`. |
| `-v` | Log lines instead of a live display. |

### Privacy

As with any BitTorrent client, your IP address is visible to every swarm you join, and
verified data is uploaded to its peers. Only add torrents you may share.

TorrentWeaver doesn't identify itself: no name or version, neither its own nor
libtorrent's, is sent to trackers, peers, web seeds, the DHT or your router.

- Peer IDs are entirely random, and differ per torrent and per connection.
- Trackers see the user agent `curl/7.81.0`, libtorrent's choice for anonymous use. Web
  seeds see none.
- The peer handshake has no client name, nor the fields that only libtorrent sends.
- DHT messages carry no version. libtorrent has no setting for that, so
  `scripts/build.sh` applies a small patch from `patches/`.
- The DHT is joined through commonly used servers instead of libtorrent's own.

Peers can learn which torrents you combine, because `tw run` [tries the peers of one
torrent in the swarms of the others](#peers). Private torrents are left out of this.

This does not make you anonymous. Somebody who studies the traffic closely can still
tell libtorrent by its behaviour, and local peer discovery announces your torrents'
hashes on your own network (`--set enable_lsd=false` turns it off).

Private trackers that only admit known clients will refuse an unknown one. For those,
`--set user_agent=…` and `--set peer_fingerprint=…` override the values above.

## How it works

### Matching

Files with the same v2 Merkle root are the same. So are files whose v1 piece hashes
match, where piece size and alignment agree. Otherwise files of equal size are
*candidates*: once one torrent has verified some bytes, they are hashed against the
other torrent's pieces. That needs no peers in the other swarm. Short pieces and runs
of zeros are not accepted as proof.

Candidates that look alike, by name, extension or a size that no other file in
either torrent has, are planned as one file until a hash shows otherwise. The
others, and nearly identical files (see below), are only asked for bytes that no
better source can supply.

### Shared storage

Files proven identical share one file on disk. libtorrent's disk layer is replaced
(`native/`), so every torrent reads and writes the same bytes. Incoming blocks wait
in a staging area and reach the shared file only after their piece passes the hash
of the torrent they came from.

Data is synced to disk before it is recorded as verified, so a crash costs about a
minute of progress at most. Finished files that changed on disk are checked at the
next start.

### Verification

Each torrent keeps its own record of passed pieces, and verified byte ranges are
derived from those records alone. A piece assembled from other torrents' data must
still pass this torrent's hash. If shared data ever fails one, the files are
separated again and each torrent keeps what it verified.

Nearly identical files, such as the same recording with different tags, are kept
apart but still exchange the pieces that match.

A torrent can contain zeros in place of real data if the person who created it only had
an incomplete copy. `tw matches` lists such files as `similar`. Their intact pieces are
used, but pieces known to be all zeros are not requested.

### Scheduling

Torrents cut a file at different places, so missing bytes are split at every piece
boundary of every torrent. Each stretch has a rarity: the number of peers holding it
across all swarms. The rarest go first, each to the piece that wastes the least.
Inside a piece, only blocks missing from shared storage are requested.

### Peers

A rare piece may depend on one peer that is online now and then, so `tw run` keeps
track of the peers that have pieces you need:

- They are remembered for 30 days, across restarts. When one leaves, it is called back
  within a minute, then less often, down to every ten minutes.
- When there are too many connections, peers that have nothing you need are dropped
  first. The only peer that has a piece is not dropped to make room for a new one.
- Whoever shares one version of something often has another. Every peer is therefore
  tried once a day in the swarms of your other torrents, ten peers every 30 seconds.
  Private torrents don't take part, neither with their peers nor their swarms.
- Torrents whose connected peers lack a piece you need look for peers in the DHT every
  5 minutes, others every 15. Trackers are not asked more often than they want.

### What "complete" means

The log line of each finished file names the evidence, and so does
`tw status --json`:

- `whole-file v2 hash of X`: the entire file matches the hash in torrent X.
- `every piece of X`: every piece of X that touches the file passed.
- `stitched`: every byte passed some torrent's hash, but no single torrent confirms
  the whole file, because pieces at its edges also contain parts of files that are
  still missing. It becomes one of the above if those arrive.

## Limits

- Files must have the same size, and matching data must be at the same position. Data
  shifted by an insertion is not found.
- If no verified piece connects two same-size files, nothing proves they are the
  same. Both are then used as possible sources, but never mixed without proof.
- A torrent cannot be removed from a download once added.
- If you move or delete a finished file before `tw clean`, the next `run` fetches it again.
- A file wanted by two target torrents is stored once and hard-linked, so editing
  one copy in place changes both.

## Tests

```bash
.venv/bin/python -m unittest -v
```

They run real swarms on localhost, with seeds that use libtorrent's own storage and
are missing chosen parts. `tests/test_random.py` compares random scenarios with what
the swarms could supply in theory; `TW_ROUNDS=100 TW_SEED=1` runs more of them.

One after the other they take about eight minutes. Most of that is waiting, so
running the test files in parallel takes about three:

```bash
ls tests/test_*.py | sed 's|/|.|; s|\.py$||' | xargs -P 4 -n 1 .venv/bin/python -m unittest
```

## Layout

| Path | Contents |
|---|---|
| `native/` | C++: shared storage, libtorrent disk backend, access to peers, Python bindings |
| `patches/` | Changes to libtorrent, applied by the build script |
| `scripts/build.sh` | Fetches the dependencies and builds |
| `tw` | Runs the program with the project's own Python |
| `torrentweaver/cli.py` | The `tw` commands and the status display |
| `torrentweaver/engine.py` | Main loop: shared files, merging and splitting, peers, saving the state |
| `torrentweaver/planner.py` | Which piece from which swarm |
| `torrentweaver/matching.py` | Which files are the same |
| `torrentweaver/metainfo.py` | Reading torrent metadata |
| `torrentweaver/ranges.py` | Sets of byte ranges |
| `torrentweaver/db.py` | The saved state, in SQLite |
| `torrentweaver/settings.py` | The settings file |
| `torrentweaver/verify.py` | Independent check of the result |

## License

BSD 3-Clause, see [LICENSE](LICENSE). The files in `patches/` change libtorrent and
are under libtorrent's own license, also BSD 3-Clause.

A built `torrentweaver/_native*.so` contains libtorrent (BSD 3-Clause), Boost
(Boost Software License 1.0) and pybind11 (BSD 3-Clause), and uses OpenSSL 3
(Apache 2.0). If you pass it on, include their license notices. Apart from the
excerpts in the patches, this repository contains none of their code: the build
script downloads it.
