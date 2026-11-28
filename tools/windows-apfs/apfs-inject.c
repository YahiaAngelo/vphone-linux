/*
 * apfs-inject: tools/ssh-ramdisk-inject.sh for Windows, without a file system driver.
 *
 *   apfs-inject [--offset N] [--size N] [--volume N] IMAGE STAGE.tar
 *
 * Mounts volume N (default 0) of the APFS container at [offset, offset+size) of IMAGE
 * read-write through winapfs' user-mode linux-apfs-rw engine, then does what the Linux
 * script does with `mount -t apfs -o readwrite,vol=0` and GNU tar, as root:
 *   1. rm -rf the DROP list;
 *   2. unlink every regular file or symlink the tar would replace, never a directory;
 *   3. extract the tar: existing directories keep their metadata (--no-overwrite-dir),
 *      new entries take the archived mode, symlinks their target, times are "now" (--touch);
 *   4. chown -Rh 0:0 the whole volume (lchown: symlinks are not followed); like Linux's
 *      chown, this clears setuid, and setgid with group-execute, on non-directories;
 *   5. rm -rf the DROP list again; sync; unmount.
 * The tar may be ustar, pax or GNU (tools/ssh-ramdisk-windows.py stage writes pax). Member
 * names must be printable ASCII; hard links, regular files, symlinks and directories only.
 * Paths are resolved component by component without following the volume's symlinks; an
 * entry below an existing non-directory is an error rather than the host-dependent result
 * of the shell script.
 *
 *   apfs-inject [--offset N] [--size N] [--volume N] --get PATH IMAGE OUT
 *   apfs-inject [--offset N] [--size N] [--volume N] --put PATH [--mode MODE] IMAGE FILE
 *
 * One regular file, for patchers that change a file in place (vphone-cli's restore-ramdisk
 * seal patch, which mounts the image read-write on macOS and Linux). --get copies PATH's data
 * out of a read-only mount (compressed files are read decompressed) and prints
 * "mode 0755 uid 0 gid 0 size N". --put writes FILE as PATH the way a root `cp` to a sibling
 * and `mv` over the target do on a mounted volume: a new, uncompressed file renamed over the
 * old one, with MODE (default: the old file's mode, else 0755) and the old file's owner
 * (default 0:0). Nothing else in the volume changes: no DROP list, no chown.
 *
 * SPDX-License-Identifier: GPL-2.0-only (links winapfs' engine)
 */
#include <errno.h>
#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>

#include <apfsrw.h>

/* Linux st_mode values, as the engine reports them */
#define M_IFMT		0170000
#define M_IFDIR		0040000
#define M_IFREG		0100000
#define M_IFLNK		0120000
#define M_ISUID		04000
#define M_ISGID		02000
#define M_IXGRP		00010

static const char *const DROP[] = {
	"usr/bin/img4tool",
	"usr/bin/img4",
	"usr/sbin/dietappleh13camerad",
	"usr/sbin/dietappleh16camerad",
	"usr/local/bin/wget",
	"usr/local/bin/procexp",
	"usr/standalone/firmware/S6TUUP1",
};

enum { T_REG, T_DIR, T_SYMLINK, T_HARDLINK };

struct entry {
	char *path;		/* normalized: no leading "./", no trailing '/', "" = root */
	char *link;		/* symlink target or hard-link source (normalized) */
	int type;
	uint32_t mode;
	const unsigned char *data;
	uint64_t size;
};

static struct {
	apfsrw_mount *m;
	apfsrw_node *root;
	unsigned long dropped, unlinked, dirs_new, dirs_kept, files, symlinks, hardlinks, chowned, setid_cleared;
} g;

static int fail(const char *fmt, ...)
{
	va_list ap;
	fputs("apfs-inject: ", stderr);
	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
	return -1;
}

/* stdout, not stderr: the engine logs from its worker thread, and one stream keeps lines whole */
static void engine_log(int level, const char *msg)
{
	size_t n = strlen(msg);
	while (n && (msg[n - 1] == '\n' || msg[n - 1] == '\r'))
		n--;
	printf("engine[%d]: %.*s\n", level, (int)n, msg);
}

static void *xmalloc(size_t n)
{
	void *p = malloc(n ? n : 1);
	if (!p) {
		fputs("apfs-inject: out of memory\n", stderr);
		exit(1);
	}
	return p;
}

static char *xstrndup(const char *s, size_t n)
{
	char *p = xmalloc(n + 1);
	memcpy(p, s, n);
	p[n] = 0;
	return p;
}

/* ------------------------------------------------------------ tar */

static uint64_t tar_num(const unsigned char *f, size_t n)
{
	uint64_t v = 0;
	if (f[0] & 0x80) {	/* GNU base-256 */
		v = f[0] & 0x3f;
		for (size_t i = 1; i < n; i++)
			v = (v << 8) | f[i];
		return v;
	}
	for (size_t i = 0; i < n && f[i]; i++) {
		if (f[i] == ' ')
			continue;
		if (f[i] < '0' || f[i] > '7')
			break;
		v = (v << 3) | (uint64_t)(f[i] - '0');
	}
	return v;
}

static bool tar_checksum_ok(const unsigned char *h)
{
	uint64_t want = tar_num(h + 148, 8), sum = 0;
	for (int i = 0; i < 512; i++)
		sum += (i >= 148 && i < 156) ? ' ' : h[i];
	return sum == want;
}

/* Strip "./" prefixes, collapse "//", drop the trailing '/'; reject absolute, "..", non-ASCII. */
static char *normalize(const char *in, size_t n, const char *what)
{
	char *out = xmalloc(n + 1);
	size_t o = 0, i = 0;

	if (n && in[0] == '/') {
		fail("%s: absolute member name '%.*s'", what, (int)n, in);
		return NULL;
	}
	while (i < n) {
		size_t s = i;
		while (i < n && in[i] != '/')
			i++;
		size_t len = i - s;
		while (i < n && in[i] == '/')
			i++;
		if (len == 0 || (len == 1 && in[s] == '.'))
			continue;
		if (len == 2 && in[s] == '.' && in[s + 1] == '.') {
			fail("%s: '..' in member name '%.*s'", what, (int)n, in);
			return NULL;
		}
		for (size_t k = s; k < s + len; k++) {
			unsigned char c = (unsigned char)in[k];
			if (c < 0x20 || c > 0x7e) {
				fail("%s: member name '%.*s' is not printable ASCII (byte 0x%02x)", what, (int)n, in, c);
				return NULL;
			}
		}
		if (o)
			out[o++] = '/';
		memcpy(out + o, in + s, len);
		o += len;
	}
	out[o] = 0;
	return out;
}

/* pax extended header records "LEN key=value\n" */
static int pax_parse(const unsigned char *p, uint64_t n, char **path, char **link, uint64_t *size, bool *has_size)
{
	uint64_t i = 0;
	while (i < n) {
		uint64_t len = 0, s = i;
		while (i < n && p[i] >= '0' && p[i] <= '9')
			len = len * 10 + (p[i++] - '0');
		if (i >= n || p[i] != ' ' || len == 0 || s + len > n || p[s + len - 1] != '\n')
			return fail("malformed pax header");
		const char *kv = (const char *)p + i + 1;
		size_t kvlen = (size_t)(s + len - 1 - (i + 1));
		const char *eq = memchr(kv, '=', kvlen);
		if (!eq)
			return fail("malformed pax record");
		size_t klen = (size_t)(eq - kv), vlen = kvlen - klen - 1;
		if (klen == 4 && !memcmp(kv, "path", 4)) {
			free(*path);
			*path = xstrndup(eq + 1, vlen);
		} else if (klen == 8 && !memcmp(kv, "linkpath", 8)) {
			free(*link);
			*link = xstrndup(eq + 1, vlen);
		} else if (klen == 4 && !memcmp(kv, "size", 4)) {
			char *v = xstrndup(eq + 1, vlen);
			*size = strtoull(v, NULL, 10);
			free(v);
			*has_size = true;
		}
		i = s + len;
	}
	return 0;
}

static int tar_parse(const unsigned char *buf, uint64_t n, struct entry **out, size_t *count)
{
	size_t cap = 256, cnt = 0;
	struct entry *ents = xmalloc(cap * sizeof(*ents));
	char *long_path = NULL, *long_link = NULL;
	uint64_t pax_size = 0;
	bool has_pax_size = false;
	uint64_t off = 0;

	for (;;) {
		if (off + 512 > n)
			return fail("tar: truncated archive");
		const unsigned char *h = buf + off;
		bool zero = true;
		for (int i = 0; i < 512 && zero; i++)
			zero = h[i] == 0;
		if (zero)
			break;
		if (!tar_checksum_ok(h))
			return fail("tar: bad header checksum at offset %" PRIu64, off);
		char type = (char)h[156];
		uint64_t size = tar_num(h + 124, 12);
		if (has_pax_size && type != 'x' && type != 'g')
			size = pax_size;
		const unsigned char *data = h + 512;
		uint64_t next = off + 512 + ((size + 511) & ~(uint64_t)511);
		if (type == '1' || type == '2' || type == '5')
			next = off + 512, size = 0;	/* no data */
		if (next > n || (uint64_t)(data - buf) + size > n)
			return fail("tar: member data runs past the end");

		switch (type) {
		case 'x':
			if (pax_parse(data, size, &long_path, &long_link, &pax_size, &has_pax_size))
				return -1;
			off = next;
			continue;
		case 'g':
			off = next;
			continue;
		case 'L':
			free(long_path);
			long_path = xstrndup((const char *)data, strnlen((const char *)data, (size_t)size));
			off = next;
			continue;
		case 'K':
			free(long_link);
			long_link = xstrndup((const char *)data, strnlen((const char *)data, (size_t)size));
			off = next;
			continue;
		}

		char raw[257];
		if (long_path) {
			snprintf(raw, sizeof(raw), "%s", "");
		} else if (!memcmp(h + 257, "ustar", 5) && h[345]) {
			snprintf(raw, sizeof(raw), "%.155s/%.100s", (const char *)h + 345, (const char *)h);
		} else {
			snprintf(raw, sizeof(raw), "%.100s", (const char *)h);
		}
		const char *name = long_path ? long_path : raw;
		char rawlink[101];
		snprintf(rawlink, sizeof(rawlink), "%.100s", (const char *)h + 157);
		const char *lname = long_link ? long_link : rawlink;

		struct entry e = { 0 };
		e.mode = (uint32_t)tar_num(h + 100, 8) & 07777;
		e.path = normalize(name, strlen(name), "tar");
		if (!e.path)
			return -1;
		switch (type) {
		case '0': case '\0': case '7':
			e.type = T_REG;
			e.data = data;
			e.size = size;
			break;
		case '5':
			e.type = T_DIR;
			break;
		case '2':
			e.type = T_SYMLINK;
			if (!*lname)
				return fail("tar: %s: empty symlink target", e.path);
			for (const char *c = lname; *c; c++)
				if ((unsigned char)*c < 0x20 || (unsigned char)*c > 0x7e)
					return fail("tar: %s: symlink target is not printable ASCII", e.path);
			e.link = xstrndup(lname, strlen(lname));
			break;
		case '1':
			e.type = T_HARDLINK;
			e.link = normalize(lname, strlen(lname), "tar hard link");
			if (!e.link)
				return -1;
			break;
		default:
			return fail("tar: %s: unsupported member type '%c'", e.path, type);
		}
		if (!*e.path && e.type != T_DIR)
			return fail("tar: a non-directory member names the root");
		if (cnt == cap)
			ents = realloc(ents, (cap *= 2) * sizeof(*ents));
		if (!ents)
			return fail("out of memory");
		ents[cnt++] = e;
		free(long_path);
		free(long_link);
		long_path = long_link = NULL;
		has_pax_size = false;
		off = next;
	}
	*out = ents;
	*count = cnt;
	return 0;
}

/* ------------------------------------------------------------ volume paths */

static uint32_t node_mode(apfsrw_node *n)
{
	apfsrw_stat st;
	return apfsrw_getattr(n, &st) ? 0 : st.mode;
}

/*
 * Resolve the directory holding the last component of path, without following symlinks.
 * mkdirs: create missing intermediate directories (0755, as tar does for implied parents).
 * Returns 0 with *dir referenced and *leaf pointing into path, -ENOENT if an intermediate
 * directory is missing, -ENOTDIR if one is not a directory.
 */
static int parent_of(const char *path, bool mkdirs, apfsrw_node **dir, const char **leaf, size_t *leaflen)
{
	apfsrw_node *cur = apfsrw_get(g.root);
	const char *p = path;

	for (;;) {
		const char *slash = strchr(p, '/');
		if (!slash) {
			*dir = cur;
			*leaf = p;
			*leaflen = strlen(p);
			return 0;
		}
		size_t len = (size_t)(slash - p);
		apfsrw_node *next;
		int err = apfsrw_lookup(cur, p, len, &next);
		if (err == -ENOENT && mkdirs) {
			err = apfsrw_mkdir(cur, p, len, 0755, &next);
			if (!err)
				g.dirs_new++;
		}
		if (err) {
			apfsrw_put(cur);
			return err;
		}
		uint32_t m = node_mode(next);
		apfsrw_put(cur);
		if ((m & M_IFMT) != M_IFDIR) {
			apfsrw_put(next);
			return -ENOTDIR;
		}
		cur = next;
		p = slash + 1;
	}
}

struct names {
	char **v;
	size_t n, cap;
};

static int collect(void *ctx, const char *name, size_t len, uint64_t ino, unsigned dtype)
{
	struct names *ns = ctx;
	(void)ino;
	(void)dtype;
	if (ns->n == ns->cap) {
		ns->cap = ns->cap ? ns->cap * 2 : 32;
		ns->v = realloc(ns->v, ns->cap * sizeof(*ns->v));
		if (!ns->v)
			return 1;
	}
	ns->v[ns->n++] = xstrndup(name, len);
	return 0;
}

static int list_dir(apfsrw_node *dir, struct names *ns)
{
	memset(ns, 0, sizeof(*ns));
	int err = apfsrw_readdir(dir, collect, ns);
	if (!err && ns->n && !ns->v)
		err = -ENOMEM;
	return err;
}

static void free_names(struct names *ns)
{
	for (size_t i = 0; i < ns->n; i++)
		free(ns->v[i]);
	free(ns->v);
}

/* rm -rf dir/name */
static int remove_tree(apfsrw_node *dir, const char *name, size_t len)
{
	apfsrw_node *n;
	int err = apfsrw_lookup(dir, name, len, &n);
	if (err)
		return err == -ENOENT ? 0 : err;
	if ((node_mode(n) & M_IFMT) == M_IFDIR) {
		struct names ns;
		err = list_dir(n, &ns);
		for (size_t i = 0; !err && i < ns.n; i++)
			err = remove_tree(n, ns.v[i], strlen(ns.v[i]));
		free_names(&ns);
		apfsrw_put(n);
		return err ? err : apfsrw_rmdir(dir, name, len);
	}
	apfsrw_put(n);
	return apfsrw_unlink(dir, name, len);
}

static int drop_list(const char *when)
{
	for (size_t i = 0; i < sizeof(DROP) / sizeof(DROP[0]); i++) {
		apfsrw_node *dir;
		const char *leaf;
		size_t len;
		int err = parent_of(DROP[i], false, &dir, &leaf, &len);
		if (err == -ENOENT)
			continue;
		if (err)
			return fail("%s: drop %s: %s", when, DROP[i], strerror(-err));
		apfsrw_node *n;
		bool present = apfsrw_lookup(dir, leaf, len, &n) == 0;
		if (present)
			apfsrw_put(n);
		err = remove_tree(dir, leaf, len);
		apfsrw_put(dir);
		if (err)
			return fail("%s: drop %s: %s", when, DROP[i], strerror(-err));
		if (present) {
			g.dropped++;
			printf("dropped /%s\n", DROP[i]);
		}
	}
	return 0;
}

/* `[ -L p ] || { [ -e p ] && [ ! -d p ]; }` then `rm -f p`, before any extraction */
static int unlink_first(const struct entry *ents, size_t cnt)
{
	for (size_t i = 0; i < cnt; i++) {
		if (!*ents[i].path)
			continue;
		apfsrw_node *dir, *n;
		const char *leaf;
		size_t len;
		int err = parent_of(ents[i].path, false, &dir, &leaf, &len);
		if (err == -ENOENT)
			continue;
		if (err)
			return fail("%s: a parent in the volume is not a directory", ents[i].path);
		err = apfsrw_lookup(dir, leaf, len, &n);
		if (!err) {
			uint32_t m = node_mode(n);
			apfsrw_put(n);
			if ((m & M_IFMT) != M_IFDIR) {
				err = apfsrw_unlink(dir, leaf, len);
				if (err) {
					apfsrw_put(dir);
					return fail("unlink /%s: %s", ents[i].path, strerror(-err));
				}
				g.unlinked++;
			}
		} else if (err != -ENOENT) {
			apfsrw_put(dir);
			return fail("lookup /%s: %s", ents[i].path, strerror(-err));
		}
		apfsrw_put(dir);
	}
	return 0;
}

static int set_mode(apfsrw_node *n, uint32_t mode)
{
	apfsrw_stat st;
	int err = apfsrw_getattr(n, &st);
	if (err || (st.mode & 07777) == mode)
		return err;
	apfsrw_setattr_t a = { .mask = APFSRW_SET_MODE, .mode = mode };
	return apfsrw_setattr(n, &a);
}

static int write_file(apfsrw_node *n, const struct entry *e)
{
	apfsrw_file *f;
	int err = apfsrw_open(n, true, &f);
	if (err)
		return err;
	uint64_t off = 0;
	while (!err && off < e->size) {
		size_t chunk = (size_t)(e->size - off < (1u << 20) ? e->size - off : (1u << 20)), w = 0;
		err = apfsrw_write(f, off, e->data + off, chunk, &w);
		if (!err && w == 0)
			err = -EIO;
		off += w;
	}
	int rerr = apfsrw_release(f);
	return err ? err : rerr;
}

/* GNU tar -x --no-overwrite-dir --touch --no-same-owner, as root, after unlink_first */
static int extract_one(const struct entry *e)
{
	apfsrw_node *dir, *n = NULL;
	const char *leaf;
	size_t len;
	int err;

	if (!*e->path)
		return 0;	/* the volume root: existing directory, metadata kept */
	err = parent_of(e->path, true, &dir, &leaf, &len);
	if (err)
		return fail("extract /%s: parent: %s", e->path, strerror(-err));

	/* tar replaces an existing non-directory (a duplicate member) and keeps directories */
	err = apfsrw_lookup(dir, leaf, len, &n);
	if (!err) {
		uint32_t m = node_mode(n);
		if ((m & M_IFMT) == M_IFDIR) {
			if (e->type == T_DIR) {
				g.dirs_kept++;
				apfsrw_put(n);
				apfsrw_put(dir);
				return 0;
			}
			apfsrw_put(n);
			apfsrw_put(dir);
			return fail("extract /%s: a directory is in the way", e->path);
		}
		apfsrw_put(n);
		n = NULL;
		err = apfsrw_unlink(dir, leaf, len);
		if (err) {
			apfsrw_put(dir);
			return fail("extract /%s: unlink: %s", e->path, strerror(-err));
		}
	} else if (err != -ENOENT) {
		apfsrw_put(dir);
		return fail("extract /%s: lookup: %s", e->path, strerror(-err));
	}

	switch (e->type) {
	case T_DIR:
		err = apfsrw_mkdir(dir, leaf, len, e->mode, &n);
		if (!err)
			err = set_mode(n, e->mode);
		g.dirs_new += !err;
		break;
	case T_REG:
		err = apfsrw_create(dir, leaf, len, e->mode, &n);
		if (!err)
			err = write_file(n, e);
		if (!err)
			err = set_mode(n, e->mode);
		g.files += !err;
		break;
	case T_SYMLINK:
		err = apfsrw_symlink(dir, leaf, len, e->link, &n);
		g.symlinks += !err;
		break;
	case T_HARDLINK: {
		apfsrw_node *sdir, *src;
		const char *sleaf;
		size_t slen;
		err = parent_of(e->link, false, &sdir, &sleaf, &slen);
		if (!err) {
			err = apfsrw_lookup(sdir, sleaf, slen, &src);
			apfsrw_put(sdir);
		}
		if (!err) {
			err = apfsrw_link(src, dir, leaf, len, &n);
			apfsrw_put(src);
		}
		g.hardlinks += !err;
		break;
	}
	}
	if (n)
		apfsrw_put(n);
	apfsrw_put(dir);
	return err ? fail("extract /%s: %s", e->path, strerror(-err)) : 0;
}

/* chown -Rh 0:0: lchown every name in the volume (Linux chown also kills set[ug]id) */
static int chown_node(apfsrw_node *n, const char *path)
{
	apfsrw_stat st;
	int err = apfsrw_getattr(n, &st);
	if (err)
		return fail("stat %s: %s", path, strerror(-err));
	apfsrw_setattr_t a = { .mask = APFSRW_SET_UID | APFSRW_SET_GID };
	if ((st.mode & M_IFMT) != M_IFDIR) {
		uint32_t mode = st.mode & 07777;
		if (mode & M_ISUID)
			mode &= ~(uint32_t)M_ISUID;
		if ((mode & M_ISGID) && (mode & M_IXGRP))
			mode &= ~(uint32_t)M_ISGID;
		if (mode != (st.mode & 07777)) {
			a.mask |= APFSRW_SET_MODE;
			a.mode = mode;
			g.setid_cleared++;
		}
	}
	if (st.uid != 0 || st.gid != 0) {
		printf("chown 0:0 %s (was %u:%u)\n", path, st.uid, st.gid);
		g.chowned++;
	}
	err = apfsrw_setattr(n, &a);
	if (err)
		return fail("chown %s: %s", path, strerror(-err));
	if ((st.mode & M_IFMT) != M_IFDIR)
		return 0;

	struct names ns;
	err = list_dir(n, &ns);
	if (err)
		return fail("readdir %s: %s", path, strerror(-err));
	for (size_t i = 0; !err && i < ns.n; i++) {
		apfsrw_node *c;
		size_t plen = strlen(path) + strlen(ns.v[i]) + 2;
		char *cp = xmalloc(plen);
		snprintf(cp, plen, "%s%s%s", path, path[1] ? "/" : "", ns.v[i]);
		err = apfsrw_lookup(n, ns.v[i], strlen(ns.v[i]), &c);
		if (err) {
			fail("lookup %s: %s", cp, strerror(-err));
		} else {
			err = chown_node(c, cp);
			apfsrw_put(c);
		}
		free(cp);
	}
	free_names(&ns);
	return err;
}

static void df(const char *when)
{
	apfsrw_statfs st;
	if (apfsrw_get_statfs(g.m, &st) == 0)
		printf("=== %s: %" PRIu64 " KiB free of %" PRIu64 " KiB\n", when,
		       st.blocks_free * st.block_size / 1024, st.blocks * st.block_size / 1024);
}

/* The node at path (no symlink is followed) and its attributes. */
static int lookup_path(const char *path, apfsrw_node **out, apfsrw_stat *st)
{
	apfsrw_node *dir;
	const char *leaf;
	size_t len;
	int err = parent_of(path, false, &dir, &leaf, &len);
	if (!err) {
		err = apfsrw_lookup(dir, leaf, len, out);
		apfsrw_put(dir);
	}
	if (!err && (err = apfsrw_getattr(*out, st)) != 0)
		apfsrw_put(*out);
	return err;
}

static int get_file(const char *path, const wchar_t *out)
{
	apfsrw_node *n;
	apfsrw_stat st;
	apfsrw_file *f;
	int err = lookup_path(path, &n, &st);
	if (err)
		return fail("/%s: %s", path, strerror(-err));
	if ((st.mode & M_IFMT) != M_IFREG) {
		apfsrw_put(n);
		return fail("/%s is not a regular file", path);
	}
	err = apfsrw_open(n, false, &f);
	if (err) {
		apfsrw_put(n);
		return fail("open /%s: %s", path, strerror(-err));
	}
	HANDLE h = CreateFileW(out, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
	if (h == INVALID_HANDLE_VALUE) {
		apfsrw_release(f);
		apfsrw_put(n);
		return fail("cannot create %ls (Win32 error %lu)", out, GetLastError());
	}
	unsigned char *buf = xmalloc(1u << 20);
	uint64_t off = 0, size = apfsrw_file_size(f);
	int rc = 0;
	for (;;) {
		size_t got = 0;
		DWORD put = 0;
		err = apfsrw_read(f, off, buf, 1u << 20, &got);
		if (err) {
			rc = fail("read /%s at %" PRIu64 ": %s", path, off, strerror(-err));
			break;
		}
		if (!got)
			break;
		if (!WriteFile(h, buf, (DWORD)got, &put, NULL) || put != got) {
			rc = fail("cannot write %ls (Win32 error %lu)", out, GetLastError());
			break;
		}
		off += got;
	}
	if (!rc && off != size)
		rc = fail("/%s: read %" PRIu64 " of %" PRIu64 " bytes", path, off, size);
	free(buf);
	CloseHandle(h);
	apfsrw_release(f);
	apfsrw_put(n);
	if (rc)
		DeleteFileW(out);
	else
		printf("mode %04o uid %u gid %u size %" PRIu64 "\n", st.mode & 07777, st.uid, st.gid, off);
	return rc;
}

static int put_file(const char *path, const unsigned char *data, uint64_t size, int64_t mode)
{
	static const char suffix[] = ".apfs-inject-new";
	apfsrw_node *dir, *n;
	apfsrw_stat st = { .mode = M_IFREG | 0755 };
	const char *leaf;
	size_t len;
	int err = parent_of(path, false, &dir, &leaf, &len);
	if (err)
		return fail("/%s: parent: %s", path, strerror(-err));
	err = apfsrw_lookup(dir, leaf, len, &n);
	if (!err) {
		err = apfsrw_getattr(n, &st);
		apfsrw_put(n);
		if (!err && (st.mode & M_IFMT) != M_IFREG) {
			apfsrw_put(dir);
			return fail("/%s is not a regular file", path);
		}
	}
	if (err && err != -ENOENT) {
		apfsrw_put(dir);
		return fail("/%s: %s", path, strerror(-err));
	}
	uint32_t want = mode >= 0 ? (uint32_t)mode : st.mode & 07777;
	char *staged = xmalloc(len + sizeof suffix);
	memcpy(staged, leaf, len);
	memcpy(staged + len, suffix, sizeof suffix);
	size_t slen = len + sizeof suffix - 1;
	err = apfsrw_unlink(dir, staged, slen);
	if (err == -ENOENT)
		err = 0;
	if (!err)
		err = apfsrw_create(dir, staged, slen, want, &n);
	if (!err) {
		struct entry e = { .data = data, .size = size };
		apfsrw_setattr_t a = { .mask = APFSRW_SET_UID | APFSRW_SET_GID, .uid = st.uid, .gid = st.gid };
		err = write_file(n, &e);
		if (!err)
			err = apfsrw_setattr(n, &a);
		if (!err)
			err = set_mode(n, want);
		apfsrw_put(n);
	}
	if (!err)
		err = apfsrw_rename(dir, staged, slen, dir, leaf, len, 0);
	free(staged);
	apfsrw_put(dir);
	if (err)
		return fail("replace /%s: %s", path, strerror(-err));
	printf("replaced /%s: mode %04o uid %u gid %u size %" PRIu64 "\n", path, want, st.uid, st.gid, size);
	return 0;
}

static int parse_u64(const wchar_t *s, uint64_t *out)
{
	wchar_t *end;
	errno = 0;
	*out = wcstoull(s, &end, 0);
	return errno || end == s || *end || *s == L'-' ? -1 : 0;
}

static int load(const wchar_t *path, unsigned char **buf, uint64_t *size)
{
	HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
	LARGE_INTEGER sz;
	if (h == INVALID_HANDLE_VALUE || !GetFileSizeEx(h, &sz))
		return fail("cannot open %ls (Win32 error %lu)", path, GetLastError());
	*size = (uint64_t)sz.QuadPart;
	*buf = xmalloc((size_t)*size);
	uint64_t done = 0;
	while (done < *size) {
		DWORD chunk = (DWORD)(*size - done < (1u << 30) ? *size - done : (1u << 30)), got = 0;
		if (!ReadFile(h, *buf + done, chunk, &got, NULL) || !got) {
			CloseHandle(h);
			return fail("cannot read %ls", path);
		}
		done += got;
	}
	CloseHandle(h);
	return 0;
}

/* A volume path argument as normalized ASCII ("/a//b/" -> "a/b"); NULL after an error. */
static char *volume_path(const wchar_t *arg)
{
	int n = WideCharToMultiByte(CP_UTF8, 0, arg, -1, NULL, 0, NULL, NULL);
	if (n <= 1) {
		fail("empty volume path");
		return NULL;
	}
	char *utf8 = xmalloc((size_t)n), *path;
	WideCharToMultiByte(CP_UTF8, 0, arg, -1, utf8, n, NULL, NULL);
	const char *p = utf8;
	while (*p == '/')
		p++;
	path = normalize(p, strlen(p), "volume path");
	free(utf8);
	if (path && !*path) {
		fail("the volume root is not a file");
		free(path);
		return NULL;
	}
	return path;
}

static const char USAGE[] =
	"usage: apfs-inject [--offset N] [--size N] [--volume N] IMAGE STAGE.tar\n"
	"       apfs-inject [--offset N] [--size N] [--volume N] --get PATH IMAGE OUT\n"
	"       apfs-inject [--offset N] [--size N] [--volume N] --put PATH [--mode MODE] IMAGE FILE\n";

int main(void)
{
	int argc, rc = 1;
	wchar_t **argv = CommandLineToArgvW(GetCommandLineW(), &argc);
	uint64_t offset = 0, size = 0, vol = 0, mode = 0;
	const wchar_t *image = NULL, *file = NULL, *get = NULL, *put = NULL;
	bool has_mode = false;
	unsigned char *data;
	uint64_t datasize;
	struct entry *ents = NULL;
	size_t cnt = 0;
	char *path = NULL;

	for (int i = 1; argv && i < argc; i++) {
		uint64_t *dst = !wcscmp(argv[i], L"--offset") ? &offset : !wcscmp(argv[i], L"--size") ? &size
			      : !wcscmp(argv[i], L"--volume") ? &vol : !wcscmp(argv[i], L"--mode") ? &mode : NULL;
		const wchar_t **name = !wcscmp(argv[i], L"--get") ? &get : !wcscmp(argv[i], L"--put") ? &put : NULL;
		if (dst) {
			has_mode |= dst == &mode;
			if (i + 1 >= argc || parse_u64(argv[++i], dst)) {
				fail("bad %ls value", argv[i - 1]);
				return 2;
			}
		} else if (name) {
			if (i + 1 >= argc) {
				fail("%ls needs a path", argv[i]);
				return 2;
			}
			*name = argv[++i];
		} else if (!image) {
			image = argv[i];
		} else if (!file) {
			file = argv[i];
		} else {
			image = NULL;
			break;
		}
	}
	if (!image || !file || vol > 99 || (get && put) || (has_mode && !put) || mode > 07777) {
		fputs(USAGE, stderr);
		return 2;
	}
	setvbuf(stdout, NULL, _IONBF, 0);
	if (get || put) {
		if (!(path = volume_path(get ? get : put)))
			return 2;
		if (put && load(file, &data, &datasize))
			return 1;
	} else {
		if (load(file, &data, &datasize) || tar_parse(data, datasize, &ents, &cnt))
			return 1;
		printf("=== %ls: %zu members\n", file, cnt);
	}

	bool rw = !get;
	apfsrw_set_log(engine_log);
	int err = apfsrw_mount_volume(image, offset, size, (unsigned)vol, rw, NULL, &g.m);
	if (err) {
		fail("mount volume %" PRIu64 " of %ls at offset %" PRIu64 " %s: %s", vol, image, offset,
		     rw ? "read-write" : "read-only", strerror(-err));
		return 1;
	}
	if ((rw && !apfsrw_is_readwrite(g.m)) || apfsrw_root(g.m, &g.root)) {
		fail("volume %" PRIu64 " is not %s", vol, rw ? "writable" : "readable");
		apfsrw_unmount(g.m);
		return 1;
	}
	if (get) {
		rc = get_file(path, file);
		apfsrw_put(g.root);
		err = apfsrw_unmount(g.m);
		return rc || err ? 1 : 0;
	}
	printf("=== mounted volume %" PRIu64 " of %ls (offset %" PRIu64 ") read-write\n", vol, image, offset);
	df("before");

	if (put) {
		rc = put_file(path, data, datasize, has_mode ? (int64_t)mode : -1) ? 1 : 0;
	} else if (drop_list("drop") == 0) {
		df("after drop");
		if (unlink_first(ents, cnt) == 0) {
			size_t i;
			for (i = 0; i < cnt && extract_one(&ents[i]) == 0; i++)
				;
			if (i == cnt && chown_node(g.root, "/") == 0 && drop_list("re-drop") == 0)
				rc = 0;
		}
	}
	apfsrw_put(g.root);
	err = apfsrw_sync(g.m);
	if (err) {
		rc = 1;
		fail("sync: %s", strerror(-err));
	}
	df(put ? "after replacing" : "after injection");
	err = apfsrw_unmount(g.m);
	if (err) {
		rc = 1;
		fail("unmount: %s", strerror(-err));
	}
	if (!put)
		printf("dropped %lu, unlinked %lu, directories %lu new / %lu kept, files %lu, symlinks %lu, hard links %lu; "
		       "chown 0:0 changed %lu, set[ug]id cleared %lu\n",
		       g.dropped, g.unlinked, g.dirs_new, g.dirs_kept, g.files, g.symlinks, g.hardlinks, g.chowned,
		       g.setid_cleared);
	if (rc)
		fail("FAILED: %ls is partially modified; start again from a fresh copy of the stock payload", image);
	else
		printf("%s %ls into %ls\n", put ? "wrote" : "injected", file, image);
	return rc;
}
