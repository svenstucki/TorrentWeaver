#include "peers.hpp"
#include "shared_disk.hpp"

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <set>

#include <libtorrent/alert_types.hpp>
#include <libtorrent/bdecode.hpp>
#include <libtorrent/bencode.hpp>
#include <libtorrent/create_torrent.hpp>
#include <libtorrent/load_torrent.hpp>
#include <libtorrent/magnet_uri.hpp>
#include <libtorrent/peer_info.hpp>
#include <libtorrent/read_resume_data.hpp>
#include <libtorrent/session.hpp>
#include <libtorrent/session_params.hpp>
#include <libtorrent/torrent_info.hpp>
#include <libtorrent/torrent_status.hpp>
#include <libtorrent/version.hpp>
#include <libtorrent/write_resume_data.hpp>

namespace py = pybind11;
using namespace py::literals;

namespace {

using release_gil = py::call_guard<py::gil_scoped_release>;

py::bytes to_bytes(std::string const& s) { return py::bytes(s); }
template <typename Hash>
py::bytes hash_bytes(Hash const& h) { return py::bytes(h.data(), std::size_t(h.size())); }

// Everything the matching and verification code needs to know about a torrent.
py::dict describe(lt::torrent_info const& ti)
{
	auto const& fs = ti.layout();
	bool const v1 = ti.info_hashes().has_v1();
	bool const v2 = ti.info_hashes().has_v2();

	py::list files;
	for (auto const i : fs.file_range())
	{
		auto const root = v2 && !fs.pad_file_at(i) ? fs.root(i) : lt::sha256_hash();
		files.append(py::make_tuple(
			py::bytes(fs.file_path(i)), fs.file_offset(i), fs.file_size(i), fs.pad_file_at(i)
			, root.is_all_zeros() ? py::object(py::none()) : py::object(hash_bytes(root))));
	}
	std::string hashes;
	if (v1)
		for (auto const p : fs.piece_range())
			hashes += ti.hash_for_piece(p).to_string();

	auto const info = ti.info_section();
	py::dict d;
	d["name"] = py::bytes(ti.name());
	d["piece_length"] = fs.piece_length();
	d["num_pieces"] = fs.num_pieces();
	d["total_size"] = fs.total_size();
	d["private"] = ti.priv();
	d["info_hash_v1"] = v1 ? py::object(hash_bytes(ti.info_hashes().v1)) : py::object(py::none());
	d["info_hash_v2"] = v2 ? py::object(hash_bytes(ti.info_hashes().v2)) : py::object(py::none());
	d["files"] = files;
	d["piece_hashes"] = to_bytes(hashes);
	d["info"] = py::bytes(info.data(), std::size_t(info.size()));
	return d;
}

py::dict parse_info(std::string const& info)
{
	lt::error_code ec;
	lt::bdecode_node const n = lt::bdecode(info, ec);
	if (ec) throw py::value_error("invalid info dictionary: " + ec.message());
	lt::torrent_info const ti(n, ec, lt::load_torrent_limits{}, lt::from_info_section);
	if (ec) throw py::value_error("invalid info dictionary: " + ec.message());
	return describe(ti);
}

py::dict parse_torrent(std::string const& data)
{
	lt::add_torrent_params atp;
	try { atp = lt::load_torrent_buffer(data); }
	catch (std::exception const& e) { throw py::value_error(std::string("invalid torrent: ") + e.what()); }
	py::dict d = describe(*atp.ti);

	py::dict layers;
	lt::error_code ec;
	lt::bdecode_node const n = lt::bdecode(data, ec);
	if (auto const l = n.dict_find_dict("piece layers"))
		for (int i = 0; i < l.dict_size(); ++i)
		{
			auto const item = l.dict_at(i);
			layers[py::bytes(std::string(item.first))] = py::bytes(std::string(item.second.string_value()));
		}
	d["piece_layers"] = layers;
	d["trackers"] = atp.trackers;
	d["url_seeds"] = atp.url_seeds;
	return d;
}

py::dict parse_magnet(std::string const& uri)
{
	lt::error_code ec;
	auto const atp = lt::parse_magnet_uri(uri, ec);
	if (ec) throw py::value_error("invalid magnet link: " + ec.message());
	py::dict d;
	d["name"] = py::bytes(atp.name);
	d["info_hash_v1"] = atp.info_hashes.has_v1() ? py::object(hash_bytes(atp.info_hashes.v1)) : py::object(py::none());
	d["info_hash_v2"] = atp.info_hashes.has_v2() ? py::object(hash_bytes(atp.info_hashes.v2)) : py::object(py::none());
	d["trackers"] = atp.trackers;
	return d;
}

// `files` are (path inside base_dir, size), in the order they should appear.
py::bytes create_torrent(std::string const& base_dir
	, std::vector<std::pair<std::string, std::int64_t>> const& files, int const piece_size
	, std::string const& version, std::vector<std::string> const& trackers
	, std::vector<std::string> const& url_seeds)
{
	std::vector<char> buf;
	{
		py::gil_scoped_release rel;
		std::vector<lt::create_file_entry> entries;
		for (auto const& f : files) entries.emplace_back(f.first, f.second);
		lt::create_flags_t flags{};
		if (version == "v1") flags = lt::create_torrent::v1_only;
		else if (version == "v2") flags = lt::create_torrent::v2_only;
		else if (version != "hybrid") throw std::invalid_argument("version must be v1, v2 or hybrid");
		lt::create_torrent ct(std::move(entries), piece_size, flags);
		for (auto const& t : trackers) ct.add_tracker(t);
		for (auto const& u : url_seeds) ct.add_url_seed(u);
		lt::set_piece_hashes(ct, base_dir);
		buf = ct.generate_buf();
	}
	return py::bytes(buf.data(), buf.size());
}

void apply_settings(lt::settings_pack& pack, py::dict const& settings)
{
	for (auto const& kv : settings)
	{
		auto const name = py::cast<std::string>(kv.first);
		int const s = lt::setting_by_name(name);
		if (s < 0) throw py::key_error("unknown libtorrent setting: " + name);
		switch (s & lt::settings_pack::type_mask)
		{
			case lt::settings_pack::string_type_base: pack.set_str(s, py::cast<std::string>(kv.second)); break;
			case lt::settings_pack::int_type_base: pack.set_int(s, py::cast<int>(kv.second)); break;
			case lt::settings_pack::bool_type_base: pack.set_bool(s, py::cast<bool>(kv.second)); break;
		}
	}
}

class session
{
public:
	session(py::dict const& settings, std::shared_ptr<tw::store> st, bool const limit_loopback)
		: m_store(std::move(st))
	{
		lt::session_params p;
		apply_settings(p.settings, settings);
		p.settings.set_int(lt::settings_pack::alert_mask, int(static_cast<std::uint32_t>(
			lt::alert_category::error | lt::alert_category::status | lt::alert_category::storage
			| lt::alert_category::piece_progress | lt::alert_category::tracker
			| lt::alert_category::connect)));
		// losing a piece event would only cost time, but resume data must arrive
		p.settings.set_int(lt::settings_pack::alert_queue_size, 100000);
		if (m_store) p.disk_io_constructor = tw::shared_disk_constructor(m_store);
		py::gil_scoped_release rel;
		m_ses = std::make_unique<lt::session>(std::move(p));
		if (m_store) limit_local_peers(limit_loopback);
	}

	~session() { close(); }

	void close()
	{
		if (!m_ses) return;
		// pybind11 destroys objects with the GIL held
		if (PyGILState_Check())
		{
			py::gil_scoped_release rel;
			m_ses.reset();
		}
		else m_ses.reset();
	}

	// libtorrent exempts peers on local networks from the rate limits. We
	// promise a maximum, so they count towards the global limit as well. Other
	// programs on this computer don't: that traffic never reaches a network.
	void limit_local_peers(bool const loopback)
	{
		lt::ip_filter f = m_ses->get_peer_class_filter();
		auto const global = std::uint32_t(1) << static_cast<std::uint32_t>(lt::session::global_peer_class_id);
		auto const ranges = f.export_filter();
		for (auto const& r : std::get<0>(ranges)) f.add_rule(r.first, r.last, r.flags | global);
		for (auto const& r : std::get<1>(ranges)) f.add_rule(r.first, r.last, r.flags | global);
		if (!loopback)
		{
			auto const local = std::uint32_t(1) << static_cast<std::uint32_t>(lt::session::local_peer_class_id);
			f.add_rule(lt::make_address("127.0.0.0"), lt::make_address("127.255.255.255"), local);
			f.add_rule(lt::make_address("::1"), lt::make_address("::1"), local);
		}
		m_ses->set_peer_class_filter(f);
	}

	void apply(py::dict const& settings)
	{
		lt::settings_pack p;
		apply_settings(p, settings);
		ses().apply_settings(std::move(p));
	}

	int listen_port() { return ses().listen_port(); }

	// Exactly one of torrent, info, magnet describes the torrent. `resume`
	// restores peers, trackers and v2 hash trees; which pieces we have comes
	// only from `have` and `unfinished`.
	void add(int const key, std::optional<std::string> const& torrent
		, std::optional<std::string> const& info, std::optional<std::string> const& magnet
		, std::optional<std::string> const& resume, std::optional<std::string> const& have
		, std::map<int, std::string> const& unfinished, std::string const& save_path
		, std::vector<std::string> const& trackers)
	{
		lt::add_torrent_params p;
		if (torrent) p = lt::load_torrent_buffer(*torrent);
		else if (magnet) p = lt::parse_magnet_uri(*magnet);
		if (resume)
		{
			lt::error_code ec;
			auto r = lt::read_resume_data(*resume, ec);
			if (!ec)
			{
				if (!r.ti) r.ti = p.ti;
				if (r.merkle_trees.empty())
				{
					r.merkle_trees = p.merkle_trees;
					r.merkle_tree_mask = p.merkle_tree_mask;
					r.verified_leaf_hashes = p.verified_leaf_hashes;
				}
				for (auto const& t : p.trackers)
					if (std::find(r.trackers.begin(), r.trackers.end(), t) == r.trackers.end())
						r.trackers.push_back(t);
				for (auto const& u : p.url_seeds)
					if (std::find(r.url_seeds.begin(), r.url_seeds.end(), u) == r.url_seeds.end())
						r.url_seeds.push_back(u);
				if (!r.info_hashes.has_v1() && !r.info_hashes.has_v2()) r.info_hashes = p.info_hashes;
				// the engine sets limits afresh every time
				r.upload_limit = r.download_limit = -1;
				p = std::move(r);
			}
		}
		if (info && !p.ti)
		{
			lt::error_code ec;
			lt::bdecode_node const n = lt::bdecode(*info, ec);
			if (!ec) p.ti = std::make_shared<lt::torrent_info>(n, ec, lt::load_torrent_limits{}, lt::from_info_section);
			if (ec) throw py::value_error("invalid info dictionary: " + ec.message());
		}
		for (auto const& t : trackers) p.trackers.push_back(t);

		p.piece_priorities.clear();
		p.file_priorities.clear();
		p.renamed_files.clear();
		p.flags = torrent_flags_for(bool(m_store));
		if (m_store)
		{
			p.have_pieces.clear();
			p.unfinished_pieces.clear();
			if (have)
			{
				p.have_pieces.resize(int(have->size()), false);
				for (int i = 0; i < int(have->size()); ++i)
					if ((*have)[std::size_t(i)] == '\1') p.have_pieces.set_bit(lt::piece_index_t(i));
			}
			for (auto const& u : unfinished)
			{
				lt::bitfield b(int(u.second.size()), false);
				for (int i = 0; i < int(u.second.size()); ++i)
					if (u.second[std::size_t(i)] == '\1') b.set_bit(i);
				p.unfinished_pieces[lt::piece_index_t(u.first)] = std::move(b);
			}
			// Until the planner has chosen, ask for one piece. Wanting nothing
			// would have the first announce tell trackers that we are done,
			// and they may keep seeds from us until the next one.
			if (p.ti)
			{
				auto const n = std::size_t(p.ti->num_pieces());
				std::size_t missing = 0;
				while (have && missing < std::min(n, have->size()) && (*have)[missing] == '\1') ++missing;
				if (missing < n)
				{
					p.piece_priorities.assign(missing + 1, lt::dont_download);
					p.piece_priorities.back() = lt::low_priority;
				}
			}
			tw::attach(p, m_store, key);
		}
		else p.save_path = save_path;

		py::gil_scoped_release rel;
		lt::torrent_handle const h = ses().add_torrent(std::move(p));
		m_handles[key] = h;
		m_keys[h.id()] = key;
	}

	void remove(int const key)
	{
		auto const h = handle(key);
		py::gil_scoped_release rel;
		m_keys.erase(h.id());
		ses().remove_torrent(h);
		m_handles.erase(key);
	}

	void borrow(int const key, int const piece)
	{ tw::borrow_blocks(ses().get_context(), m_store, handle(key), key, piece); }

	void set_piece_priorities(int const key, std::string const& prio)
	{
		std::vector<lt::download_priority_t> v;
		v.reserve(prio.size());
		for (char const c : prio) v.emplace_back(std::uint8_t(c));
		handle(key).prioritize_pieces(v);
		if (m_store) tw::refresh_peers(ses().get_context(), handle(key));
	}

	// A limit that several peers can share. Bytes per second; 0 for none.
	int create_peer_class(std::string const& name, int const upload, int const download)
	{
		auto const c = ses().create_peer_class(name.c_str());
		auto info = ses().get_peer_class(c);
		info.upload_limit = upload;
		info.download_limit = download;
		ses().set_peer_class(c, info);
		return static_cast<int>(static_cast<std::uint32_t>(c));
	}
	std::vector<int> piece_availability(int const key)
	{
		std::vector<int> v;
		handle(key).piece_availability(v);
		return v;
	}

	// {piece: (blocks downloaded, blocks requested from peers)}
	std::map<int, std::pair<int, int>> partial_pieces(int const key)
	{
		std::map<int, std::pair<int, int>> ret;
		for (auto const& p : handle(key).get_download_queue())
			ret[static_cast<int>(p.piece_index)] = {p.finished + p.writing, p.requested};
		return ret;
	}

	std::optional<std::string> info_section(int const key)
	{
		auto const ti = handle(key).torrent_file();
		if (!ti || !ti->is_valid()) return std::nullopt;
		auto const s = ti->info_section();
		return std::string(s.data(), std::size_t(s.size()));
	}

	// per file, the v2 piece hashes libtorrent has learned; zeros where unknown
	std::vector<std::string> piece_layers(int const key)
	{
		std::vector<std::string> ret;
		for (auto const& f : handle(key).piece_layers())
		{
			std::string s;
			for (auto const& h : f) s += h.to_string();
			ret.push_back(std::move(s));
		}
		return ret;
	}

	void connect_peer(int const key, std::string const& ip, int const port)
	{
		handle(key).connect_peer(lt::tcp::endpoint(
			lt::make_address(ip), std::uint16_t(port)));
	}

	// Connect now, even to a peer libtorrent tried before without success.
	void call_peer(int const key, std::string const& ip, int const port)
	{
		tw::call_peer(ses().get_context(), handle(key), lt::tcp::endpoint(
			lt::make_address(ip), std::uint16_t(port)));
	}

	// Whether it was tried; None if there is no room for more connections.
	// False: libtorrent knows it in this swarm already.
	std::optional<bool> try_peer(int const key, std::string const& ip, int const port)
	{
		auto const a = tw::try_peer(ses().get_context(), handle(key), lt::tcp::endpoint(
			lt::make_address(ip), std::uint16_t(port)));
		if (a == tw::attempt::no_room) return std::nullopt;
		return a == tw::attempt::made;
	}

	bool forget_peer(int const key, std::string const& ip, int const port)
	{
		return tw::forget_peer(ses().get_context(), handle(key), lt::tcp::endpoint(
			lt::make_address(ip), std::uint16_t(port)));
	}

	// (ip, port, reachable, held, sole, share) per peer;
	// see tw::scan_peers
	std::vector<py::tuple> scan_peers(int const key, std::string const& needed, int const cls)
	{
		std::vector<tw::peer_summary> v;
		{
			auto const h = handle(key);
			py::gil_scoped_release rel;
			v = tw::scan_peers(ses().get_context(), h, needed, cls);
		}
		std::vector<py::tuple> ret;
		for (auto const& p : v)
			ret.push_back(py::make_tuple(p.ip, p.port, p.reachable, p.held, p.sole, p.share));
		return ret;
	}

	void dht_announce(int const key) { handle(key).force_dht_announce(); }

	// Addresses of connected peers, to find them again after a re-add.
	std::vector<std::pair<std::string, int>> peers(int const key)
	{
		std::vector<lt::peer_info> v;
		handle(key).get_peer_info(v);
		std::vector<std::pair<std::string, int>> ret;
		for (auto const& p : v)
		{
			if (p.connection_type != lt::peer_info::standard_bittorrent) continue;
			auto const ep = p.remote_endpoint();
			if (!ep.address().is_unspecified()) ret.emplace_back(ep.address().to_string(), ep.port());
		}
		return ret;
	}

	void add_tracker(int const key, std::string const& url)
	{ handle(key).add_tracker(lt::announce_entry(url)); }

	void reannounce(int const key) { handle(key).force_reannounce(); }
	void clear_error(int const key)
	{
		handle(key).clear_error();
		handle(key).resume();
	}
	void recheck(int const key) { handle(key).force_recheck(); }

	void save_resume(int const key)
	{ handle(key).save_resume_data(lt::torrent_handle::save_info_dict); }

	py::dict status(int const key)
	{
		lt::torrent_status s;
		int web_seeds = 0;
		{
			auto const h = handle(key);
			py::gil_scoped_release rel;
			s = h.status();
			web_seeds = int(h.url_seeds().size());
		}
		static char const* const names[] = {"checking", "checking", "metadata", "downloading"
			, "finished", "seeding", "allocating", "checking"};
		py::dict d;
		d["state"] = names[int(s.state)];
		d["name"] = py::bytes(s.name);
		d["error"] = s.errc ? s.errc.message() : std::string();
		d["has_metadata"] = s.has_metadata;
		d["peers"] = s.num_peers;
		d["seeds"] = s.num_seeds;
		d["known_peers"] = s.list_peers;
		d["web_seeds"] = web_seeds;
		d["connecting"] = s.num_connections - s.num_peers;
		d["download_rate"] = s.download_payload_rate;
		d["upload_rate"] = s.upload_payload_rate;
		d["downloaded"] = s.total_payload_download;
		d["uploaded"] = s.total_payload_upload;
		// data only, like the two above, but over every run: it is in the resume data
		d["uploaded_ever"] = s.all_time_upload;
		d["downloaded_ever"] = s.all_time_download;
		d["failed_bytes"] = s.total_failed_bytes;
		d["redundant_bytes"] = s.total_redundant_bytes;
		d["num_pieces_have"] = s.num_pieces;
		d["tracker"] = s.current_tracker;
		return d;
	}

	bool wait(int const ms) { return ses().wait_for_alert(lt::milliseconds(ms)) != nullptr; }

	py::list pop_alerts()
	{
		std::vector<lt::alert*> alerts;
		ses().pop_alerts(&alerts);
		py::list ret;
		for (lt::alert const* a : alerts)
		{
			py::dict d;
			if (auto const* t = dynamic_cast<lt::torrent_alert const*>(a))
			{
				auto const it = m_keys.find(t->handle.id());
				if (it == m_keys.end()) continue; // already removed
				d["torrent"] = it->second;
			}
			if (lt::alert_cast<lt::metadata_received_alert>(a)) d["type"] = "metadata";
			else if (auto const* r = lt::alert_cast<lt::save_resume_data_alert>(a))
			{
				auto const buf = lt::write_resume_data_buf(r->params);
				d["type"] = "resume";
				d["data"] = py::bytes(buf.data(), buf.size());
			}
			else if (lt::alert_cast<lt::save_resume_data_failed_alert>(a)) d["type"] = "resume_failed";
			else if (auto const* f = lt::alert_cast<lt::hash_failed_alert>(a))
			{
				d["type"] = "hash_failed";
				d["piece"] = static_cast<int>(f->piece_index);
			}
			else if (lt::alert_cast<lt::file_error_alert>(a)) d["type"] = "file_error";
			else if (lt::alert_cast<lt::torrent_error_alert>(a)) d["type"] = "torrent_error";
			else if (auto const* c = lt::alert_cast<lt::torrent_conflict_alert>(a))
			{
				d["type"] = "duplicate";
				auto const it = m_keys.find(c->conflicting_torrent.id());
				d["other"] = it == m_keys.end() ? -1 : it->second;
			}
			else if (lt::alert_cast<lt::tracker_error_alert>(a)) d["type"] = "tracker_error";
			else if (lt::alert_cast<lt::listen_failed_alert>(a)) d["type"] = "listen_failed";
			else if (lt::alert_cast<lt::peer_ban_alert>(a)) d["type"] = "peer_banned";
			else continue;
			d["message"] = py::reinterpret_steal<py::str>(PyUnicode_DecodeUTF8(
				a->message().c_str(), Py_ssize_t(a->message().size()), "replace"));
			ret.append(d);
		}
		return ret;
	}

private:
	static lt::torrent_flags_t torrent_flags_for(bool const shared)
	{
		lt::torrent_flags_t f = lt::torrent_flags::update_subscribe;
		// nothing is wanted until the planner says so
		if (shared) f |= lt::torrent_flags::default_dont_download;
		return f;
	}

	lt::session& ses()
	{
		if (!m_ses) throw std::runtime_error("session is closed");
		return *m_ses;
	}

	lt::torrent_handle handle(int const key)
	{
		auto const it = m_handles.find(key);
		if (it == m_handles.end()) throw py::key_error("no torrent " + std::to_string(key));
		return it->second;
	}

	std::shared_ptr<tw::store> m_store;
	std::unique_ptr<lt::session> m_ses;
	std::map<int, lt::torrent_handle> m_handles;
	std::map<std::uint32_t, int> m_keys;
};

} // anonymous namespace

PYBIND11_MODULE(_native, m)
{
	m.attr("libtorrent_version") = lt::version_str;
	m.attr("BLOCK") = tw::block_size;

	m.def("informative", [](std::string_view const b) { return tw::looks_informative(b.data(), b.size()); }
		, "data"_a);
	m.def("compare", [](std::string_view const a, std::string_view const b) {
			if (a.size() != b.size()) throw std::invalid_argument("lengths differ");
			auto const d = tw::compare(a.data(), b.data(), a.size());
			return py::make_tuple(d.first, d.last, d.count, d.zeros_a, d.zeros_b);
		}, "a"_a, "b"_a);
	m.def("parse_torrent", &parse_torrent, "data"_a);
	m.def("parse_info", &parse_info, "info"_a);
	m.def("parse_magnet", &parse_magnet, "uri"_a);
	m.def("create_torrent", &create_torrent, "base_dir"_a, "files"_a, "piece_size"_a
		, "version"_a = "v1", "trackers"_a = std::vector<std::string>()
		, "url_seeds"_a = std::vector<std::string>());

	using tw::store;
	py::class_<store, std::shared_ptr<store>>(m, "Store")
		.def(py::init<>())
		.def("add_slot", &store::add_slot, release_gil(), "slot"_a, "path"_a, "size"_a, "verified"_a)
		.def("remove_slot", &store::remove_slot, release_gil(), "slot"_a, "unlink"_a)
		.def("rename_slot", &store::rename_slot, release_gil(), "slot"_a, "path"_a)
		.def("slot_ranges", &store::slot_ranges, release_gil(), "slot"_a)
		.def("set_slot_ranges", &store::set_slot_ranges, release_gil(), "slot"_a, "ranges"_a)
		.def("read_slot", [](store& s, int slot, std::int64_t off, int len) {
				std::string r;
				{ py::gil_scoped_release rel; r = s.read_slot(slot, off, len); }
				return py::bytes(r);
			}, "slot"_a, "offset"_a, "length"_a)
		.def("read_piece", [](store& s, int key, int piece) {
				std::string r;
				{ py::gil_scoped_release rel; r = s.read_piece(key, piece); }
				return py::bytes(r);
			}, "torrent"_a, "piece"_a)
		.def("copy_ranges", &store::copy_ranges, release_gil(), "src"_a, "dst"_a, "ranges"_a)
		.def("merge_slots", &store::merge_slots, release_gil(), "src"_a, "dst"_a)
		.def("slot_block_hashes", [](store& s, int slot) {
				std::vector<std::string> v;
				{ py::gil_scoped_release rel; v = s.slot_block_hashes(slot); }
				py::list r;
				for (auto const& h : v) r.append(py::bytes(h));
				return r;
			}, "slot"_a)
		.def("add_torrent", &store::add_torrent, "torrent"_a, "piece_length"_a, "total_size"_a
			, "files"_a, "staging_dir"_a, "staged"_a = std::map<int, std::string>())
		.def("remove_torrent", &store::remove_torrent, release_gil(), "torrent"_a, "delete_staging"_a)
		.def("has_torrent", &store::has_torrent, release_gil())
		.def("map_file", &store::map_file, release_gil(), "torrent"_a, "file"_a, "slot"_a)
		.def("staged", [](store& s, int key) {
				std::map<int, std::string> v;
				{ py::gil_scoped_release rel; v = s.staged(key); }
				py::dict r;
				for (auto const& x : v) r[py::int_(x.first)] = py::bytes(x.second);
				return r;
			}, "torrent"_a)
		.def("staged_bytes", &store::staged_bytes, release_gil())
		.def("piece_digest", [](store& s, int key, int piece, std::map<int, int> const& alt, bool v2)
			-> py::object {
				tw::digest d;
				{ py::gil_scoped_release rel; d = s.piece_digest(key, piece, alt, v2); }
				if (!d.covered) return py::none();
				py::list blocks;
				for (auto const& b : d.blocks) blocks.append(py::bytes(b));
				return py::make_tuple(py::bytes(d.sha1), blocks, d.informative, d.borrowed);
			}, "torrent"_a, "piece"_a, "alt"_a = std::map<int, int>(), "v2"_a = false)
		.def("stage_from", &store::stage_from, release_gil(), "torrent"_a, "piece"_a, "alt"_a)
		.def("stage_available", &store::stage_available, release_gil(), "torrent"_a, "piece"_a)
		.def("discard_staged", &store::discard_staged, release_gil(), "torrent"_a, "piece"_a)
		.def("commit", &store::commit, release_gil(), "torrent"_a, "piece"_a)
		.def("pop_events", [](store& s) {
				static char const* const kinds[] = {"committed", "conflict", "lost", "io_error"};
				py::list r;
				for (auto const& e : s.pop_events())
					r.append(py::make_tuple(kinds[e.kind], e.torrent, e.piece, e.files, e.message));
				return r;
			})
		.def("flush", &store::flush, release_gil())
		.def("hold", &store::hold, release_gil())
		.def("release", &store::release, release_gil())
		.def("drain", &store::drain, release_gil());

	py::class_<session>(m, "Session")
		.def(py::init<py::dict const&, std::shared_ptr<store>, bool>(), "settings"_a = py::dict()
			, "store"_a = std::shared_ptr<store>(), "limit_loopback"_a = false)
		.def("close", &session::close)
		.def("apply_settings", &session::apply)
		.def("listen_port", &session::listen_port, release_gil())
		.def("add", &session::add, "torrent"_a, py::kw_only(), "data"_a = py::none()
			, "info"_a = py::none(), "magnet"_a = py::none(), "resume"_a = py::none()
			, "have"_a = py::none(), "unfinished"_a = std::map<int, std::string>()
			, "save_path"_a = "", "trackers"_a = std::vector<std::string>())
		.def("remove", &session::remove)
		.def("borrow", &session::borrow, release_gil())
		.def("set_piece_priorities", &session::set_piece_priorities, release_gil())
		.def("piece_availability", &session::piece_availability, release_gil())
		.def("create_peer_class", &session::create_peer_class, release_gil(), "name"_a, "upload"_a, "download"_a = 0)
		.def("partial_pieces", &session::partial_pieces, release_gil())
		.def("info_section", [](session& s, int key) -> py::object {
				std::optional<std::string> r;
				{ py::gil_scoped_release rel; r = s.info_section(key); }
				if (!r) return py::none();
				return py::bytes(*r);
			})
		.def("piece_layers", [](session& s, int key) {
				std::vector<std::string> v;
				{ py::gil_scoped_release rel; v = s.piece_layers(key); }
				py::list r;
				for (auto const& x : v) r.append(py::bytes(x));
				return r;
			})
		.def("connect_peer", &session::connect_peer, release_gil())
		.def("peers", &session::peers, release_gil())
		.def("call_peer", &session::call_peer, release_gil())
		.def("try_peer", &session::try_peer, release_gil())
		.def("forget_peer", &session::forget_peer, release_gil())
		.def("scan_peers", &session::scan_peers, "key"_a, "needed"_a, "peer_class"_a = -1)
		.def("dht_announce", &session::dht_announce, release_gil())
		.def("add_tracker", &session::add_tracker, release_gil())
		.def("reannounce", &session::reannounce, release_gil())
		.def("clear_error", &session::clear_error, release_gil())
		.def("recheck", &session::recheck, release_gil())
		.def("save_resume", &session::save_resume, release_gil())
		.def("status", &session::status)
		.def("wait", &session::wait, release_gil())
		.def("pop_alerts", &session::pop_alerts);
}
