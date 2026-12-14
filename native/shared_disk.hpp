// Plugs tw::store into libtorrent as its disk subsystem.

#pragma once

#include "store.hpp"

#include <libtorrent/add_torrent_params.hpp>
#include <libtorrent/session_params.hpp>
#include <libtorrent/torrent_handle.hpp>

namespace tw {

lt::disk_io_constructor_type shared_disk_constructor(std::shared_ptr<store> st);

// Ties a torrent to its store key and has passed pieces committed.
void attach(lt::add_torrent_params& p, std::shared_ptr<store> st, int key);

// Tell libtorrent that every block of `piece` the store can already supply is
// downloaded, so it only asks peers for the rest. The torrent still verifies
// the assembled piece itself.
void borrow_blocks(lt::io_context& ioc, std::shared_ptr<store> st, lt::torrent_handle const& h
	, int key, int piece);

// Call after giving a torrent something to download. libtorrent remembers that
// a torrent was finished, when known seeds are of no use, and only looks again
// when it has some other peer to connect to. If all it knows are seeds, it
// would never connect to anybody again.
void refresh_peers(lt::io_context& ioc, lt::torrent_handle const& h);

} // namespace tw
