cmake_minimum_required(VERSION 3.25)
project(torrentweaver_native CXX)

# All third-party sources live in .deps/, placed there by scripts/build.sh.
set(DEPS ${CMAKE_CURRENT_SOURCE_DIR}/.deps)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE RelWithDebInfo)
endif()

set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(webtorrent OFF CACHE BOOL "" FORCE)
set(i2p OFF CACHE BOOL "" FORCE)
set(BOOST_ROOT ${DEPS}/boost)
set(Boost_NO_SYSTEM_PATHS ON)
set(CMAKE_POLICY_DEFAULT_CMP0167 OLD)
add_subdirectory(${DEPS}/libtorrent ${CMAKE_BINARY_DIR}/libtorrent EXCLUDE_FROM_ALL)

find_package(Python 3.11 REQUIRED COMPONENTS Interpreter Development.Module)
execute_process(COMMAND ${Python_EXECUTABLE} -m pybind11 --cmakedir
  OUTPUT_VARIABLE pybind11_DIR OUTPUT_STRIP_TRAILING_WHITESPACE COMMAND_ERROR_IS_FATAL ANY)
find_package(pybind11 CONFIG REQUIRED)

pybind11_add_module(_native native/bindings.cpp native/peers.cpp native/shared_disk.cpp native/store.cpp)
target_link_libraries(_native PRIVATE torrent-rasterbar)
target_compile_options(_native PRIVATE -Wall -Wextra)
set_target_properties(_native PROPERTIES
  LIBRARY_OUTPUT_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}/torrentweaver)
