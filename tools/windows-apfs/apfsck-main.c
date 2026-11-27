/*
 * apfsck front-end for a bare APFS container stored at a byte offset of a file, such as
 * the payload of an rdsk IM4P (tools/ssh-ramdisk-windows.py finds the offset).
 * Runs apfsprogs' unmodified checker through winapfs' Win32 compat layer.
 *
 *   apfsck [-c] [-u] [-w] [-v] [--offset N] [--size N] IMAGE
 *
 * Exit status is apfsck's: 0 clean, nonzero when it reported a problem.
 * SPDX-License-Identifier: GPL-2.0-only
 */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>

int apfsck_main(int argc, char *argv[]);
void kfsck_set_partition(unsigned long long offset, unsigned long long size);

static int parse_u64(const char *s, unsigned long long *out)
{
	char *end;
	errno = 0;
	*out = strtoull(s, &end, 0);
	return errno || end == s || *end || *s == '-' ? -1 : 0;
}

int main(void)
{
	int wargc, n = 0;
	wchar_t **wargv = CommandLineToArgvW(GetCommandLineW(), &wargc);
	char **argv = calloc((size_t)wargc + 2, sizeof(*argv));
	unsigned long long offset = 0, size = 0;

	if (!wargv || !argv)
		return 2;
	argv[n++] = "apfsck";
	for (int i = 1; i < wargc; i++) {
		int len = WideCharToMultiByte(CP_UTF8, 0, wargv[i], -1, NULL, 0, NULL, NULL);
		char *a = malloc((size_t)len);
		if (!a || !WideCharToMultiByte(CP_UTF8, 0, wargv[i], -1, a, len, NULL, NULL))
			return 2;
		if ((!strcmp(a, "--offset") || !strcmp(a, "--size")) && i + 1 < wargc) {
			unsigned long long *dst = a[2] == 'o' ? &offset : &size;
			int l2 = WideCharToMultiByte(CP_UTF8, 0, wargv[++i], -1, NULL, 0, NULL, NULL);
			char *v = malloc((size_t)l2);
			if (!v || !WideCharToMultiByte(CP_UTF8, 0, wargv[i], -1, v, l2, NULL, NULL) || parse_u64(v, dst)) {
				fprintf(stderr, "apfsck: bad %s value\n", a);
				return 2;
			}
			continue;
		}
		argv[n++] = a;
	}
	if (offset || size)
		kfsck_set_partition(offset, size);
	return apfsck_main(n, argv);
}
