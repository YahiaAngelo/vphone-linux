#pragma once
// SPDX-License-Identifier: GPL-3.0-or-later
// Linux build of dyld's kernel collection builder: what the macOS SDK would define
#ifndef __printflike
#define __printflike(a, b) __attribute__((format(printf, a, b)))
#endif
#define DEPLOYMENT_RUNTIME_SWIFT 1
// The macOS SDK's: every architecture the host builders support (MachOFile.h, OptimizerBranches.cpp, MachOAnalyzer.cpp)
#define SUPPORT_ARCH_arm64e 1
#define SUPPORT_ARCH_arm64_32 1
// macOS's fcntl(F_GETPATH): the path an open descriptor refers to
#include <unistd.h>
#include <stdio.h>
static inline int kcb_getpath(int fd, char *out) {
    char link[64]; snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, out, 1023); if (n < 0) return -1; out[n] = 0; return 0;
}
