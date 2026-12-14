#include "shared_disk.hpp"

#include <atomic>
#include <cstdlib>

#include <libtorrent/disk_buffer_holder.hpp>
#include <libtorrent/disk_interface.hpp>
#include <libtorrent/disk_observer.hpp>
#include <libtorrent/error_code.hpp>
#include <libtorrent/extensions.hpp>
#include <libtorrent/file_storage.hpp>
#include <libtorrent/hasher.hpp>
#include <libtorrent/io_context.hpp>
#include <libtorrent/peer_request.hpp>
#include <libtorrent/storage_defs.hpp>

#include <libtorrent/aux_/piece_picker.hpp>
#include <libtorrent/aux_/torrent.hpp>

namespace tw {

namespace {

lt::storage_error to_error(std::error_code const& ec, lt::operation_t const op)
{
	lt::storage_error ret;
	if (!ec) return ret;
	ret.ec = lt::error_code(ec.value(), boost::system::generic_category());
	ret.operation = op;
	return ret;
}

// Run `f` on the store's thread. The network thread stops once its event loop
// has nothing left to wait for, and the session is torn down right after. The
// guard makes it wait for `f` and whatever `f` posts back.
template <typename F>
void submit(store& st, lt::io_context& ioc, F f)
{
	// shared, because std::function wants something it can copy
	auto job = std::make_shared<F>(std::move(f));
	auto guard = std::make_shared<boost::asio::executor_work_guard<lt::io_context::executor_type>>(
		boost::asio::make_work_guard(ioc));
	st.enqueue([job = std::move(job), guard = std::move(guard)]() mutable {
		(*job)();
		job.reset();    // may hold the last reference to a handler
		guard.reset();  // last: the event loop may be gone after this
	});
}

// Runs on libtorrent's network thread, except for the jobs it hands to the store.
struct shared_disk final : lt::disk_interface, lt::buffer_allocator_interface
{
	shared_disk(lt::io_context& ioc, std::shared_ptr<store> st)
		: m_ioc(ioc), m_store(std::move(st)) {}

	// queued jobs refer to this object
	~shared_disk() override { m_store->drain(); }

	lt::storage_holder new_torrent(lt::storage_params const& p
		, std::shared_ptr<void> const&) override
	{
		// attach() made the store key the last element of the save path
		std::string const path(p.path);
		entry e{std::atoi(path.substr(path.rfind('/') + 1).c_str())};
		lt::storage_index_t idx;
		if (m_free.empty())
		{
			idx = lt::storage_index_t(std::uint32_t(m_torrents.size()));
			m_torrents.push_back(e);
		}
		else
		{
			idx = m_free.back();
			m_free.pop_back();
			m_torrents[std::size_t(static_cast<std::uint32_t>(idx))] = e;
		}
		return lt::storage_holder(idx, *this);
	}

	void remove_torrent(lt::storage_index_t const idx) override { m_free.push_back(idx); }

	void async_read(lt::storage_index_t const storage, lt::peer_request const& r
		, std::function<void(lt::disk_buffer_holder, lt::storage_error const&)> handler
		, lt::disk_job_flags_t) override
	{
		submit(*m_store, m_ioc, [this, k = key(storage), r, h = std::move(handler)]() mutable {
			char* buf = static_cast<char*>(std::malloc(std::size_t(r.length)));
			auto const ec = buf
				? m_store->read(k, static_cast<int>(r.piece), r.start, buf, r.length)
				: std::make_error_code(std::errc::not_enough_memory);
			if (ec) { std::free(buf); buf = nullptr; }
			lt::disk_buffer_holder holder = buf
				? lt::disk_buffer_holder(*this, buf) : lt::disk_buffer_holder();
			post(m_ioc, [h = std::move(h), b = std::move(holder)
				, e = to_error(ec, lt::operation_t::file_read)]() mutable
				{ h(std::move(b), e); });
		});
	}

	bool async_write(lt::storage_index_t const storage, lt::peer_request const& r
		, char const* buf, std::shared_ptr<lt::disk_observer> o
		, std::function<void(lt::storage_error const&)> handler
		, lt::disk_job_flags_t) override
	{
		m_queued_bytes += r.length;
		bool const full = m_queued_bytes > high_watermark;
		if (full && o)
		{
			std::lock_guard<std::mutex> l(m_observer_mutex);
			m_observers.push_back(o);
		}
		submit(*m_store, m_ioc, [this, k = key(storage), r, data = std::vector<char>(buf, buf + r.length)
			, h = std::move(handler)]() mutable {
			auto const ec = m_store->write_block(k, static_cast<int>(r.piece), r.start
				, data.data(), r.length);
			m_queued_bytes -= r.length;
			post(m_ioc, [h = std::move(h), e = to_error(ec, lt::operation_t::file_write)] { h(e); });
			if (m_queued_bytes <= low_watermark) wake_observers();
		});
		return full;
	}

	void async_hash(lt::storage_index_t const storage, lt::piece_index_t const piece
		, lt::span<lt::sha256_hash> v2, lt::disk_job_flags_t const flags
		, std::function<void(lt::piece_index_t, lt::sha1_hash const&, lt::storage_error const&)> handler) override
	{
		bool const v1 = bool(flags & lt::disk_interface::v1_hash);
		submit(*m_store, m_ioc, [this, k = key(storage), piece, v2, v1, h = std::move(handler)]() mutable {
			std::string sha1(20, '\0');
			std::vector<std::string> blocks;
			auto const ec = m_store->hash_piece(k, static_cast<int>(piece), v1, int(v2.size())
				, sha1, blocks);
			for (int i = 0; i < int(v2.size()); ++i)
				v2[i] = i < int(blocks.size())
					? lt::sha256_hash(blocks[std::size_t(i)].data()) : lt::sha256_hash();
			post(m_ioc, [h = std::move(h), piece, hash = lt::sha1_hash(sha1.data())
				, e = to_error(ec, lt::operation_t::file_read)] { h(piece, hash, e); });
		});
	}

	// libtorrent documents this as never called
	void async_hash2(lt::storage_index_t, lt::piece_index_t const piece, int, lt::disk_job_flags_t
		, std::function<void(lt::piece_index_t, lt::sha256_hash const&, lt::storage_error const&)> handler) override
	{
		post(m_ioc, [h = std::move(handler), piece] {
			h(piece, {}, to_error(std::make_error_code(std::errc::not_supported)
				, lt::operation_t::file_read));
		});
	}

	// The store decides where files live, so there is nothing to check here:
	// the caller only passes pieces the store has proven as resume data.
	void async_check_files(lt::storage_index_t, lt::add_torrent_params const*
		, lt::aux::vector<std::string, lt::file_index_t>
		, std::function<void(lt::status_t, lt::storage_error const&)> handler) override
	{ post(m_ioc, [h = std::move(handler)] { h(lt::status_t{}, lt::storage_error()); }); }

	void async_clear_piece(lt::storage_index_t const storage, lt::piece_index_t const piece
		, std::function<void(lt::piece_index_t)> handler) override
	{
		submit(*m_store, m_ioc, [this, k = key(storage), piece, h = std::move(handler)]() mutable {
			m_store->clear_piece(k, static_cast<int>(piece));
			post(m_ioc, [h = std::move(h), piece] { h(piece); });
		});
	}

	void async_stop_torrent(lt::storage_index_t, std::function<void()> handler) override
	{ after_queue(std::move(handler)); }
	void async_release_files(lt::storage_index_t, std::function<void()> handler) override
	{ after_queue(std::move(handler)); }

	// Moving, renaming, deleting and file priorities belong to the store. File
	// priorities are accepted because libtorrent sets them on every add.
	void async_move_storage(lt::storage_index_t, std::string p, lt::move_flags_t
		, std::function<void(lt::status_t, std::string const&, lt::storage_error const&)> handler) override
	{
		post(m_ioc, [h = std::move(handler), p = std::move(p)] {
			h(lt::disk_status::fatal_disk_error, p
				, to_error(std::make_error_code(std::errc::not_supported), lt::operation_t::file_rename));
		});
	}
	void async_rename_file(lt::storage_index_t, lt::file_index_t const idx, std::string name
		, std::function<void(std::string const&, lt::file_index_t, lt::storage_error const&)> handler) override
	{
		post(m_ioc, [h = std::move(handler), idx, name = std::move(name)] {
			h(name, idx, to_error(std::make_error_code(std::errc::not_supported)
				, lt::operation_t::file_rename));
		});
	}
	void async_delete_files(lt::storage_index_t, lt::remove_flags_t
		, std::function<void(lt::storage_error const&)> handler) override
	{ post(m_ioc, [h = std::move(handler)] { h(lt::storage_error()); }); }
	void async_set_file_priority(lt::storage_index_t
		, lt::aux::vector<lt::download_priority_t, lt::file_index_t> prio
		, std::function<void(lt::storage_error const&
			, lt::aux::vector<lt::download_priority_t, lt::file_index_t>)> handler) override
	{
		post(m_ioc, [h = std::move(handler), p = std::move(prio)]() mutable
			{ h(lt::storage_error(), std::move(p)); });
	}

	void update_stats_counters(lt::counters&) const override {}
	std::vector<lt::open_file_state> get_status(lt::storage_index_t) const override { return {}; }
	void abort(bool const wait) override { if (wait) m_store->drain(); }
	void submit_jobs() override {}
	void settings_updated() override {}

	void free_disk_buffer(char* b) override { std::free(b); }
	void free_multiple_buffers(lt::span<char*> bufs) override
	{ for (char* b : bufs) std::free(b); }

private:
	struct entry { int key; };

	int key(lt::storage_index_t const idx) const
	{ return m_torrents[std::size_t(static_cast<std::uint32_t>(idx))].key; }

	void after_queue(std::function<void()> handler)
	{
		submit(*m_store, m_ioc, [this, h = std::move(handler)]() mutable
			{ if (h) post(m_ioc, std::move(h)); });
	}

	void wake_observers()
	{
		std::vector<std::weak_ptr<lt::disk_observer>> obs;
		{
			std::lock_guard<std::mutex> l(m_observer_mutex);
			obs.swap(m_observers);
		}
		for (auto& o : obs)
			post(m_ioc, [o] { if (auto p = o.lock()) p->on_disk(); });
	}

	static constexpr std::int64_t high_watermark = 32 * 1024 * 1024;
	static constexpr std::int64_t low_watermark = 16 * 1024 * 1024;

	lt::io_context& m_ioc;
	std::shared_ptr<store> m_store;
	std::vector<entry> m_torrents;
	std::vector<lt::storage_index_t> m_free;
	std::atomic<std::int64_t> m_queued_bytes{0};
	std::mutex m_observer_mutex;
	std::vector<std::weak_ptr<lt::disk_observer>> m_observers;
};

// Trims the extension handshake down to what many clients send. The rest only
// libtorrent sends, and others can do without it: how long ago a seed was seen,
// "share mode", and a message for giving up pieces.
struct plain_handshake final : lt::peer_plugin
{
	void add_handshake(lt::entry& h) override
	{
		h.dict().erase("v");
		h.dict().erase("complete_ago");
		h["m"].dict().erase("lt_donthave");
		h["m"].dict().erase("share_mode");
		// what the protocol suggests; we accept more
		h["reqq"] = 250;
	}
};

struct commit_plugin final : lt::torrent_plugin
{
	commit_plugin(std::shared_ptr<store> st, int const key) : m_store(std::move(st)), m_key(key) {}
	// called once the piece has passed this torrent's hash, v1 or v2
	void on_piece_pass(lt::piece_index_t const p) override
	{ m_store->commit(m_key, static_cast<int>(p)); }

	std::shared_ptr<lt::peer_plugin> new_connection(lt::peer_connection_handle const&) override
	{ return std::make_shared<plain_handshake>(); }

private:
	std::shared_ptr<store> m_store;
	int m_key;
};

// Mirrors what torrent::add_piece() does, minus the writing.
void mark_blocks(lt::torrent_handle const& h, int const piece, std::vector<int> const& blocks)
{
	auto t = h.native_handle();
	if (!t || t->is_aborted() || !t->valid_metadata()) return;
	if (t->state() == lt::torrent_status::checking_files
		|| t->state() == lt::torrent_status::checking_resume_data) return;
	lt::piece_index_t const p(piece);
	if (p >= t->torrent_file().end_piece() || t->have_piece(p)) return;
	t->need_picker();
	if (t->picker().is_piece_finished(p) || t->picker().is_hashing(p)) return;

	// libtorrent fills in blocks that are all padding by itself
	int const n = t->picker().payload_blocks_in_piece(p);
	for (int const b : blocks)
	{
		if (b >= n) continue;
		lt::piece_block const block(p, b);
		if (t->picker().is_downloaded(block)) continue;
		bool const requested = t->picker().num_peers(block) > 0;
		t->picker().mark_as_downloading(block, nullptr);
		t->picker().mark_as_writing(block, nullptr);
		if (requested) t->cancel_block(block);
		t->picker().mark_as_finished(block, nullptr);
	}
	if (t->picker().is_piece_finished(p)) t->verify_piece(p);
}

} // anonymous namespace

lt::disk_io_constructor_type shared_disk_constructor(std::shared_ptr<store> st)
{
	return [st = std::move(st)](lt::io_context& ioc, lt::settings_interface const&, lt::counters&)
		-> std::unique_ptr<lt::disk_interface>
		{ return std::make_unique<shared_disk>(ioc, st); };
}

void attach(lt::add_torrent_params& p, std::shared_ptr<store> st, int const key)
{
	p.save_path = "/torrentweaver/" + std::to_string(key);
	p.extensions.push_back([st = std::move(st), key](lt::torrent_handle const&, lt::client_data_t)
		-> std::shared_ptr<lt::torrent_plugin>
		{ return std::make_shared<commit_plugin>(st, key); });
}

void borrow_blocks(lt::io_context& ioc, std::shared_ptr<store> st, lt::torrent_handle const& h
	, int const key, int const piece)
{
	submit(*st, ioc, [&ioc, s = st.get(), h, key, piece] {
		auto blocks = s->available_blocks(key, piece);
		if (blocks.empty()) return;
		post(ioc, [h, piece, blocks = std::move(blocks)] {
			try { mark_blocks(h, piece, blocks); }
			catch (std::exception const&) {} // the torrent was removed meanwhile
		});
	});
}

void refresh_peers(lt::io_context& ioc, lt::torrent_handle const& h)
{
	post(ioc, [h] {
		auto t = h.native_handle();
		if (!t || t->is_aborted() || t->is_paused() || t->is_finished() || t->want_peers()) return;
		if (t->state() == lt::torrent_status::checking_files
			|| t->state() == lt::torrent_status::checking_resume_data) return;
		if (t->num_peers() >= t->max_connections()) return;
		t->try_connect_peer();
	});
}

} // namespace tw
