#include "peers.hpp"

#include <algorithm>
#include <chrono>
#include <future>
#include <memory>

#include <libtorrent/aux_/peer_connection.hpp>
#include <libtorrent/aux_/session_interface.hpp>
#include <libtorrent/aux_/session_settings.hpp>
#include <libtorrent/aux_/torrent.hpp>
#include <libtorrent/aux_/torrent_peer.hpp>
#include <libtorrent/peer_class.hpp>
#include <libtorrent/peer_info.hpp>
#include <libtorrent/settings_pack.hpp>

namespace tw {

namespace {

bool usable(lt::aux::torrent const* t)
{ return t && !t->is_aborted() && !t->is_paused() && t->valid_metadata(); }

// Runs `f` on the network thread and waits for what it returns. That thread
// stops when the session closes, and `f` throws if the torrent was removed.
template <typename T, typename F>
T ask(lt::io_context& ioc, T fallback, F f)
{
	auto answer = std::make_shared<std::promise<T>>();
	auto done = answer->get_future();
	post(ioc, [answer, fallback, f = std::move(f)] {
		T ret = fallback;
		try { ret = f(); }
		catch (std::exception const&) {}
		answer->set_value(std::move(ret));
	});
	if (done.wait_for(std::chrono::seconds(10)) != std::future_status::ready) return fallback;
	return done.get();
}

lt::aux::torrent_peer* find(lt::aux::torrent& t, lt::tcp::endpoint const& ep)
{
	auto const same = t.find_peers(ep.address());
	auto const i = std::find_if(same.first, same.second
		, [&](auto const* p) { return p->port == ep.port(); });
	return i == same.second ? nullptr : *i;
}

// Adds the peer to the torrent's list if needed. Returns whether it connects.
bool connect(lt::aux::torrent& t, lt::tcp::endpoint const& ep)
{
	auto* p = t.add_peer(ep, lt::peer_info::resume_data);
	if (!p || p->connection || p->banned) return false;
	t.clear_failcount(p);
	auto& ses = t.session();
	if (!t.want_peers() || ses.num_connections()
		>= ses.settings().get_int(lt::settings_pack::connections_limit))
		return false;
	return t.connect_to_peer(p);
}

} // anonymous namespace

std::vector<peer_summary> scan_peers(lt::io_context& ioc, lt::torrent_handle const& h
	, std::string const& needed, int const cls)
{
	return ask(ioc, std::vector<peer_summary>(), [h, needed, cls] {
		std::vector<peer_summary> ret;
		auto t = h.native_handle();
		if (!usable(t.get())) return ret;
		int const num_pieces = t->torrent_file().num_pieces();
		std::vector<lt::piece_index_t> wanted;
		for (int i = 0; i < std::min(num_pieces, int(needed.size())); ++i)
			if (needed[std::size_t(i)] == '\1') wanted.emplace_back(i);

		std::vector<lt::aux::peer_connection*> peers;
		for (auto* pc : *t)
			if (pc->type() == lt::connection_type::bittorrent && !pc->is_disconnecting()
				&& !pc->is_connecting() && !pc->in_handshake())
				peers.push_back(pc);

		// how many of these peers have each wanted piece, and one that does
		std::vector<int> held(peers.size()), sole(peers.size());
		for (auto const piece : wanted)
		{
			int holders = 0;
			std::size_t last = 0;
			for (std::size_t i = 0; i < peers.size(); ++i)
			{
				if (!peers[i]->has_piece(piece)) continue;
				++held[i];
				++holders;
				last = i;
			}
			if (holders == 1) ++sole[last];
		}

		auto& pool = t->session().peer_classes();
		lt::peer_class_t const c{static_cast<std::uint32_t>(cls)};
		for (std::size_t i = 0; i < peers.size(); ++i)
		{
			auto* pc = peers[i];
			peer_summary s;
			s.ip = pc->remote().address().to_string();
			s.port = pc->remote().port();
			if (auto const* p = pc->peer_info_struct(); p && p->connectable)
			{
				s.port = p->port;
				s.reachable = true;
			}
			s.held = held[i];
			s.sole = sole[i];
			s.share = double(pc->num_have_pieces()) / num_pieces;
			pc->set_worth(s.sole ? 2 : s.held ? 1 : 0);
			// like the torrents' limits, only where the global one applies
			bool const limited = !s.held && pc->knows_pieces()
				&& pc->has_class(lt::peer_class_t{0});
			if (cls >= 0 && limited) pc->add_class(pool, c);
			else if (cls >= 0) pc->remove_class(pool, c);
			ret.push_back(std::move(s));
		}
		return ret;
	});
}

void call_peer(lt::io_context& ioc, lt::torrent_handle const& h, lt::tcp::endpoint const& ep)
{
	post(ioc, [h, ep] {
		try
		{
			// without room now, libtorrent will try it later
			auto t = h.native_handle();
			if (usable(t.get())) connect(*t, ep);
		}
		catch (std::exception const&) {} // the torrent was removed meanwhile
	});
}

attempt try_peer(lt::io_context& ioc, lt::torrent_handle const& h, lt::tcp::endpoint const& ep)
{
	return ask(ioc, attempt::no_room, [h, ep] {
		auto t = h.native_handle();
		if (!usable(t.get())) return attempt::no_room;
		if (find(*t, ep)) return attempt::known;
		if (!connect(*t, ep))
		{
			t->forget_peer(ep);
			return attempt::no_room;
		}
		// Once is enough: this puts off the next attempt until after we forget
		// the peer. Connecting resets it.
		if (auto* p = find(*t, ep)) p->failcount = 8;
		return attempt::made;
	});
}

bool forget_peer(lt::io_context& ioc, lt::torrent_handle const& h, lt::tcp::endpoint const& ep)
{
	return ask(ioc, false, [h, ep] {
		auto t = h.native_handle();
		if (!t || t->is_aborted()) return true;
		if (auto const* p = find(*t, ep); p && p->connection)
		{
			auto const* pc = static_cast<lt::aux::peer_connection const*>(p->connection);
			return !pc->is_connecting() && !pc->in_handshake();
		}
		t->forget_peer(ep);
		return true;
	});
}

} // namespace tw
