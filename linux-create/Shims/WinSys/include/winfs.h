// Handle-anchored Windows filesystem primitives: the native counterpart of the
// openat(O_NOFOLLOW) walk in VPhoneConfinedDirectory. Nothing here goes by an
// absolute path except winfs_open_root; every other open names exactly one
// validated UTF-16 component relative to a directory handle the caller holds
// (NtCreateFile with OBJECT_ATTRIBUTES.RootDirectory), and never follows a
// reparse point (symbolic link, junction, mount point, or any other tag).
//
// Contract shared by every function:
// - The return value is a Win32 error code: ERROR_SUCCESS (0) or the failure.
//   GetLastError() is not part of the contract.
// - Returned handles are ordinary kernel file handles. Close them with
//   CloseHandle; there is no wrapper. On failure *out_handle is
//   INVALID_HANDLE_VALUE and nothing is left open.
// - Strings are NUL-terminated UTF-16 (WCHAR). Names are compared and stored as
//   exact code units: no NFC/NFD or case folding is applied by this layer, and
//   unpaired surrogates are refused so every accepted name round-trips through
//   UTF-8.
// - No security descriptor is ever supplied: new entries inherit the parent's
//   ACL. No POSIX owner/mode values are invented.
// - Every handle is opened with FILE_SHARE_READ | FILE_SHARE_WRITE |
//   FILE_SHARE_DELETE (POSIX-like: holding a handle never blocks other users,
//   and a renamed entry stays reachable through the handle) and synchronous
//   non-alertable I/O, so ReadFile/WriteFile without OVERLAPPED work.
//
// Error codes this layer chooses itself (all others come from the kernel via
// RtlNtStatusToDosError; the target links ntdll):
//   ERROR_INVALID_PARAMETER         NULL argument or unknown mode.
//   ERROR_INVALID_HANDLE            directory is NULL or INVALID_HANDLE_VALUE.
//   ERROR_INVALID_NAME              path/component refused (see winfs_open_at),
//                                   or an existing entry was reached through a
//                                   short (8.3) alias instead of its own name.
//   ERROR_FILENAME_EXCED_RANGE      component over 255 UTF-16 units, or path
//                                   over the 32767-unit NT limit.
//   ERROR_REPARSE_POINT_ENCOUNTERED the entry is a reparse point of any tag;
//                                   the handle is closed, nothing is followed.
//   ERROR_DIRECTORY                 a directory was required, the entry is not.
//   ERROR_DIRECTORY_NOT_SUPPORTED   a regular file was required, the entry is
//                                   a directory.
//   ERROR_ALREADY_EXISTS            exclusive creation found any existing
//                                   entry, including a link or junction.
//   ERROR_FILE_NOT_FOUND            the component does not exist.
#ifndef VPHONE_WINFS_H
#define VPHONE_WINFS_H

#if defined(_WIN32)
#include <stddef.h>
#include <windows.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum winfs_kind {
    WINFS_KIND_REGULAR = 1,
    WINFS_KIND_DIRECTORY = 2,
    // FILE_ATTRIBUTE_REPARSE_POINT is set; takes precedence over the
    // directory bit. reparse_tag names the tag.
    WINFS_KIND_REPARSE_POINT = 3,
} winfs_kind;

// Identity and size of one open handle, from GetFileInformationByHandleEx
// (FileIdInfo, FileStandardInfo, FileAttributeTagInfo). The three queries are
// separate kernel calls: identity is exact, size/link count are a snapshot.
// Two handles name the same file iff volume_serial and file_id are equal.
typedef struct winfs_info {
    ULONGLONG volume_serial;   // FILE_ID_INFO.VolumeSerialNumber, full 64 bits
    BYTE file_id[16];          // FILE_ID_INFO.FileId (FILE_ID_128), verbatim
    ULONGLONG size;            // FILE_STANDARD_INFO.EndOfFile
    ULONGLONG allocation_size; // FILE_STANDARD_INFO.AllocationSize
    DWORD link_count;          // FILE_STANDARD_INFO.NumberOfLinks
    DWORD attributes;          // FILE_ATTRIBUTE_TAG_INFO.FileAttributes
    DWORD reparse_tag;         // IO_REPARSE_TAG_*; 0 unless a reparse point
    BOOL delete_pending;       // FILE_STANDARD_INFO.DeletePending
    winfs_kind kind;
} winfs_info;

typedef enum winfs_open_mode {
    // Existing directory. Access: FILE_LIST_DIRECTORY | FILE_TRAVERSE |
    // FILE_READ_ATTRIBUTES | SYNCHRONIZE. Usable as the directory of a
    // further winfs_open_at.
    WINFS_OPEN_DIRECTORY = 1,
    // Existing regular file, GENERIC_READ.
    WINFS_OPEN_FILE_READ = 2,
    // Existing regular file, GENERIC_READ | GENERIC_WRITE. Never creates and
    // never truncates; the caller sets the end of file itself.
    WINFS_OPEN_FILE_READ_WRITE = 3,
    // New directory (FILE_CREATE): fails with ERROR_ALREADY_EXISTS when any
    // entry of that name exists. Same access as WINFS_OPEN_DIRECTORY plus DELETE.
    WINFS_CREATE_DIRECTORY = 4,
    // New empty regular file (FILE_CREATE), GENERIC_READ | GENERIC_WRITE,
    // DELETE; FILE_ATTRIBUTE_NORMAL; ERROR_ALREADY_EXISTS when any entry exists.
    WINFS_CREATE_FILE = 5,
    // Existing directory with DELETE access for winfs_publish_at.
    WINFS_OPEN_DIRECTORY_FOR_RENAME = 6,
    // Existing entry of any kind, reparse points included (the reparse point
    // itself; nothing is followed). Access: FILE_READ_ATTRIBUTES | SYNCHRONIZE.
    // The lstat(2) counterpart: query it with winfs_query_info.
    WINFS_OPEN_ENTRY = 7,
    // WINFS_OPEN_ENTRY plus DELETE and FILE_WRITE_ATTRIBUTES, for
    // winfs_delete, winfs_replace_at and winfs_publish_at on an entry of any
    // kind (a reparse point is renamed or deleted as itself).
    WINFS_OPEN_ENTRY_FOR_DELETE = 8,
    // WINFS_OPEN_ENTRY plus FILE_WRITE_ATTRIBUTES only: changes attributes
    // without the DELETE access that conflicts with handles opened without
    // FILE_SHARE_DELETE (for example a Python lock file).
    WINFS_OPEN_ENTRY_FOR_ATTRIBUTES = 9,
} winfs_open_mode;

// Open an absolute directory as a confinement root.
//
// path: "X:\dir\..." or "\\server\share\dir\..."; '/' is accepted as a
// separator, one trailing separator is allowed, "X:\" and "\\server\share"
// name the roots themselves. Refused with ERROR_INVALID_NAME: relative and
// drive-relative paths ("dir", "\dir", "X:dir"), "\\?\" and "\\.\" device
// forms, empty components ("a\\b"), and any component winfs_open_at would
// refuse (".", "..", ':' streams, trailing '.' or ' ', DOS device names, ...).
// The path is opened as "\??\X:\..." / "\??\UNC\server\share\..." so Win32
// name rewriting never applies and MAX_PATH does not.
//
// Like O_NOFOLLOW, only the final component is checked: a reparse point there
// fails with ERROR_REPARSE_POINT_ENCOUNTERED, while reparse points and short
// names in earlier components are resolved by the system. The result must be
// a directory (ERROR_DIRECTORY otherwise). Access as WINFS_OPEN_DIRECTORY.
// out_info may be NULL; it otherwise receives the opened directory's info.
DWORD winfs_open_root(const WCHAR *path, HANDLE *out_handle, winfs_info *out_info);

// Open or create one entry directly inside `directory`.
//
// name is a single component, compared as exact UTF-16 code units. Refused
// before any system call with ERROR_INVALID_NAME:
//   - empty, or containing NUL or U+0001..U+001F;
//   - containing '\' '/' (no traversal), ':' (no alternate data streams or
//     "::$INDEX_ALLOCATION" aliases), or '*' '?' '"' '<' '>' '|';
//   - "." and "..", and any name ending in '.' or ' ' (Win32 strips those, so
//     such an entry would alias another name);
//   - DOS device names CON PRN AUX NUL COM0-9 LPT0-9 (and superscript-digit
//     forms) CONIN$ CONOUT$, with or without an extension, any case;
//   - unpaired UTF-16 surrogates.
// Over 255 code units: ERROR_FILENAME_EXCED_RANGE.
//
// The open uses FILE_OPEN_REPARSE_POINT and the mode's directory/non-directory
// option, so the kernel enforces the type atomically and never follows a
// reparse point. For the OPEN modes an existing reparse point fails with
// ERROR_REPARSE_POINT_ENCOUNTERED (also when its directory bit mismatches the
// mode), and the opened entry's normalized name must equal `name` ignoring
// case; reaching it through an 8.3 short name fails with ERROR_INVALID_NAME.
// If normalized-name information cannot be read, the open fails.
//
// The ENTRY modes pass no directory/non-directory option and never check the
// kind: they open whatever is there, a reparse point as itself (never its
// target), with the same short-name check. Read the kind from out_info.
//
// The CREATE modes never open an existing entry of any kind. If the new entry
// was created but its info query then fails, the empty entry remains (this
// layer deletes nothing) and the error is returned; winfs_open_root on the
// same volume already ran the same query, so this does not happen on a volume
// whose root opened.
//
// Volume: an entry inside `directory` that is not a reparse point is on the
// same volume; compare volume_serial when that must be asserted explicitly.
// out_info may be NULL.
DWORD winfs_open_at(HANDLE directory, const WCHAR *name, winfs_open_mode mode,
                    HANDLE *out_handle, winfs_info *out_info);

// Check a single NUL-terminated UTF-16 name using the winfs_open_at rules.
DWORD winfs_validate_name(const WCHAR *name);

// Publish an open staging entry in the held destination directory by an
// atomic, same-volume rename, without replacing an existing destination.
// `source` must be opened with DELETE access via a CREATE mode,
// WINFS_OPEN_DIRECTORY_FOR_RENAME or WINFS_OPEN_ENTRY_FOR_DELETE. Close open
// children before publishing a directory. `name` follows the same component
// rules as winfs_open_at.
// This only publishes the name; it does not flush data.
DWORD winfs_publish_at(HANDLE source, HANDLE directory, const WCHAR *name);

// winfs_publish_at, except that an existing destination entry that is not a
// directory (a regular file or a reparse point of any tag) is replaced
// atomically, as rename(2) does: the entry is replaced, never written through.
// An existing directory destination fails (ERROR_ACCESS_DENIED from the
// kernel). Same handle and name rules as winfs_publish_at.
DWORD winfs_replace_at(HANDLE source, HANDLE directory, const WCHAR *name);

// linkat(2): a new hard link `name` in the held directory for the regular
// file behind `source` (opened with WINFS_OPEN_ENTRY_FOR_DELETE or a CREATE
// mode), never replacing an existing entry (ERROR_ALREADY_EXISTS). Same name
// rules as winfs_open_at; both must be on one volume.
DWORD winfs_link_at(HANDLE source, HANDLE directory, const WCHAR *name);

// Delete the entry behind `handle`, which must have DELETE access (a CREATE
// mode, WINFS_OPEN_DIRECTORY_FOR_RENAME or WINFS_OPEN_ENTRY_FOR_DELETE). A
// reparse point is deleted as itself. A directory must be empty
// (ERROR_DIR_NOT_EMPTY). POSIX semantics are used where the file system
// supports them (the name is gone when this returns, and a read-only
// attribute does not prevent the delete); elsewhere the name is removed when
// the last handle closes and a read-only entry fails with
// ERROR_ACCESS_DENIED. The handle stays open; close it with CloseHandle.
DWORD winfs_delete(HANDLE handle);

// Smallest `units` winfs_read_directory accepts: one kernel batch of names.
#define WINFS_DIRECTORY_BATCH_UNITS 32768

// Read the next batch of entry names of a directory opened with
// WINFS_OPEN_DIRECTORY (or another directory mode). `restart` starts over
// from the first entry. On ERROR_SUCCESS, `buffer` holds one or more names,
// each NUL-terminated, back to back, and *out_units counts every unit written
// including the NULs. "." and ".." are never returned. When the listing is
// exhausted the result is ERROR_NO_MORE_FILES and *out_units is 0. `units`
// below WINFS_DIRECTORY_BATCH_UNITS fails with ERROR_INSUFFICIENT_BUFFER.
// Names are returned exactly as stored; validate them with
// winfs_validate_name before opening.
DWORD winfs_read_directory(HANDLE directory, BOOL restart, WCHAR *buffer, DWORD units, DWORD *out_units);

// Identity, size, link count, attributes, reparse tag, and kind of any handle
// with FILE_READ_ATTRIBUTES access (every handle returned above has it).
// File systems without FileIdInfo (128-bit IDs) fail with their error; no
// 32-bit serial or 64-bit index is substituted.
DWORD winfs_query_info(HANDLE handle, winfs_info *out_info);

#ifdef __cplusplus
}
#endif

#endif // _WIN32
#endif // VPHONE_WINFS_H
