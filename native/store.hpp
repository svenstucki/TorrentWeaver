// Shared byte-range store.
//
// A "slot" is one physical file on disk, plus the set of byte ranges in it that
// some torrent's hash has proven. Files from several torrents can map to the
// same slot. Blocks arriving from peers are never written to a slot directly:
// they wait in a per-torrent staging area until the piece they belong to passes
// that torrent's own hash check, and only then are they committed.
//
// All disk work runs on one worker thread, in submission order. That is what
// makes "a hash reflects every write before it" trivially true.

#pragma once

#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <list>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <system_error>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

namespace tw {

constexpr int block_size = 0x4000;

using range = std::pair<std::int64_t, std::int64_t>; // [first, second)

class range_set
{
public:
	void add(std::int64_t a, std::int64_t b);
	void remove(std::int64_t a, std::int64_t b);
	bool contains(std::int64_t a, std::int64_t b) const;
	// the parts of [a, b) that are in the set / not in the set
	std::vector<range> inside(std::int64_t a, std::int64_t b) const;
	std::vector<range> outside(std::int64_t a, std::int64_t b) const;
	std::vector<range> list() const { return {m_r.begin(), m_r.end()}; }
	std::int64_t total() const;
	bool empty() const { return m_r.empty(); }

private:
	std::map<std::int64_t, std::int64_t> m_r;
};

struct file_map
{
	std::int64_t offset;
	std::int64_t size;
	bool pad;
	int slot; // -1 when not mapped
};

struct event
{
	enum kind_t { committed, conflict, lost, io_error };
	kind_t kind;
	int torrent;
	int piece;
	std::vector<int> files;
	std::string message;
};

// A cheap test for "this data could belong to anything": few distinct 64-byte
// chunks means runs of zeros or some other short repeating filler.
bool looks_informative(char const* buf, std::size_t size);

// How two equally long stretches differ.
struct difference
{
	std::size_t first = 0, last = 0; // the differing bytes lie in [first, last)
	std::size_t count = 0;
	std::size_t zeros_a = 0, zeros_b = 0; // how many of them are zero on one side
};
difference compare(char const* a, char const* b, std::size_t size);

struct digest
{
	bool covered = false;
	// false when the data is so repetitive that a matching hash says little
	// about whether two files are the same (e.g. a run of zeros)
	bool informative = false;
	// files whose bytes came (partly) from an `alt` slot. May be fewer than
	// asked for: our own slot can have gained the bytes since the caller looked.
	std::vector<int> borrowed;
	std::string sha1;                // over the whole piece, padding included
	std::vector<std::string> blocks; // SHA-256 of each 16 KiB block (v2)
};

// Keeps a bounded number of file descriptors open.
class fd_cache
{
public:
	~fd_cache() { clear(); }
	int get(std::string const& path, bool create, std::int64_t truncate_to);
	void close(std::string const& path);
	void clear();

private:
	struct entry { int fd; std::list<std::string>::iterator pos; };
	std::unordered_map<std::string, entry> m_fds;
	std::list<std::string> m_lru;
	static constexpr std::size_t limit = 100;
};

class store
{
public:
	store();
	~store();

	// --- called from Python -------------------------------------------------

	void add_slot(int id, std::string path, std::int64_t size, std::vector<range> const& verified);
	void remove_slot(int id, bool unlink_file);
	void rename_slot(int id, std::string const& new_path);
	std::vector<range> slot_ranges(int id) const;
	void set_slot_ranges(int id, std::vector<range> const& r);
	std::string read_slot(int id, std::int64_t offset, int len);
	// A piece as it would be hashed: staged data first, then verified data.
	// Empty if some of it is missing.
	std::string read_piece(int key, int piece);
	void copy_ranges(int src, int dst, std::vector<range> const& ranges);

	// Compares the bytes both slots have verified. If they agree, copies what
	// dst lacks from src, repoints every file mapped to src at dst, and returns
	// an empty list. If they differ nothing changes and the first differing
	// range is returned. src's file is left on disk for the caller to delete
	// once the new mapping has been saved.
	std::vector<range> merge_slots(int src, int dst);

	void add_torrent(int key, int piece_length, std::int64_t total_size
		, std::vector<std::tuple<std::int64_t, std::int64_t, bool>> const& files
		, std::string staging_dir, std::map<int, std::string> const& staged);
	void remove_torrent(int key, bool delete_staging);
	bool has_torrent(int key) const;
	void map_file(int key, int file, int slot);
	std::map<int, std::string> staged(int key) const;
	std::int64_t staged_bytes() const;

	// Hash a piece using only verified data. `alt` lists other slots to try for
	// a file when the file's own slot lacks the bytes.
	digest piece_digest(int key, int piece, std::map<int, int> const& alt, bool v2);
	// Copy into staging whatever piece_digest() had to take from `alt`.
	bool stage_from(int key, int piece, std::map<int, int> const& alt);
	// Copy into staging every block of a piece our slots can supply, so that the
	// piece no longer depends on how its files are mapped.
	void stage_available(int key, int piece);
	void discard_staged(int key, int piece);
	std::vector<std::string> slot_block_hashes(int id);

	void commit(int key, int piece); // queued
	std::vector<event> pop_events();
	void flush();
	// While held, the worker thread runs no jobs.
	void hold();
	void release();
	void drain();

	// --- called from the disk adapter --------------------------------------

	void enqueue(std::function<void()> job);

	// These run on the worker thread.
	std::error_code write_block(int key, int piece, int offset, char const* buf, int len);
	std::error_code read(int key, int piece, int offset, char* buf, int len);
	// Data that is neither staged nor verified leaves the hash all zero, so the
	// check fails without being reported as a disk error.
	std::error_code hash_piece(int key, int piece, bool v1, int num_v2, std::string& sha1
		, std::vector<std::string>& v2);
	void clear_piece(int key, int piece);
	void commit_now(int key, int piece);
	std::vector<int> available_blocks(int key, int piece);

private:
	struct slot
	{
		std::string path;
		std::int64_t size;
		range_set verified;
	};

	struct staged_piece
	{
		std::vector<bool> blocks;
	};

	struct torrent
	{
		int piece_length;
		std::int64_t total_size;
		std::vector<file_map> files;
		std::string staging_dir;
		std::map<int, staged_piece> staged;

		int num_pieces() const
		{ return int((total_size + piece_length - 1) / piece_length); }
		int piece_size(int p) const
		{
			std::int64_t const start = std::int64_t(p) * piece_length;
			return int(std::min<std::int64_t>(piece_length, total_size - start));
		}
		std::string staging_path(int piece) const
		{ return staging_dir + "/" + std::to_string(piece) + ".piece"; }
	};

	struct segment
	{
		int file;                // -1 for padding
		std::int64_t file_offset;
		int piece_offset;
		int len;
	};

	// all private functions expect m_mutex to be held
	std::vector<segment> segments(torrent const& t, int piece, int offset, int len) const;
	slot& get_slot(int id);
	slot const& get_slot(int id) const;
	torrent& get_torrent(int key);
	torrent const& get_torrent(int key) const;
	void pread_full(std::string const& path, char* buf, std::int64_t len, std::int64_t off);
	void pwrite_full(std::string const& path, std::int64_t file_size, char const* buf
		, std::int64_t len, std::int64_t off);
	bool is_staged(torrent const& t, int piece, int block) const;
	bool block_verified(torrent const& t, int piece, int block) const;
	// false if some byte is neither staged nor verified
	bool read_locked(torrent const& t, int piece, int offset, char* buf, int len);
	bool read_verified(torrent const& t, int piece, int offset, char* buf, int len
		, std::map<int, int> const& alt, std::vector<int>* borrowed = nullptr);
	void mark_staged(torrent& t, int piece, int block);
	void write_staged(torrent& t, int piece, int offset, char const* buf, int len);
	void drop_staged(torrent& t, int piece);
	void run();

	mutable std::mutex m_mutex;
	std::map<int, slot> m_slots;
	std::map<int, torrent> m_torrents;
	fd_cache m_fds;
	std::set<std::string> m_dirty;

	std::mutex m_event_mutex;
	std::vector<event> m_events;

	std::mutex m_queue_mutex;
	std::condition_variable m_queue_cond;
	std::condition_variable m_idle_cond;
	std::deque<std::function<void()>> m_queue;
	bool m_running_job = false;
	bool m_quit = false;
	int m_hold = 0;
	std::thread m_thread;
};

} // namespace tw
