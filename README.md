# TorrentWeaver

Completes poorly seeded downloads by combining several torrents.

Popular files often exist in many torrents: other releases, other folder names,
other piece sizes. When each swarm is missing something, an ordinary client gets
stuck in all of them. TorrentWeaver treats the torrents as sources for one
download. A byte verified through any of them counts for all of them.

It handles v1, v2 and hybrid torrents, and magnet links. Completion comes first;
speed is secondary.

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
./tw compare one.torrent two.torrent            # what do they have in common?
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

`tw run` can stay up for weeks. "Not held by any connected peer" in its status is
the amount that no swarm can supply right now; it keeps looking. The time left is
for the rest, at the current speed. Per torrent, `pieces` is how much of it we have, and
`swarm` how much of what we still need from it the connected peers hold: pieces
with bytes of wanted files that we still lack. A file that is only a weak candidate,
or similar, counts for the bytes that no better source holds. `-` means we need
nothing from it. `total sent` is what we uploaded of it, in all runs together,
without protocol overhead. If you find
another torrent with the file, `tw add -c` it to the running download. To add several
over time, keep `tw add -i` open in a second window and paste paths or magnet links.

You can add targets at any time too, even to a finished download: add the torrent
without `-c`, then `tw run` again. A target means all of its files; single files can't
be picked, and a contributor can't be turned into a target later.

Finished files appear under the target torrent's own names. Everything else is in
`DIR/.torrentweaver`. Existing files are never overwritten.

### Settings

`tw run` reads `~/.config/torrentweaver/settings.toml` when it starts, if the file
exists:

```toml
# Speed limits in KiB/s (1 KiB = 1024 bytes). 0, or leaving a line out, means no limit.
max_upload_speed = 500
max_download_speed = 5000

# false: protocol overhead doesn't count towards the limits.
rate_limit_ip_overhead = false

# Upload for all torrents together whose connected peers have nothing we need.
unhelpful_upload_speed = 1
```

The limits apply to all peers of one running `tw run` together, including peers on
your local network, but not to other programs on the same computer. If you run
several downloads at once, each gets its own limit.

By default they cover protocol overhead. A very low upload limit then slows downloads
too, because acknowledging received data counts as upload: in tests, downloads reached
15 to 30 times the upload limit. With `rate_limit_ip_overhead = false` they are not
held back, and the real upload is somewhat above the limit while downloading fast.

Peers mostly give to those who give to them. With `unhelpful_upload_speed`, torrents
whose connected peers hold nothing we still need (`swarm` is 0% or `-` in the status)
share that upload limit, and the rest of `max_upload_speed` goes to the swarms that
give. A torrent leaves the group as soon as a peer has something for us. Other
programs on the same computer are exempt here too.

`--max-up` and `--max-down` override the file for one run, and `--settings FILE` reads
another file. A misspelt or invalid setting is an error. Changes take effect at the next
`tw run`.

### Other options

`--peer IP:PORT` always tries this peer, for every torrent. Use it for another client on
the same computer, which is often not found otherwise: `--peer 127.0.0.1:43231`, with
the port that client accepts incoming connections on.

`--seed` keeps uploading afterwards, `--recheck` hashes
everything on disk first, `--stall-after` sets how long a silent swarm gets before
another is tried, and `--set NAME=VALUE` passes any libtorrent setting (for example
`--set outgoing_interfaces=tun0`).

### Privacy

As with any BitTorrent client, your IP address is visible to every swarm you join, and
verified data is uploaded to its peers. Only add torrents you may share.

The program does not say what it is. No name or version, neither its own nor
libtorrent's, is sent to trackers, peers, web seeds, the DHT or your router:

- Peer IDs are entirely random, and differ per torrent and per connection.
- Trackers see the user agent `curl/7.81.0`, libtorrent's choice for anonymous use. Web
  seeds see none.
- The peer handshake has no client name, nor the fields that only libtorrent sends.
- DHT messages carry no version. libtorrent has no setting for that, so
  `scripts/build.sh` applies a small patch from `patches/`.
- The DHT is joined through commonly used servers instead of libtorrent's own.

This does not make you anonymous. Somebody who studies the traffic closely can still
tell libtorrent by its behaviour, and local peer discovery announces your torrents'
hashes on your own network (`--set enable_lsd=false` turns it off).

Private trackers that only admit known clients will refuse an unknown one. For those,
`--set user_agent=…` and `--set peer_fingerprint=…` override the values above.

## How it works

**Matching.** Equal v2 Merkle roots settle it. So do equal v1 piece hashes where
piece size and alignment agree. Otherwise files of equal size are *candidates*:
once one torrent has verified some bytes, they are hashed against the other
torrent's pieces. That needs no peers in the other swarm. Short pieces and runs of
zeros are not accepted as proof.

**Shared storage.** Files proven identical share one file on disk. libtorrent's disk
layer is replaced (`native/`), so every torrent reads and writes the same bytes.
Incoming blocks wait in a staging area and reach the shared file only after
their piece passes the hash of the torrent they came from.

**Verification.** Each torrent keeps its own record of passed pieces, and verified
byte ranges are derived from those records alone. A piece assembled from other
torrents' data must still pass this torrent's hash. If shared data ever fails one,
the files are separated again and each torrent keeps what it verified.

**Scheduling.** Torrents cut a file at different places, so missing bytes are split
at every piece boundary of every torrent. Each stretch has a rarity: the number of
peers holding it across all swarms. The rarest go first, each to the piece that
wastes the least. Inside a piece, only blocks missing from shared storage are requested.

**Nearly identical files**, such as the same recording with different tags, are kept
apart but still exchange the pieces that match.

**Interruptions.** Data is synced to disk before it is recorded as verified, so a
crash costs about a minute of progress at most. Finished files that changed on disk
are checked at the next start.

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

## Layout

| Path | Contents |
|---|---|
| `native/` | C++: shared storage, libtorrent disk backend, Python bindings |
| `patches/` | Changes to libtorrent, applied by the build script |
| `torrentweaver/engine.py` | Ties it together: sharing, merging, splitting, saving |
| `torrentweaver/planner.py` | Which piece from which swarm |
| `torrentweaver/matching.py` | Which files are the same |
| `torrentweaver/verify.py` | Independent check of the result |
