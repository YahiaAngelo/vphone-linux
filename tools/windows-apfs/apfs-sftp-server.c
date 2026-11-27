/* SPDX-License-Identifier: GPL-2.0-only */
/* Serve one read-only APFS volume as SFTP v3 on stdin/stdout. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <io.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "apfsrw.h"

enum {
	FXP_INIT = 1, FXP_VERSION, FXP_OPEN, FXP_CLOSE, FXP_READ, FXP_WRITE, FXP_LSTAT,
	FXP_FSTAT, FXP_SETSTAT, FXP_FSETSTAT, FXP_OPENDIR, FXP_READDIR, FXP_REMOVE,
	FXP_MKDIR, FXP_RMDIR, FXP_REALPATH, FXP_STAT, FXP_RENAME, FXP_READLINK, FXP_SYMLINK,
	FXP_STATUS = 101, FXP_HANDLE, FXP_DATA, FXP_NAME, FXP_ATTRS,
	FXP_EXTENDED = 200, FXP_EXTENDED_REPLY,
};
enum { FX_OK, FX_EOF, FX_NO_SUCH_FILE, FX_PERMISSION_DENIED, FX_FAILURE, FX_BAD_MESSAGE,
       FX_OP_UNSUPPORTED = 8 };
enum { ATTR_SIZE = 1, ATTR_UIDGID = 2, ATTR_PERMISSIONS = 4, ATTR_ACMODTIME = 8 };
enum { PFLAG_READ = 1, PFLAG_MUTATION = 0x3e };
/* The Linux mode values also used on the wire; not the Windows CRT subset. */
enum { MODE_TYPE = 0170000, MODE_DIR = 0040000, MODE_REG = 0100000, MODE_LINK = 0120000 };
enum { PACKET_MAX = 256 * 1024, DATA_HEADER = 13, READ_MAX = PACKET_MAX - DATA_HEADER,
       NAME_MAX_BYTES = 255, PATH_MAX_BYTES = 4096, HANDLE_COUNT = 256, DIR_BATCH = 64 };
#define ATTR_EXTENDED UINT32_C(0x80000000)
#define STATVFS "statvfs@openssh.com"
#define LIMITS "limits@openssh.com"

struct bytes {
	const char *data;
	size_t size;
};
struct request {
	struct bytes rest;
	bool bad;
};
struct packet {
	char data[PACKET_MAX];
	size_t size;
};
/* The engine's readdir has no cursor and calls back with its inode lock held.
 * Collect names and inode numbers once; load attributes outside the callback. */
struct directory {
	char *data;
	size_t size, capacity, position;
	int error;
};
struct handle {
	uint64_t token;
	apfsrw_node *node;
	apfsrw_file *file;  /* NULL for directories */
	struct directory directory;
};
struct resolved {
	apfsrw_node *node;
	apfsrw_stat stat;
};
static struct {
	apfsrw_mount *mount;
	struct resolved root;
	uint64_t fsid, next_handle;
	struct handle handles[HANDLE_COUNT];
	struct packet reply;
	char request[PACKET_MAX - 4];
	char link[PATH_MAX_BYTES + 1], pending[PATH_MAX_BYTES], canonical[PATH_MAX_BYTES];
	size_t canonical_size;
} server;

static uint32_t load32(const char *p)
{
	const unsigned char *b = (const unsigned char *)p;
	return (uint32_t)b[0] << 24 | (uint32_t)b[1] << 16 | (uint32_t)b[2] << 8 | b[3];
}

static void store32(char *p, uint32_t n)
{
	unsigned char *b = (unsigned char *)p;
	b[0] = n >> 24;
	b[1] = n >> 16;
	b[2] = n >> 8;
	b[3] = n;
}

static struct bytes take(struct request *r, size_t n)
{
	if (r->bad || n > r->rest.size) {
		r->bad = true;
		return (struct bytes){0};
	}
	struct bytes value = {r->rest.data, n};
	r->rest.data += n;
	r->rest.size -= n;
	return value;
}

static uint32_t get32(struct request *r)
{
	struct bytes b = take(r, 4);
	return b.size ? load32(b.data) : 0;
}

static uint64_t get64(struct request *r)
{
	uint64_t hi = get32(r);
	return hi << 32 | get32(r);
}

static struct bytes get_string(struct request *r)
{
	uint32_t n = get32(r);
	return take(r, n);
}

static bool complete(const struct request *r)
{
	return !r->bad && r->rest.size == 0;
}

static void skip_attrs(struct request *r)
{
	uint32_t flags = get32(r);
	if (flags & ~(ATTR_SIZE | ATTR_UIDGID | ATTR_PERMISSIONS | ATTR_ACMODTIME | ATTR_EXTENDED))
		r->bad = true;
	if (flags & ATTR_SIZE) take(r, 8);
	if (flags & ATTR_UIDGID) take(r, 8);
	if (flags & ATTR_PERMISSIONS) take(r, 4);
	if (flags & ATTR_ACMODTIME) take(r, 8);
	if (flags & ATTR_EXTENDED) {
		uint32_t count = get32(r);
		while (count-- && !r->bad) {
			get_string(r);
			get_string(r);
		}
	}
}

/* All replies are bounded by READ_MAX, PATH_MAX_BYTES or DIR_BATCH. */
static void put32(uint32_t n)
{
	store32(server.reply.data + server.reply.size, n);
	server.reply.size += 4;
}

static void put64(uint64_t n)
{
	put32((uint32_t)(n >> 32));
	put32((uint32_t)n);
}

static void append(const char *text, size_t n)
{
	memcpy(server.reply.data + server.reply.size, text, n);
	server.reply.size += n;
}

static void put_string(const char *text, size_t n)
{
	put32((uint32_t)n);
	append(text, n);
}

#define PUT_LITERAL(s) put_string((s), sizeof(s) - 1)

static void begin(uint8_t type, uint32_t id)
{
	server.reply.data[4] = (char)type;
	server.reply.size = 5;
	put32(id);  /* protocol version, not an ID, in VERSION */
}

static void status(uint32_t id, uint32_t code, const char *message)
{
	begin(FXP_STATUS, id);
	put32(code);
	put_string(message, strlen(message));
	PUT_LITERAL("");  /* language tag */
}

static void report(uint32_t id, int err)
{
	uint32_t code;
	switch (-err) {
	case 0: status(id, FX_OK, "OK"); return;
	case ENOENT: case ENOTDIR: code = FX_NO_SUCH_FILE; break;
	case EACCES: case EPERM: case EROFS: status(id, FX_PERMISSION_DENIED, "Read-only volume"); return;
	case EOPNOTSUPP: code = FX_OP_UNSUPPORTED; break;
	default: code = FX_FAILURE; break;
	}
	status(id, code, strerror(-err));
}

static uint32_t seconds(int64_t ns)
{
	int64_t sec = ns / INT64_C(1000000000);
	return sec < 0 ? 0 : sec > UINT32_MAX ? UINT32_MAX : (uint32_t)sec;
}

static void put_attrs(const apfsrw_stat *st)
{
	put32(ATTR_SIZE | ATTR_UIDGID | ATTR_PERMISSIONS | ATTR_ACMODTIME);
	put64(st->size);
	put32(st->uid);
	put32(st->gid);
	put32(st->mode);
	put32(seconds(st->atime_ns));
	put32(seconds(st->mtime_ns));
}

static char file_type(uint32_t mode)
{
	switch (mode & MODE_TYPE) {
	case 0010000: return 'p';
	case 0020000: return 'c';
	case MODE_DIR: return 'd';
	case 0060000: return 'b';
	case MODE_REG: return '-';
	case MODE_LINK: return 'l';
	case 0140000: return 's';
	default: return '?';
	}
}

static void put_dirent(const char *name, size_t size, const apfsrw_stat *st)
{
	char mode[11] = "----------", prefix[128];
	mode[0] = file_type(st->mode);
	for (unsigned i = 0; i < 9; i++)
		if (st->mode & (0400u >> i))
			mode[1 + i] = "rwx"[i % 3];
	if (st->mode & 04000) mode[3] = st->mode & 0100 ? 's' : 'S';
	if (st->mode & 02000) mode[6] = st->mode & 0010 ? 's' : 'S';
	if (st->mode & 01000) mode[9] = st->mode & 0001 ? 't' : 'T';
	time_t t = seconds(st->mtime_ns);
	struct tm *utc = gmtime(&t);
	char date[32] = "?";
	if (utc)
		strftime(date, sizeof(date), "%Y-%m-%d %H:%M", utc);
	size_t n = (size_t)snprintf(prefix, sizeof(prefix), "%s %3" PRIu32 " %8" PRIu32 " %8" PRIu32
				   " %12" PRIu64 " %s ", mode, st->nlink, st->uid, st->gid, st->size, date);
	put_string(name, size);
	put32((uint32_t)(n + size));
	append(prefix, n);
	append(name, size);
	put_attrs(st);
}

static void put_name(uint32_t id, const char *name, size_t size)
{
	begin(FXP_NAME, id);
	put32(1);
	put_string(name, size);
	put_string(name, size);
	put32(0);
}

static int load_stat(apfsrw_node *node, struct resolved *result)
{
	int err = apfsrw_getattr(node, &result->stat);
	if (err)
		apfsrw_put(node);
	else
		result->node = node;
	return err;
}

/* Resolve only APFS nodes. Absolute targets restart at the image root, and
 * ".." cannot ascend above it. Inspect types before traversing a component
 * (including ".", ".." and a trailing slash). */
static int resolve(struct bytes path, bool follow, bool canonical, struct resolved *result)
{
	if (path.size > PATH_MAX_BYTES)
		return -ENAMETOOLONG;
	if (memchr(path.data, '\0', path.size))
		return -EINVAL;
	struct resolved current = server.root;
	current.node = apfsrw_get(current.node);
	char *absolute = server.canonical;
	absolute[0] = '/';
	size_t length = 1;
	unsigned links = 0;
	int err = 0;
	while (path.size) {
		if ((current.stat.mode & MODE_TYPE) != MODE_DIR) {
			err = -ENOTDIR;
			break;
		}
		const char *name = path.data;
		if (*name == '/') {
			path.data++;
			path.size--;
			continue;
		}
		const char *slash = memchr(name, '/', path.size);
		size_t size = slash ? (size_t)(slash - name) : path.size;
		path.data += size;
		path.size -= size;
		if (size == 1 && name[0] == '.')
			continue;
		apfsrw_node *node;
		struct resolved next;
		if (size == 2 && !memcmp(name, "..", 2)) {
			if (current.stat.ino == server.root.stat.ino)
				continue;
			err = apfsrw_iget(server.mount, current.stat.parent_ino, &node);
			if (canonical) {
				while (absolute[--length] != '/') {}
				if (!length) length = 1;
			}
			if (!err) err = load_stat(node, &next);
			if (err) break;
		} else {
			char stored[NAME_MAX_BYTES + 1];
			err = canonical ? apfsrw_lookup_stored(current.node, name, size, &node, stored, sizeof(stored))
					: apfsrw_lookup(current.node, name, size, &node);
			if (!err) err = load_stat(node, &next);
			if (err) break;
			if ((next.stat.mode & MODE_TYPE) == MODE_LINK && (follow || path.size)) {
				int n = ++links <= 40 ? apfsrw_readlink(next.node, server.link, sizeof(server.link)) : -ELOOP;
				apfsrw_put(next.node);
				if (n <= 0 || (size_t)n > PATH_MAX_BYTES - path.size) {
					err = n < 0 ? n : n == 0 ? -ENOENT : -ENAMETOOLONG;
					break;
				}
				memmove(server.pending + n, path.data, path.size);
				memcpy(server.pending, server.link, (size_t)n);
				path = (struct bytes){server.pending, (size_t)n + path.size};
				if (server.link[0] == '/') {
					apfsrw_put(current.node);
					current = server.root;
					current.node = apfsrw_get(current.node);
					length = 1;
				}
				continue;
			}
			if (canonical) {
				size_t stored_size = strlen(stored);
				if (length > 1 && length < PATH_MAX_BYTES)
					absolute[length++] = '/';
				if (stored_size > PATH_MAX_BYTES - length) {
					apfsrw_put(next.node);
					err = -ENAMETOOLONG;
					break;
				}
				memcpy(absolute + length, stored, stored_size);
				length += stored_size;
			}
		}
		apfsrw_put(current.node);
		current = next;
	}
	if (err) {
		apfsrw_put(current.node);
		return err;
	}
	*result = current;
	server.canonical_size = length;
	return 0;
}

static int collect_name(void *ctx, const char *name, size_t size, uint64_t ino, unsigned type)
{
	(void)type;
	struct directory *d = ctx;
	if (!size || size > NAME_MAX_BYTES || memchr(name, '/', size) || memchr(name, '\0', size))
		return d->error = -EIO;
	size_t record = sizeof(ino) + 1 + size;
	if (record > SIZE_MAX - d->size)
		return d->error = -ENOMEM;
	if (d->size + record > d->capacity) {
		size_t capacity = d->capacity ? d->capacity * 2 : 4096;
		if (capacity < d->size + record) capacity = d->size + record;
		char *p = realloc(d->data, capacity);
		if (!p) return d->error = -ENOMEM;
		d->data = p;
		d->capacity = capacity;
	}
	char *p = d->data + d->size;
	memcpy(p, &ino, sizeof(ino));
	p[sizeof(ino)] = (char)size;
	memcpy(p + sizeof(ino) + 1, name, size);
	d->size += record;
	return 0;
}

static struct handle *get_handle(struct request *r)
{
	struct bytes wire = get_string(r);
	if (wire.size != 8)
		return NULL;
	uint64_t token = (uint64_t)load32(wire.data) << 32 | load32(wire.data + 4);
	struct handle *h = &server.handles[token % HANDLE_COUNT];
	return h->node && h->token == token ? h : NULL;
}

static int close_handle(struct handle *h)
{
	int err = apfsrw_release(h->file);
	apfsrw_put(h->node);
	free(h->directory.data);
	*h = (struct handle){0};
	return err;
}

static void open_handle(uint32_t id, struct resolved *r, bool directory)
{
	size_t slot = 0;
	while (slot < HANDLE_COUNT && server.handles[slot].node) slot++;
	if (slot == HANDLE_COUNT) {
		report(id, -EMFILE);
		return;
	}
	struct handle *h = &server.handles[slot];
	int err;
	if (directory) {
		err = apfsrw_readdir(r->node, collect_name, &h->directory);
		if (!err) err = h->directory.error;
	} else {
		err = (r->stat.mode & MODE_TYPE) == MODE_REG ? apfsrw_open(r->node, false, &h->file) : -EINVAL;
	}
	if (err) {
		free(h->directory.data);
		*h = (struct handle){0};
		report(id, err);
		return;
	}
	h->node = r->node;
	r->node = NULL;
	h->token = ++server.next_handle * HANDLE_COUNT + slot;
	begin(FXP_HANDLE, id);
	put32(8);
	put64(h->token);
}

static void read_directory(uint32_t id, struct directory *d)
{
	size_t pos = d->position;
	if (pos == d->size) {
		status(id, FX_EOF, "End of directory");
		return;
	}
	begin(FXP_NAME, id);
	put32(0);  /* count, filled after serializing the batch */
	uint32_t count = 0;
	while (count < DIR_BATCH && pos < d->size) {
		uint64_t ino;
		memcpy(&ino, d->data + pos, sizeof(ino));
		pos += sizeof(ino);
		size_t size = (unsigned char)d->data[pos++];
		apfsrw_node *node;
		struct resolved r;
		int err = apfsrw_iget(server.mount, ino, &node);
		if (!err) err = load_stat(node, &r);
		if (err) {
			report(id, err);
			return;
		}
		apfsrw_put(r.node);
		put_dirent(d->data + pos, size, &r.stat);
		pos += size;
		count++;
	}
	store32(server.reply.data + 9, count);
	d->position = pos;
}

static void read_file(uint32_t id, apfsrw_file *file, uint64_t offset, uint32_t length)
{
	size_t size = 0;
	if (length > READ_MAX) length = READ_MAX;
	int err = length ? apfsrw_read(file, offset, server.reply.data + DATA_HEADER, length, &size) : 0;
	if (err) {
		report(id, err);
	} else if (length && !size) {
		status(id, FX_EOF, "End of file");
	} else {
		begin(FXP_DATA, id);
		put32((uint32_t)size);
		server.reply.size += size;
	}
}

static void statvfs_reply(uint32_t id)
{
	apfsrw_statfs fs;
	int err = apfsrw_get_statfs(server.mount, &fs);
	if (err) {
		report(id, err);
		return;
	}
	begin(FXP_EXTENDED_REPLY, id);
	put64(fs.block_size);
	put64(fs.block_size);  /* fragment size */
	put64(fs.blocks);
	put64(fs.blocks_free);
	put64(fs.blocks_avail);
	put64(fs.files);
	put64(fs.files_free);
	put64(fs.files_free);  /* available inodes */
	put64(server.fsid);
	put64(1);  /* SSH_FXE_STATVFS_ST_RDONLY */
	put64(NAME_MAX_BYTES);
}

static void path_request(uint32_t id, uint8_t type, struct bytes path)
{
	struct resolved r;
	int err = resolve(path, type != FXP_LSTAT && type != FXP_READLINK, type == FXP_REALPATH, &r);
	if (err) {
		report(id, err);
		return;
	}
	switch (type) {
	case FXP_OPEN: case FXP_OPENDIR:
		open_handle(id, &r, type == FXP_OPENDIR);
		break;
	case FXP_REALPATH:
		put_name(id, server.canonical, server.canonical_size);
		break;
	case FXP_READLINK: {
		int n = apfsrw_readlink(r.node, server.link, sizeof(server.link));
		if (n < 0 || n > PATH_MAX_BYTES)
			report(id, n < 0 ? n : -ENAMETOOLONG);
		else
			put_name(id, server.link, (size_t)n);
		break;
	}
	case FXP_EXTENDED:
		statvfs_reply(id);
		break;
	default:
		begin(FXP_ATTRS, id);
		put_attrs(&r.stat);
		break;
	}
	if (r.node) apfsrw_put(r.node);
}

static bool equal(struct bytes b, const char *literal)
{
	return b.size == strlen(literal) && !memcmp(b.data, literal, b.size);
}

static void dispatch(uint8_t type, uint32_t id, struct request *req)
{
	switch (type) {
	case FXP_OPEN: case FXP_OPENDIR: case FXP_LSTAT: case FXP_STAT: case FXP_REALPATH: case FXP_READLINK: {
		struct bytes path = get_string(req);
		if (type == FXP_OPEN) {
			uint32_t flags = get32(req);
			if (!req->bad && (flags & PFLAG_MUTATION)) {
				report(id, -EROFS);
				return;
			}
			skip_attrs(req);
			if (flags != PFLAG_READ) req->bad = true;
		}
		if (!complete(req)) break;
		path_request(id, type, path);
		return;
	}
	case FXP_CLOSE: case FXP_FSTAT: case FXP_READ: case FXP_READDIR: {
		struct handle *h = get_handle(req);
		uint64_t offset = 0;
		uint32_t length = 0;
		if (type == FXP_READ) {
			offset = get64(req);
			length = get32(req);
		}
		if (!complete(req)) break;
		if (!h || (type == FXP_READ && !h->file) || (type == FXP_READDIR && h->file)) {
			status(id, FX_FAILURE, "Invalid handle");
		} else if (type == FXP_CLOSE) {
			report(id, close_handle(h));
		} else if (type == FXP_READ) {
			read_file(id, h->file, offset, length);
		} else if (type == FXP_READDIR) {
			read_directory(id, &h->directory);
		} else {
			apfsrw_stat st;
			int err = apfsrw_getattr(h->node, &st);
			if (err) {
				report(id, err);
			} else {
				begin(FXP_ATTRS, id);
				put_attrs(&st);
			}
		}
		return;
	}
	case FXP_EXTENDED: {
		struct bytes extension = get_string(req);
		if (req->bad) break;
		if (equal(extension, STATVFS)) {
			struct bytes path = get_string(req);
			if (!complete(req)) break;
			path_request(id, FXP_EXTENDED, path);
		} else if (equal(extension, LIMITS)) {
			if (!complete(req)) break;
			begin(FXP_EXTENDED_REPLY, id);
			put64(PACKET_MAX);
			put64(READ_MAX);
			put64(0);  /* no writes */
			put64(HANDLE_COUNT);
		} else {
			status(id, FX_OP_UNSUPPORTED, "Unsupported extension");
		}
		return;
	}
	case FXP_WRITE: case FXP_SETSTAT: case FXP_FSETSTAT: case FXP_REMOVE: case FXP_MKDIR:
	case FXP_RMDIR: case FXP_RENAME: case FXP_SYMLINK:
		report(id, -EROFS);
		return;
	default:
		status(id, FX_OP_UNSUPPORTED, "Unsupported request");
		return;
	}
	status(id, FX_BAD_MESSAGE, "Malformed request");
}

static int serve(void)
{
	bool initialized = false;
	for (;;) {
		char header[4];
		size_t got = fread(header, 1, sizeof(header), stdin);
		if (!got && feof(stdin)) return 0;
		if (got != sizeof(header)) break;
		uint32_t length = load32(header);
		if (length < 5 || length > sizeof(server.request) ||
		    fread(server.request, 1, length, stdin) != length)
			break;
		uint8_t type = (uint8_t)server.request[0];
		uint32_t id = load32(server.request + 1);
		if (!initialized) {
			if (type != FXP_INIT || id < 3) break;
			begin(FXP_VERSION, 3);
			PUT_LITERAL(STATVFS);
			PUT_LITERAL("2");
			PUT_LITERAL(LIMITS);
			PUT_LITERAL("1");
			initialized = true;
		} else {
			struct request req = {{server.request + 5, length - 5}, false};
			dispatch(type, id, &req);
		}
		store32(server.reply.data, (uint32_t)server.reply.size - 4);
		if (fwrite(server.reply.data, 1, server.reply.size, stdout) != server.reply.size || fflush(stdout)) {
			fputs("apfs-sftp-server: could not send reply\n", stderr);
			return 1;
		}
	}
	fputs("apfs-sftp-server: invalid or truncated SFTP stream (requires v3)\n", stderr);
	return 1;
}

static void engine_log(int level, const char *message)
{
	(void)level;
	fputs(message, stderr);
}

static bool number(const wchar_t *s, uint64_t *out)
{
	if (*s < L'0' || *s > L'9') return false;
	errno = 0;
	wchar_t *end;
	*out = wcstoull(s, &end, 0);
	return !errno && !*end;
}

/* Read nx_uuid from the container superblock (APFS on-disk format, byte 0x48).
 * Keep the image pinned against writers for the lifetime of the read-only
 * engine mount, including between reading the UUID and mounting. */
static bool image_info(HANDLE image, uint64_t offset, uint64_t *size, unsigned volume)
{
	unsigned char header[0x58];
	LARGE_INTEGER file_size;
	if (!GetFileSizeEx(image, &file_size) || offset > (uint64_t)file_size.QuadPart)
		return false;
	uint64_t remaining = (uint64_t)file_size.QuadPart - offset;
	if (!*size) *size = remaining;
	if (*size > remaining || *size < sizeof(header)) return false;
	LARGE_INTEGER start = {.QuadPart = (LONGLONG)offset};
	DWORD got;
	if (!SetFilePointerEx(image, start, NULL, FILE_BEGIN) ||
	    !ReadFile(image, header, sizeof(header), &got, NULL) || got != sizeof(header) ||
	    memcmp(header + 0x20, "NXSB", 4))
		return false;
	uint64_t hash = UINT64_C(14695981039346656037);  /* FNV-1a, UUID + volume index */
	for (size_t i = 0x48; i < sizeof(header); i++)
		hash = (hash ^ header[i]) * UINT64_C(1099511628211);
	server.fsid = (hash ^ volume) * UINT64_C(1099511628211);
	return true;
}

static int run(int argc, wchar_t **argv)
{
	const wchar_t *image = NULL;
	uint64_t offset = 0, size = 0, volume = 0;
	bool options = true;
	for (int i = 1; i < argc; i++) {
		const wchar_t *arg = argv[i];
		if (options && !wcscmp(arg, L"--")) {
			options = false;
		} else if (options && arg[0] == L'-') {
			uint64_t *out = !wcscmp(arg, L"--offset") ? &offset : !wcscmp(arg, L"--size") ? &size
					 : !wcscmp(arg, L"--volume") ? &volume : NULL;
			if (!out || ++i == argc || !number(argv[i], out)) goto usage;
		} else {
			if (image) goto usage;
			image = arg;
		}
	}
	if (!image || volume > UINT_MAX) goto usage;
	if (_setmode(_fileno(stdin), _O_BINARY) == -1 || _setmode(_fileno(stdout), _O_BINARY) == -1) {
		perror("apfs-sftp-server: binary stdio");
		return 1;
	}
	HANDLE pin = CreateFileW(image, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
	if (pin == INVALID_HANDLE_VALUE) {
		fprintf(stderr, "apfs-sftp-server: cannot open %ls read-only (Win32 error %lu)\n", image, GetLastError());
		return 1;
	}
	int rc = 1;
	if (!image_info(pin, offset, &size, (unsigned)volume)) {
		fprintf(stderr, "apfs-sftp-server: no APFS container header in %ls at offset %" PRIu64 " within the requested size\n",
			image, offset);
	} else {
		apfsrw_set_log(engine_log);
		int err = apfsrw_mount_volume(image, offset, size, (unsigned)volume, false, NULL, &server.mount);
		apfsrw_node *root;
		if (!err) err = apfsrw_root(server.mount, &root);
		if (!err) err = load_stat(root, &server.root);
		if (err) {
			fprintf(stderr, "apfs-sftp-server: cannot mount volume %" PRIu64 " of %ls: error %d\n", volume, image, -err);
		} else {
			rc = serve();
			for (size_t i = 0; i < HANDLE_COUNT; i++)
				if (server.handles[i].node) close_handle(&server.handles[i]);
			apfsrw_put(server.root.node);
		}
		apfsrw_unmount(server.mount);
	}
	CloseHandle(pin);
	return rc;
usage:
	fputs("usage: apfs-sftp-server [--offset N] [--size N] [--volume N] IMAGE\n", stderr);
	return 2;
}

int main(void)
{
	int argc;
	wchar_t **argv = CommandLineToArgvW(GetCommandLineW(), &argc);
	if (!argv) return 1;
	int rc = run(argc, argv);
	LocalFree(argv);
	return rc;
}
