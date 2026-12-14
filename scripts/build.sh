#!/bin/sh
# Builds TorrentWeaver inside the project folder. Safe to run again.
#
# Needs: a C++17 compiler, CMake, Ninja, patch, OpenSSL 3, Python 3.11+ and uv.
# Downloads into .deps/ and .venv/: libtorrent and Boost sources (checked
# against the hashes below) and pybind11. Nothing is installed system-wide.
set -eu
cd "$(dirname "$0")/.."

PYTHON=${PYTHON:-3.13}
PYBIND11=3.1.0
LT=libtorrent-rasterbar-2.1.3.tar.gz
LT_URL=https://github.com/arvidn/libtorrent/releases/download/v2.1.3/$LT
LT_SHA=de05681acc564651211b4351af7d633a7a225587f0604611d657729dec299ae6
BOOST=boost-1.92.0-b2-nodocs.tar.xz
BOOST_URL=https://github.com/boostorg/boost/releases/download/boost-1.92.0/$BOOST
BOOST_SHA=ea7b982002cc9dfbe59b0b217b206f470dc75f3de0bb2973d844118934d82411

for tool in cmake ninja uv curl patch; do
	command -v $tool >/dev/null || { echo "missing: $tool" >&2; exit 1; }
done
if [ -z "${OPENSSL_ROOT_DIR:-}" ] && command -v brew >/dev/null; then
	OPENSSL_ROOT_DIR=$(brew --prefix openssl@3)
	export OPENSSL_ROOT_DIR
fi

sha256() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

fetch() { # file url sha256
	if [ ! -f ".deps/dl/$1" ]; then
		echo "downloading $1"
		curl -fL --progress-bar -o ".deps/dl/$1.part" "$2"
		mv ".deps/dl/$1.part" ".deps/dl/$1"
	fi
	[ "$(sha256 ".deps/dl/$1")" = "$3" ] || { echo "$1 does not match its SHA-256" >&2; exit 1; }
}

mkdir -p .deps/dl
fetch "$LT" "$LT_URL" "$LT_SHA"
fetch "$BOOST" "$BOOST_URL" "$BOOST_SHA"

# unpack next to the target first, so an interrupted run can't leave half a tree
unpack() { # archive target [members...]
	[ -d ".deps/$2" ] && return
	rm -rf .deps/tmp && mkdir .deps/tmp
	archive=$1 target=$2
	shift 2
	tar -xf ".deps/dl/$archive" -C .deps/tmp --strip-components 1 "$@"
	mv .deps/tmp ".deps/$target"
}
unpack "$LT" libtorrent
# also reaches a tree that was unpacked before a patch existed
for p in patches/libtorrent-*.patch; do
	# what can be taken out again is already in
	patch -R -f --dry-run -d .deps/libtorrent -p1 <"$p" >/dev/null 2>&1 ||
		patch -s -d .deps/libtorrent -p1 <"$p"
done
unpack "$BOOST" boost 'boost-1.92.0/boost' 'boost-1.92.0/LICENSE_1_0.txt'

[ -d .venv ] || uv venv --python "$PYTHON" .venv
VIRTUAL_ENV=$PWD/.venv uv pip install --quiet "pybind11==$PYBIND11"

cmake -S . -B build -G Ninja -DPython_EXECUTABLE="$PWD/.venv/bin/python" >/dev/null
ninja -C build _native
./tw --version
