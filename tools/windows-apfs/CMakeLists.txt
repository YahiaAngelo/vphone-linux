# Windows-native APFS tools, built with MSYS2 CLANG64 (mingw-w64, UCRT).
#
# Compiles winapfs' user-mode linux-apfs-rw engine (kshim + linux-apfs-rw, without its
# WinFsp front-end) and apfsprogs' apfsck from an unmodified winapfs checkout, plus:
#   apfs-inject.exe  this directory's tar-into-volume injector (tools/ssh-ramdisk-inject.sh)
#   apfs-sftp-server.exe  read-only SFTP v3 over stdio (no WinFsp or filesystem driver)
#   apfsck.exe       apfsck with a container offset front-end (apfsck-main.c)
# winapfs' own CMakeLists requires MSVC; the preludes in compat/ carry the two
# mingw-only differences. Use build.sh, which pins the winapfs commit.
cmake_minimum_required(VERSION 3.20)
project(vphone-windows-apfs LANGUAGES C)

if(NOT WIN32 OR MSVC)
	message(FATAL_ERROR "build with the MSYS2 CLANG64 toolchain (tools/windows-apfs/build.sh)")
endif()
set(WINAPFS_DIR "" CACHE PATH "winapfs checkout (tools/windows-apfs/build.sh pins its commit)")
if(NOT EXISTS "${WINAPFS_DIR}/src/kshim/api/apfsrw.h")
	message(FATAL_ERROR "WINAPFS_DIR=${WINAPFS_DIR} is not a winapfs checkout")
endif()

set(TP ${WINAPFS_DIR}/third_party)
set(LZFSE ${TP}/apfs-fuse/3rdparty/lzfse/src)
set(COMPAT ${CMAKE_CURRENT_SOURCE_DIR}/compat)
# -fms-extensions: kshim's per-thread state is __declspec(thread), which mingw's
# __declspec macro would otherwise turn into an ignored attribute.
add_compile_options(-fms-extensions)

add_library(zlib STATIC
	${TP}/zlib/adler32.c ${TP}/zlib/compress.c ${TP}/zlib/crc32.c ${TP}/zlib/deflate.c
	${TP}/zlib/infback.c ${TP}/zlib/inffast.c ${TP}/zlib/inflate.c ${TP}/zlib/inftrees.c
	${TP}/zlib/trees.c ${TP}/zlib/uncompr.c ${TP}/zlib/zutil.c)
target_include_directories(zlib PUBLIC ${TP}/zlib)
target_compile_options(zlib PRIVATE -w)

add_library(lzfse STATIC
	${LZFSE}/lzfse_decode.c ${LZFSE}/lzfse_decode_base.c ${LZFSE}/lzfse_encode.c
	${LZFSE}/lzfse_encode_base.c ${LZFSE}/lzfse_fse.c ${LZFSE}/lzvn_decode_base.c
	${LZFSE}/lzvn_encode_base.c)
target_include_directories(lzfse PUBLIC ${LZFSE})
target_compile_options(lzfse PRIVATE -w)

# linux-apfs-rw on the kernel shim (C23 for typeof)
file(GLOB APFSRW_SRC ${TP}/linux-apfs-rw/*.c)
file(GLOB KSHIM_SRC ${WINAPFS_DIR}/src/kshim/*.c)
add_library(apfsrw STATIC ${APFSRW_SRC} ${KSHIM_SRC})
set_target_properties(apfsrw PROPERTIES C_STANDARD 23 C_STANDARD_REQUIRED ON)
target_include_directories(apfsrw BEFORE PRIVATE ${WINAPFS_DIR}/src/kshim/include ${TP}/linux-apfs-rw)
target_include_directories(apfsrw PUBLIC ${WINAPFS_DIR}/src/kshim/api)
target_link_libraries(apfsrw PRIVATE lzfse zlib)
target_compile_definitions(apfsrw PRIVATE NOMINMAX UNICODE _UNICODE)
# kshim.h redefines the CRT S_IF* macros on purpose; the driver mixes signed/unsigned chars.
target_compile_options(apfsrw PRIVATE "SHELL:-include ${COMPAT}/engine-prelude.h"
	-Wno-macro-redefined -Wno-pointer-sign -Wno-int-to-void-pointer-cast)

add_executable(apfs-inject apfs-inject.c)
set_target_properties(apfs-inject PROPERTIES C_STANDARD 17)
target_compile_options(apfs-inject PRIVATE -Wall -Wextra -Werror)
target_link_libraries(apfs-inject PRIVATE apfsrw shell32)
target_link_options(apfs-inject PRIVATE -static)

add_executable(apfs-sftp-server apfs-sftp-server.c)
set_target_properties(apfs-sftp-server PROPERTIES C_STANDARD 17 C_STANDARD_REQUIRED ON)
target_compile_options(apfs-sftp-server PRIVATE -Wall -Wextra -Werror)
target_link_libraries(apfs-sftp-server PRIVATE apfsrw shell32)
target_link_options(apfs-sftp-server PRIVATE -static)

# apfsck: winapfs' Win32 POSIX layer (compat.c, compat/) over unmodified apfsprogs sources
set(FSCK_DIR ${WINAPFS_DIR}/src/fsck)
set(APFSPROGS ${TP}/apfsprogs)
file(GLOB APFSCK_SRC ${APFSPROGS}/apfsck/*.c)
file(GLOB APFSPROGS_LIB_SRC ${APFSPROGS}/lib/*.c)
add_executable(apfsck apfsck-main.c ${FSCK_DIR}/compat.c ${APFSCK_SRC} ${APFSPROGS_LIB_SRC})
set_target_properties(apfsck PROPERTIES C_STANDARD 23 C_STANDARD_REQUIRED ON)
set_source_files_properties(${FSCK_DIR}/compat.c ${APFSCK_SRC} ${APFSPROGS_LIB_SRC} PROPERTIES
	INCLUDE_DIRECTORIES "${FSCK_DIR}/compat;${APFSPROGS}/include"
	COMPILE_OPTIONS "-include;${COMPAT}/fsck-prelude.h"
	COMPILE_DEFINITIONS "_FILE_OFFSET_BITS=64")
set_source_files_properties(${APFSPROGS}/apfsck/apfsck.c PROPERTIES COMPILE_DEFINITIONS "_FILE_OFFSET_BITS=64;main=apfsck_main")
target_link_libraries(apfsck PRIVATE lzfse zlib shell32)
target_link_options(apfsck PRIVATE -static)
