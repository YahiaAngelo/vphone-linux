/*
 * Force-included into apfsprogs and winapfs' compat.c for the CLANG64 build, in place
 * of winapfs' MSVC kfsck_compat.h (which defines __attribute__ away and would break
 * mingw's headers). off_t is 64-bit through _FILE_OFFSET_BITS=64; mingw provides
 * ssize_t and the GCC builtins, so only loff_t is missing.
 */
#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>
typedef long long loff_t;
