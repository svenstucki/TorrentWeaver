// What the engine needs to know about connected peers, and how it reaches them.

#pragma once

#include <libtorrent/io_context.hpp>
#include <libtorrent/socket.hpp>
#include <libtorrent/torrent_handle.hpp>

#include <string>
#include <vector>

namespace tw {

struct peer_summary
{
	std::string ip;
	int port = 0;               // where it listens, if `reachable`
	bool reachable = false;     // we know a port to connect to it on
	int held = 0;               // pieces of `needed` it has
	int sole = 0;               // ...that no other connected peer has
	double share = 0;           // fraction of the torrent it has
};

// Connected peers of a torrent and what they have of `needed` ('\1' for every
// piece we need from it). Peers that have none of them join peer class `cls`,
// the others leave it; -1 for none. They don't start there, because that would
// hold up our handshake and requests to those that turn out to have some. Peers outside the global peer class, on
// this computer, never join. When there are too many connections, libtorrent
// parts with those that have none first, and with the only peer that has some
// piece last. Waits for the network thread.
std::vector<peer_summary> scan_peers(lt::io_context& ioc, lt::torrent_handle const& h
	, std::string const& needed, int cls);

// Connect to a peer now, forgetting earlier failed attempts, unless it is
// connected already or the connection limits are reached.
void call_peer(lt::io_context& ioc, lt::torrent_handle const& h, lt::tcp::endpoint const& ep);

// Like call_peer, but only for a peer that libtorrent doesn't know in this
// swarm. Forget it afterwards if it isn't there. Waits for the network thread.
enum class attempt { made, known, no_room };
attempt try_peer(lt::io_context& ioc, lt::torrent_handle const& h, lt::tcp::endpoint const& ep);

// Remove a peer added by try_peer that isn't connected, unless trackers, the
// DHT or other peers told libtorrent about it too. Returns false while an
// attempt to connect is still going on. Waits for the network thread.
bool forget_peer(lt::io_context& ioc, lt::torrent_handle const& h, lt::tcp::endpoint const& ep);

} // namespace tw
