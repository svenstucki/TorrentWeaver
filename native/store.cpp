#include "store.hpp"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <fcntl.h>
#include <stdexcept>
#include <sys/stat.h>
#include <unistd.h>

#include <libtorrent/hasher.hpp>

namespace tw {

namespace {

[[noreturn]] void throw_errno(std::string const& what)
{
	throw std::system_error(errno, std::generic_category(), what);
}

void make_dirs(std::string const& dir)
{
	for (std::size_t i = 1; i <= dir.size(); ++i)
	{
		if (i != dir.size() && dir[i] != '/') continue;
		std::string const part = dir.substr(0, i);
		if (::mkdir(part.c_str(), 0777) != 0 && errno != EEXIST) throw_errno("mkdir " + part);
	}
}

std::string parent(std::string const& path)
{
	auto const pos = path.rfind('/');
	return pos == std::string::npos || pos == 0 ? std::string("/") : path.substr(0, pos);
}

void sync_fd(int fd, std::string const& path)
{
	// On macOS fsync() only reaches the drive's cache. F_FULLFSYNC is the one
	// that survives a power cut; some filesystems don't support it.
#ifdef F_FULLFSYNC
	if (::fcntl(fd, F_FULLFSYNC) == 0) return;
#endif
	if (::fsync(fd) != 0) throw_errno("fsync " + path);
}

} // anonymous namespace

difference compare(char const* a, char const* b, std::size_t const size)
{
	difference d;
	for (std::size_t i = 0; i < size; ++i)
	{
		if (a[i] == b[i]) continue;
		if (d.count++ == 0) d.first = i;
		d.last = i + 1;
		d.zeros_a += a[i] == 0;
		d.zeros_b += b[i] == 0;
	}
	return d;
}

bool looks_informative(char const* buf, std::size_t const size)
{
	std::set<std::string> seen;
	std::size_t const step = std::max<std::size_t>(64, size / 256 / 64 * 64);
	std::size_t samples = 0;
	for (std::size_t i = 0; i + 64 <= size; i += step, ++samples)
		seen.emplace(buf + i, 64);
	if (samples < 4) return std::set<char>(buf, buf + size).size() > 8;
	return seen.size() * 8 > samples;
}

// ---- range_set ---------------------------------------------------------------

void range_set::add(std::int64_t a, std::int64_t b)
{
	if (a >= b) return;
	auto it = m_r.upper_bound(a);
	if (it != m_r.begin())
	{
		auto prev = std::prev(it);
		if (prev->second >= a)
		{
			a = prev->first;
			b = std::max(b, prev->second);
			it = m_r.erase(prev);
		}
	}
	while (it != m_r.end() && it->first <= b)
	{
		b = std::max(b, it->second);
		it = m_r.erase(it);
	}
	m_r[a] = b;
}

void range_set::remove(std::int64_t a, std::int64_t b)
{
	if (a >= b) return;
	for (auto const& r : inside(a, b))
	{
		auto it = std::prev(m_r.upper_bound(r.first));
		range const whole = *it;
		m_r.erase(it);
		if (whole.first < r.first) m_r[whole.first] = r.first;
		if (r.second < whole.second) m_r[r.second] = whole.second;
	}
}

bool range_set::contains(std::int64_t a, std::int64_t b) const
{
	if (a >= b) return true;
	auto it = m_r.upper_bound(a);
	if (it == m_r.begin()) return false;
	return std::prev(it)->second >= b;
}

std::vector<range> range_set::inside(std::int64_t a, std::int64_t b) const
{
	std::vector<range> ret;
	auto it = m_r.upper_bound(a);
	if (it != m_r.begin()) --it;
	for (; it != m_r.end() && it->first < b; ++it)
	{
		auto const lo = std::max(a, it->first);
		auto const hi = std::min(b, it->second);
		if (lo < hi) ret.emplace_back(lo, hi);
	}
	return ret;
}

std::vector<range> range_set::outside(std::int64_t a, std::int64_t b) const
{
	std::vector<range> ret;
	for (auto const& r : inside(a, b))
	{
		if (a < r.first) ret.emplace_back(a, r.first);
		a = r.second;
	}
	if (a < b) ret.emplace_back(a, b);
	return ret;
}

std::int64_t range_set::total() const
{
	std::int64_t n = 0;
	for (auto const& r : m_r) n += r.second - r.first;
	return n;
}

// ---- fd_cache ----------------------------------------------------------------

int fd_cache::get(std::string const& path, bool const create, std::int64_t const truncate_to)
{
	auto const it = m_fds.find(path);
	if (it != m_fds.end())
	{
		m_lru.splice(m_lru.begin(), m_lru, it->second.pos);
		return it->second.fd;
	}

	int fd = ::open(path.c_str(), O_RDWR | O_CLOEXEC);
	if (fd < 0 && errno == ENOENT && create)
	{
		make_dirs(parent(path));
		fd = ::open(path.c_str(), O_RDWR | O_CREAT | O_CLOEXEC, 0666);
		if (fd >= 0 && truncate_to > 0 && ::ftruncate(fd, truncate_to) != 0)
		{
			int const e = errno;
			::close(fd);
			errno = e;
			fd = -1;
		}
	}
	// a finished file may have been made read-only
	if (fd < 0 && errno == EACCES) fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
	if (fd < 0) throw_errno("open " + path);

	if (m_fds.size() >= limit) close(m_lru.back());
	m_lru.push_front(path);
	m_fds[path] = {fd, m_lru.begin()};
	return fd;
}

void fd_cache::close(std::string const& path)
{
	auto const it = m_fds.find(path);
	if (it == m_fds.end()) return;
	::close(it->second.fd);
	m_lru.erase(it->second.pos);
	m_fds.erase(it);
}

void fd_cache::clear()
{
	for (auto& f : m_fds) ::close(f.second.fd);
	m_fds.clear();
	m_lru.clear();
}

// ---- store: worker thread ----------------------------------------------------

store::store() : m_thread([this] { run(); }) {}

store::~store()
{
	{
		std::lock_guard<std::mutex> l(m_queue_mutex);
		m_quit = true;
		m_hold = 0;
	}
	m_queue_cond.notify_all();
	m_thread.join();
}

void store::run()
{
	std::unique_lock<std::mutex> l(m_queue_mutex);
	for (;;)
	{
		m_queue_cond.wait(l, [this] {
			return (m_hold == 0 && !m_queue.empty()) || (m_quit && m_queue.empty());
		});
		if (m_queue.empty()) return;
		auto job = std::move(m_queue.front());
		m_queue.pop_front();
		m_running_job = true;
		l.unlock();
		job();
		job = nullptr;
		l.lock();
		m_running_job = false;
		m_idle_cond.notify_all();
	}
}

void store::enqueue(std::function<void()> job)
{
	{
		std::lock_guard<std::mutex> l(m_queue_mutex);
		m_queue.push_back(std::move(job));
	}
	m_queue_cond.notify_one();
}

void store::drain()
{
	std::unique_lock<std::mutex> l(m_queue_mutex);
	m_idle_cond.wait(l, [this] { return m_queue.empty() && !m_running_job; });
}

void store::hold()
{
	std::unique_lock<std::mutex> l(m_queue_mutex);
	++m_hold;
	m_idle_cond.wait(l, [this] { return !m_running_job; });
}

void store::release()
{
	{
		std::lock_guard<std::mutex> l(m_queue_mutex);
		if (m_hold > 0) --m_hold;
	}
	m_queue_cond.notify_one();
}

// ---- store: helpers ----------------------------------------------------------

store::slot& store::get_slot(int const id)
{
	auto const it = m_slots.find(id);
	if (it == m_slots.end()) throw std::out_of_range("no such slot: " + std::to_string(id));
	return it->second;
}

store::slot const& store::get_slot(int const id) const
{ return const_cast<store*>(this)->get_slot(id); }

store::torrent& store::get_torrent(int const key)
{
	auto const it = m_torrents.find(key);
	if (it == m_torrents.end()) throw std::out_of_range("no such torrent: " + std::to_string(key));
	return it->second;
}

store::torrent const& store::get_torrent(int const key) const
{ return const_cast<store*>(this)->get_torrent(key); }

void store::pread_full(std::string const& path, char* buf, std::int64_t len, std::int64_t off)
{
	int const fd = m_fds.get(path, false, 0);
	while (len > 0)
	{
		ssize_t const n = ::pread(fd, buf, std::size_t(len), off);
		if (n < 0 && errno == EINTR) continue;
		if (n < 0) throw_errno("read " + path);
		if (n == 0)
		{
			errno = EIO;
			throw_errno("unexpected end of file in " + path);
		}
		buf += n;
		off += n;
		len -= n;
	}
}

void store::pwrite_full(std::string const& path, std::int64_t const file_size, char const* buf
	, std::int64_t len, std::int64_t off)
{
	int const fd = m_fds.get(path, true, file_size);
	while (len > 0)
	{
		ssize_t const n = ::pwrite(fd, buf, std::size_t(len), off);
		if (n < 0 && errno == EINTR) continue;
		if (n < 0) throw_errno("write " + path);
		buf += n;
		off += n;
		len -= n;
	}
	m_dirty.insert(path);
}

std::vector<store::segment> store::segments(torrent const& t, int const piece, int const offset
	, int const len) const
{
	std::vector<segment> ret;
	std::int64_t pos = std::int64_t(piece) * t.piece_length + offset;
	std::int64_t const end = pos + len;
	int piece_offset = offset;

	// first file that ends after pos
	auto it = std::upper_bound(t.files.begin(), t.files.end(), pos
		, [](std::int64_t const p, file_map const& f) { return p < f.offset + f.size; });
	while (pos < end)
	{
		while (it != t.files.end() && it->size == 0) ++it;
		segment s;
		s.piece_offset = piece_offset;
		if (it == t.files.end() || it->offset > pos)
		{
			// bytes between files belong to nobody; v2 alignment makes these
			s.file = -1;
			s.file_offset = 0;
			s.len = int((it == t.files.end() ? end : std::min(end, it->offset)) - pos);
		}
		else
		{
			s.file = it->pad ? -1 : int(it - t.files.begin());
			s.file_offset = pos - it->offset;
			s.len = int(std::min(end, it->offset + it->size) - pos);
			++it;
		}
		ret.push_back(s);
		pos += s.len;
		piece_offset += s.len;
	}
	return ret;
}

bool store::is_staged(torrent const& t, int const piece, int const block) const
{
	auto const it = t.staged.find(piece);
	return it != t.staged.end() && it->second.blocks[std::size_t(block)];
}

bool store::block_verified(torrent const& t, int const piece, int const block) const
{
	int const off = block * block_size;
	int const len = std::min(block_size, t.piece_size(piece) - off);
	for (auto const& s : segments(t, piece, off, len))
	{
		if (s.file < 0) continue;
		int const id = t.files[std::size_t(s.file)].slot;
		if (id < 0) return false;
		if (!get_slot(id).verified.contains(s.file_offset, s.file_offset + s.len)) return false;
	}
	return true;
}

bool store::read_verified(torrent const& t, int const piece, int const offset, char* buf
	, int const len, std::map<int, int> const& alt, std::vector<int>* borrowed)
{
	for (auto const& s : segments(t, piece, offset, len))
	{
		char* const dst = buf + (s.piece_offset - offset);
		if (s.file < 0)
		{
			std::memset(dst, 0, std::size_t(s.len));
			continue;
		}
		int const own = t.files[std::size_t(s.file)].slot;
		std::vector<range> todo{{s.file_offset, s.file_offset + s.len}};
		auto take = [&](int const id) {
			slot const& sl = get_slot(id);
			std::vector<range> left;
			for (auto const& r : todo)
			{
				for (auto const& have : sl.verified.inside(r.first, r.second))
					pread_full(sl.path, dst + (have.first - s.file_offset)
						, have.second - have.first, have.first);
				for (auto const& miss : sl.verified.outside(r.first, r.second))
					left.push_back(miss);
			}
			todo = std::move(left);
		};
		if (own >= 0) take(own);
		auto const a = alt.find(s.file);
		if (!todo.empty() && a != alt.end())
		{
			take(a->second);
			if (borrowed) borrowed->push_back(s.file);
		}
		if (!todo.empty()) return false;
	}
	return true;
}

bool store::read_locked(torrent const& t, int const piece, int offset, char* buf, int len)
{
	while (len > 0)
	{
		int const block = offset / block_size;
		int const n = std::min(len, (block + 1) * block_size - offset);
		if (is_staged(t, piece, block))
		{
			pread_full(t.staging_path(piece), buf, n, offset);
			// padding is zero by definition, whatever the peer sent
			for (auto const& s : segments(t, piece, offset, n))
				if (s.file < 0)
					std::memset(buf + (s.piece_offset - offset), 0, std::size_t(s.len));
		}
		else if (!read_verified(t, piece, offset, buf, n, {}))
		{
			return false;
		}
		offset += n;
		buf += n;
		len -= n;
	}
	return true;
}

void store::mark_staged(torrent& t, int const piece, int const block)
{
	auto& sp = t.staged[piece];
	if (sp.blocks.empty())
		sp.blocks.resize(std::size_t((t.piece_size(piece) + block_size - 1) / block_size));
	sp.blocks[std::size_t(block)] = true;
}

void store::write_staged(torrent& t, int const piece, int const offset, char const* buf
	, int const len)
{
	pwrite_full(t.staging_path(piece), t.piece_size(piece), buf, len, offset);
	mark_staged(t, piece, offset / block_size);
}

void store::drop_staged(torrent& t, int const piece)
{
	if (t.staged.erase(piece) == 0) return;
	std::string const path = t.staging_path(piece);
	m_fds.close(path);
	m_dirty.erase(path);
	::unlink(path.c_str());
}

// ---- store: worker-thread operations -------------------------------------------

std::error_code store::write_block(int const key, int const piece, int const offset
	, char const* buf, int const len) try
{
	std::lock_guard<std::mutex> l(m_mutex);
	torrent& t = get_torrent(key);

	// Kept even if another torrent already proved the same bytes: the files may
	// yet turn out to differ, and then the piece must not depend on that copy.
	write_staged(t, piece, offset, buf, len);
	return {};
}
catch (std::system_error const& e) { return e.code(); }
catch (std::out_of_range const&) { return std::make_error_code(std::errc::operation_canceled); }

std::error_code store::read(int const key, int const piece, int const offset, char* buf
	, int const len) try
{
	std::lock_guard<std::mutex> l(m_mutex);
	if (!read_locked(get_torrent(key), piece, offset, buf, len))
		return std::make_error_code(std::errc::no_such_device_or_address);
	return {};
}
catch (std::system_error const& e) { return e.code(); }
catch (std::out_of_range const&) { return std::make_error_code(std::errc::operation_canceled); }

std::error_code store::hash_piece(int const key, int const piece, bool const v1
	, int const num_v2, std::string& sha1, std::vector<std::string>& v2) try
{
	std::lock_guard<std::mutex> l(m_mutex);
	torrent const& t = get_torrent(key);
	int const size = t.piece_size(piece);
	// the v2 hash of a file's last piece doesn't include alignment padding
	int size2 = size;
	if (num_v2 > 0)
	{
		size2 = 0;
		for (auto const& s : segments(t, piece, 0, size))
			if (s.file >= 0) size2 = s.piece_offset + s.len;
	}

	sha1.assign(20, '\0');
	v2.assign(std::size_t(num_v2), std::string(32, '\0'));

	lt::hasher h;
	std::vector<char> buf(block_size);
	for (int off = 0, i = 0; off < size; off += block_size, ++i)
	{
		int const n = std::min(block_size, size - off);
		if (!v1 && i >= num_v2) break;
		if (!read_locked(t, piece, off, buf.data(), n)) return {};
		if (v1) h.update(buf.data(), n);
		if (i < num_v2)
			v2[std::size_t(i)] = lt::hasher256(buf.data(), std::min(n, size2 - off)).final().to_string();
	}
	if (v1) sha1 = h.final().to_string();
	return {};
}
catch (std::system_error const& e) { return e.code(); }
catch (std::out_of_range const&) { return std::make_error_code(std::errc::operation_canceled); }

void store::clear_piece(int const key, int const piece)
{
	std::lock_guard<std::mutex> l(m_mutex);
	auto const it = m_torrents.find(key);
	if (it != m_torrents.end()) drop_staged(it->second, piece);
}

std::vector<int> store::available_blocks(int const key, int const piece)
{
	std::lock_guard<std::mutex> l(m_mutex);
	std::vector<int> ret;
	auto const it = m_torrents.find(key);
	if (it == m_torrents.end()) return ret;
	torrent const& t = it->second;
	int const n = (t.piece_size(piece) + block_size - 1) / block_size;
	for (int b = 0; b < n; ++b)
		if (is_staged(t, piece, b) || block_verified(t, piece, b)) ret.push_back(b);
	return ret;
}

void store::commit_now(int const key, int const piece)
{
	event ev{event::committed, key, piece, {}, {}};
	try
	{
		std::lock_guard<std::mutex> l(m_mutex);
		auto const it = m_torrents.find(key);
		if (it == m_torrents.end()) return;
		torrent& t = it->second;
		int const size = t.piece_size(piece);

		std::vector<char> data(static_cast<std::size_t>(size));
		auto const segs = segments(t, piece, 0, size);

		if (t.staged.count(piece) == 0)
		{
			// nothing of our own: every byte must already be in the store
			for (auto const& s : segs)
			{
				if (s.file < 0) continue;
				int const id = t.files[std::size_t(s.file)].slot;
				if (id < 0 || !get_slot(id).verified.contains(s.file_offset, s.file_offset + s.len))
					ev.kind = event::lost;
			}
		}
		else if (!read_locked(t, piece, 0, data.data(), size))
		{
			ev.kind = event::lost;
		}
		else
		{
			// The piece is proven. Anything it overlaps was proven too, by some
			// torrent's hash, so a difference means the files are not the same.
			std::vector<char> other;
			for (auto const& s : segs)
			{
				if (s.file < 0) continue;
				int const id = t.files[std::size_t(s.file)].slot;
				if (id < 0) { ev.files.push_back(s.file); continue; }
				slot const& sl = get_slot(id);
				for (auto const& r : sl.verified.inside(s.file_offset, s.file_offset + s.len))
				{
					other.resize(std::size_t(r.second - r.first));
					pread_full(sl.path, other.data(), r.second - r.first, r.first);
					if (std::memcmp(other.data()
						, data.data() + s.piece_offset + (r.first - s.file_offset)
						, other.size()) == 0) continue;
					ev.files.push_back(s.file);
					break;
				}
			}

			if (!ev.files.empty())
			{
				// keep the staged data; the caller remaps the file and retries
				ev.kind = event::conflict;
			}
			else
			{
				for (auto const& s : segs)
				{
					if (s.file < 0) continue;
					slot& sl = get_slot(t.files[std::size_t(s.file)].slot);
					for (auto const& r : sl.verified.outside(s.file_offset, s.file_offset + s.len))
						pwrite_full(sl.path, sl.size
							, data.data() + s.piece_offset + (r.first - s.file_offset)
							, r.second - r.first, r.first);
					sl.verified.add(s.file_offset, s.file_offset + s.len);
				}
				drop_staged(t, piece);
			}
		}
	}
	catch (std::exception const& e)
	{
		ev.kind = event::io_error;
		ev.message = e.what();
	}
	std::lock_guard<std::mutex> l(m_event_mutex);
	m_events.push_back(std::move(ev));
}

// ---- store: operations called from Python --------------------------------------

void store::add_slot(int const id, std::string path, std::int64_t const size
	, std::vector<range> const& verified)
{
	std::lock_guard<std::mutex> l(m_mutex);
	slot s{std::move(path), size, {}};
	for (auto const& r : verified) s.verified.add(r.first, r.second);
	if (!m_slots.emplace(id, std::move(s)).second) throw std::invalid_argument("slot exists");
}

void store::remove_slot(int const id, bool const unlink_file)
{
	std::lock_guard<std::mutex> l(m_mutex);
	std::string const path = get_slot(id).path;
	m_fds.close(path);
	m_dirty.erase(path);
	if (unlink_file) ::unlink(path.c_str());
	m_slots.erase(id);
}

void store::rename_slot(int const id, std::string const& new_path)
{
	std::lock_guard<std::mutex> l(m_mutex);
	slot& s = get_slot(id);
	m_fds.close(s.path);
	make_dirs(parent(new_path));
	if (s.size == 0)
	{
		int const fd = ::open(new_path.c_str(), O_WRONLY | O_CREAT | O_CLOEXEC, 0666);
		if (fd < 0) throw_errno("create " + new_path);
		::close(fd);
	}
	else if (::rename(s.path.c_str(), new_path.c_str()) != 0)
		throw_errno("rename " + s.path + " to " + new_path);
	if (m_dirty.erase(s.path)) m_dirty.insert(new_path);
	s.path = new_path;
}

std::vector<range> store::slot_ranges(int const id) const
{
	std::lock_guard<std::mutex> l(m_mutex);
	return get_slot(id).verified.list();
}

void store::set_slot_ranges(int const id, std::vector<range> const& r)
{
	std::lock_guard<std::mutex> l(m_mutex);
	range_set s;
	for (auto const& x : r) s.add(x.first, x.second);
	get_slot(id).verified = std::move(s);
}

std::string store::read_piece(int const key, int const piece)
{
	std::lock_guard<std::mutex> l(m_mutex);
	torrent const& t = get_torrent(key);
	std::string ret(std::size_t(t.piece_size(piece)), '\0');
	if (!read_locked(t, piece, 0, ret.data(), int(ret.size()))) ret.clear();
	return ret;
}

std::string store::read_slot(int const id, std::int64_t const offset, int const len)
{
	std::lock_guard<std::mutex> l(m_mutex);
	std::string ret(std::size_t(len), '\0');
	pread_full(get_slot(id).path, ret.data(), len, offset);
	return ret;
}

void store::copy_ranges(int const src, int const dst, std::vector<range> const& ranges)
{
	std::lock_guard<std::mutex> l(m_mutex);
	slot const& s = get_slot(src);
	slot& d = get_slot(dst);
	std::vector<char> buf(1 << 20);
	for (auto const& r : ranges)
	{
		if (!s.verified.contains(r.first, r.second))
			throw std::invalid_argument("copying bytes that were never verified");
		for (std::int64_t p = r.first; p < r.second;)
		{
			auto const n = std::min<std::int64_t>(r.second - p, std::int64_t(buf.size()));
			pread_full(s.path, buf.data(), n, p);
			pwrite_full(d.path, d.size, buf.data(), n, p);
			p += n;
		}
		d.verified.add(r.first, r.second);
	}
}

std::vector<range> store::merge_slots(int const src, int const dst)
{
	std::unique_lock<std::mutex> l(m_mutex);
	slot const& s = get_slot(src);
	slot const& d = get_slot(dst);
	if (s.size != d.size) throw std::invalid_argument("slots differ in size");

	std::vector<char> a(1 << 20), b(1 << 20);
	std::vector<range> missing;
	for (auto const& r : s.verified.list())
	{
		for (auto const& o : d.verified.inside(r.first, r.second))
		{
			for (std::int64_t p = o.first; p < o.second;)
			{
				auto const n = std::min<std::int64_t>(o.second - p, std::int64_t(a.size()));
				pread_full(s.path, a.data(), n, p);
				pread_full(d.path, b.data(), n, p);
				if (std::memcmp(a.data(), b.data(), std::size_t(n)) != 0) return {{p, p + n}};
				p += n;
			}
		}
		for (auto const& m : d.verified.outside(r.first, r.second)) missing.push_back(m);
	}
	l.unlock();
	copy_ranges(src, dst, missing);
	l.lock();
	for (auto& t : m_torrents)
		for (auto& f : t.second.files)
			if (f.slot == src) f.slot = dst;
	return {};
}

void store::add_torrent(int const key, int const piece_length, std::int64_t const total_size
	, std::vector<std::tuple<std::int64_t, std::int64_t, bool>> const& files
	, std::string staging_dir, std::map<int, std::string> const& staged)
{
	std::lock_guard<std::mutex> l(m_mutex);
	if (m_torrents.count(key)) throw std::invalid_argument("torrent exists");
	torrent t{piece_length, total_size, {}, std::move(staging_dir), {}};
	for (auto const& f : files)
		t.files.push_back({std::get<0>(f), std::get<1>(f), std::get<2>(f), -1});
	for (auto const& s : staged)
	{
		if (s.first < 0 || s.first >= t.num_pieces()) continue;
		if (::access(t.staging_path(s.first).c_str(), R_OK | W_OK) != 0) continue;
		int const n = (t.piece_size(s.first) + block_size - 1) / block_size;
		for (int b = 0; b < n && b < int(s.second.size()); ++b)
			if (s.second[std::size_t(b)] == '\1') mark_staged(t, s.first, b);
	}
	m_torrents.emplace(key, std::move(t));
}

void store::remove_torrent(int const key, bool const delete_staging)
{
	std::lock_guard<std::mutex> l(m_mutex);
	torrent& t = get_torrent(key);
	if (delete_staging)
		while (!t.staged.empty()) drop_staged(t, t.staged.begin()->first);
	m_torrents.erase(key);
}

bool store::has_torrent(int const key) const
{
	std::lock_guard<std::mutex> l(m_mutex);
	return m_torrents.count(key) > 0;
}

void store::map_file(int const key, int const file, int const id)
{
	std::lock_guard<std::mutex> l(m_mutex);
	file_map& f = get_torrent(key).files.at(std::size_t(file));
	if (id >= 0 && get_slot(id).size != f.size)
		throw std::invalid_argument("file and slot differ in size");
	f.slot = id;
}

std::map<int, std::string> store::staged(int const key) const
{
	std::lock_guard<std::mutex> l(m_mutex);
	std::map<int, std::string> ret;
	for (auto const& s : get_torrent(key).staged)
	{
		std::string bits;
		for (bool const b : s.second.blocks) bits.push_back(b ? '\1' : '\0');
		ret[s.first] = std::move(bits);
	}
	return ret;
}

std::int64_t store::staged_bytes() const
{
	std::lock_guard<std::mutex> l(m_mutex);
	std::int64_t n = 0;
	for (auto const& t : m_torrents)
		for (auto const& s : t.second.staged)
			n += std::count(s.second.blocks.begin(), s.second.blocks.end(), true) * block_size;
	return n;
}

digest store::piece_digest(int const key, int const piece, std::map<int, int> const& alt
	, bool const v2)
{
	std::lock_guard<std::mutex> l(m_mutex);
	torrent const& t = get_torrent(key);
	int const size = t.piece_size(piece);
	digest ret;
	std::vector<char> buf(static_cast<std::size_t>(size));
	if (!read_verified(t, piece, 0, buf.data(), size, alt, &ret.borrowed)) return ret;
	ret.covered = true;
	ret.sha1 = lt::hasher(buf.data(), size).final().to_string();
	int payload = 0;
	for (auto const& s : segments(t, piece, 0, size))
		if (s.file >= 0) payload = s.piece_offset + s.len;
	if (v2)
		for (int off = 0; off < payload; off += block_size)
			ret.blocks.push_back(lt::hasher256(buf.data() + off
				, std::min(block_size, payload - off)).final().to_string());
	buf.resize(std::size_t(payload));
	ret.informative = looks_informative(buf.data(), buf.size());
	return ret;
}

bool store::stage_from(int const key, int const piece, std::map<int, int> const& alt)
{
	std::lock_guard<std::mutex> l(m_mutex);
	torrent& t = get_torrent(key);
	int const size = t.piece_size(piece);
	std::vector<char> buf(static_cast<std::size_t>(size));
	if (!read_verified(t, piece, 0, buf.data(), size, alt)) return false;
	for (int off = 0, b = 0; off < size; off += block_size, ++b)
		if (is_staged(t, piece, b) || !block_verified(t, piece, b))
			write_staged(t, piece, off, buf.data() + off, std::min(block_size, size - off));
	return true;
}

void store::stage_available(int const key, int const piece)
{
	std::lock_guard<std::mutex> l(m_mutex);
	torrent& t = get_torrent(key);
	int const size = t.piece_size(piece);
	std::vector<char> buf(block_size);
	for (int off = 0, b = 0; off < size; off += block_size, ++b)
	{
		if (is_staged(t, piece, b) || !block_verified(t, piece, b)) continue;
		int const n = std::min(block_size, size - off);
		if (read_verified(t, piece, off, buf.data(), n, {}))
			write_staged(t, piece, off, buf.data(), n);
	}
}

void store::discard_staged(int const key, int const piece) { clear_piece(key, piece); }

std::vector<std::string> store::slot_block_hashes(int const id)
{
	std::vector<std::string> ret;
	std::unique_lock<std::mutex> l(m_mutex);
	std::int64_t const size = get_slot(id).size;
	std::vector<char> buf(1 << 20);
	for (std::int64_t p = 0; p < size;)
	{
		auto const n = std::min<std::int64_t>(size - p, std::int64_t(buf.size()));
		pread_full(get_slot(id).path, buf.data(), n, p);
		for (std::int64_t o = 0; o < n; o += block_size)
			ret.push_back(lt::hasher256(buf.data() + o
				, int(std::min<std::int64_t>(block_size, n - o))).final().to_string());
		p += n;
		// let the worker thread in between chunks of a large file
		l.unlock();
		l.lock();
	}
	return ret;
}

void store::commit(int const key, int const piece)
{
	enqueue([this, key, piece] { commit_now(key, piece); });
}

std::vector<event> store::pop_events()
{
	std::lock_guard<std::mutex> l(m_event_mutex);
	return std::exchange(m_events, {});
}

void store::flush()
{
	std::lock_guard<std::mutex> l(m_mutex);
	while (!m_dirty.empty())
	{
		std::string const path = *m_dirty.begin();
		// staging files come and go between flushes
		if (::access(path.c_str(), F_OK) == 0) sync_fd(m_fds.get(path, false, 0), path);
		m_dirty.erase(path);
	}
}

} // namespace tw
