#include <stdio.h>
#include <string.h>
#include <wchar.h>

#include "winfs.h"

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "winfs probe line %d: %s\n", __LINE__, #condition); \
        return 1; \
    } \
} while (0)

static int same_file(const winfs_info *a, const winfs_info *b)
{
    return a->volume_serial == b->volume_serial &&
           memcmp(a->file_id, b->file_id, sizeof(a->file_id)) == 0;
}

/* The caller supplies a disposable root with a junction named `escape` and
 * two hard links named `linked` and `alias`. No privileges are needed. */
int wmain(int argc, WCHAR **argv)
{
    CHECK(argc == 2 && wcslen(argv[1]) < MAX_PATH - 20);

    HANDLE root, directory, file, second, rejected;
    winfs_info root_info, original, reopened, linked, alias;
    CHECK(winfs_open_root(argv[1], &root, &root_info) == ERROR_SUCCESS);
    CHECK(root_info.kind == WINFS_KIND_DIRECTORY);

    CHECK(winfs_open_at(root, L"linked", WINFS_OPEN_FILE_READ, &file, &linked) == ERROR_SUCCESS);
    CHECK(winfs_open_at(root, L"alias", WINFS_OPEN_FILE_READ, &second, &alias) == ERROR_SUCCESS);
    CHECK(same_file(&linked, &alias) && linked.link_count == 2 && alias.link_count == 2);
    CloseHandle(second);
    CloseHandle(file);

    const WCHAR *const unsafe[] = { L"..", L"a\\b", L"a/../b", L"linked:stream", L"NUL.txt", L"linked. " };
    for (size_t i = 0; i < sizeof(unsafe) / sizeof(unsafe[0]); ++i) {
        CHECK(winfs_open_at(root, unsafe[i], WINFS_CREATE_FILE, &rejected, NULL) == ERROR_INVALID_NAME);
        CHECK(rejected == INVALID_HANDLE_VALUE);
    }
    CHECK(winfs_open_at(root, L"escape", WINFS_OPEN_DIRECTORY, &rejected, NULL) == ERROR_REPARSE_POINT_ENCOUNTERED);
    CHECK(rejected == INVALID_HANDLE_VALUE);
    WCHAR junction[MAX_PATH];
    CHECK(swprintf(junction, MAX_PATH, L"%ls\\escape", argv[1]) > 0);
    CHECK(winfs_open_root(junction, &rejected, NULL) == ERROR_REPARSE_POINT_ENCOUNTERED);
    CHECK(rejected == INVALID_HANDLE_VALUE);

    const WCHAR *name = L"\u03bb-dir";
    const WCHAR *payload = L"\u03bb.bin";
    CHECK(winfs_open_at(root, name, WINFS_CREATE_DIRECTORY, &directory, NULL) == ERROR_SUCCESS);
    CHECK(winfs_open_at(directory, payload, WINFS_CREATE_FILE, &file, NULL) == ERROR_SUCCESS);
    DWORD count = 0;
    CHECK(WriteFile(file, "fixture", 7, &count, NULL) && count == 7);
    CHECK(winfs_query_info(file, &original) == ERROR_SUCCESS);
    CHECK(original.kind == WINFS_KIND_REGULAR && original.size == 7 && original.link_count == 1);
    CHECK(original.volume_serial == root_info.volume_serial);
    CloseHandle(file);

    CHECK(winfs_open_at(directory, payload, WINFS_CREATE_FILE, &rejected, NULL) == ERROR_ALREADY_EXISTS);
    CHECK(rejected == INVALID_HANDLE_VALUE);

    WCHAR before[MAX_PATH], after[MAX_PATH];
    CHECK(swprintf(before, MAX_PATH, L"%ls\\%ls", argv[1], name) > 0);
    CHECK(swprintf(after, MAX_PATH, L"%ls\\moved", argv[1]) > 0);
    CHECK(MoveFileExW(before, after, 0));
    CHECK(winfs_open_at(root, name, WINFS_CREATE_DIRECTORY, &second, NULL) == ERROR_SUCCESS);
    CHECK(winfs_open_at(second, payload, WINFS_OPEN_FILE_READ, &rejected, NULL) == ERROR_FILE_NOT_FOUND);
    CloseHandle(second);

    /* A different directory now occupies the original path. Only the held
     * handle should let the reopen find the original file. */
    CHECK(winfs_open_at(directory, payload, WINFS_OPEN_FILE_READ, &file, &reopened) == ERROR_SUCCESS);
    CHECK(same_file(&original, &reopened) && reopened.size == 7);
    char bytes[7];
    CHECK(ReadFile(file, bytes, sizeof(bytes), &count, NULL) && count == sizeof(bytes));
    CHECK(memcmp(bytes, "fixture", sizeof(bytes)) == 0);

    CloseHandle(file);

    winfs_info staged, published;
    CHECK(winfs_open_at(root, L"staged", WINFS_CREATE_FILE, &file, &staged) == ERROR_SUCCESS);
    CHECK(WriteFile(file, "publish", 7, &count, NULL) && count == 7);
    CHECK(winfs_publish_at(file, directory, L"bad:stream") == ERROR_INVALID_NAME);
    CHECK(winfs_publish_at(file, directory, payload) == ERROR_ALREADY_EXISTS);
    CHECK(winfs_publish_at(file, directory, L"published") == ERROR_SUCCESS);
    CloseHandle(file);
    CHECK(winfs_open_at(root, L"staged", WINFS_OPEN_FILE_READ, &rejected, NULL) == ERROR_FILE_NOT_FOUND);
    CHECK(winfs_open_at(directory, L"published", WINFS_OPEN_FILE_READ, &file, &published) == ERROR_SUCCESS);
    CHECK(same_file(&staged, &published) && published.size == 7);
    CHECK(ReadFile(file, bytes, sizeof(bytes), &count, NULL) && count == sizeof(bytes));
    CHECK(memcmp(bytes, "publish", sizeof(bytes)) == 0);
    CloseHandle(file);
    CHECK(winfs_open_at(directory, payload, WINFS_OPEN_FILE_READ, &file, &reopened) == ERROR_SUCCESS);
    CHECK(same_file(&original, &reopened) && reopened.size == 7);
    CloseHandle(file);
    CloseHandle(directory);
    CHECK(winfs_open_at(root, L"moved", WINFS_OPEN_DIRECTORY_FOR_RENAME, &directory, NULL) == ERROR_SUCCESS);
    CHECK(winfs_publish_at(directory, root, L"renamed") == ERROR_SUCCESS);
    CloseHandle(directory);
    CHECK(winfs_open_at(root, L"moved", WINFS_OPEN_DIRECTORY, &rejected, NULL) == ERROR_FILE_NOT_FOUND);
    CHECK(winfs_open_at(root, L"renamed", WINFS_OPEN_DIRECTORY, &directory, NULL) == ERROR_SUCCESS);
    CHECK(winfs_open_at(directory, L"published", WINFS_OPEN_FILE_READ, &file, &reopened) == ERROR_SUCCESS);
    CHECK(same_file(&published, &reopened));
    CloseHandle(file);

    /* Replacing publish: an existing file is replaced, a directory is not. */
    winfs_info replacement, entry;
    CHECK(winfs_open_at(directory, L"replacement", WINFS_CREATE_FILE, &file, &replacement) == ERROR_SUCCESS);
    CHECK(WriteFile(file, "replace", 7, &count, NULL) && count == 7);
    CHECK(winfs_open_at(directory, L"sub", WINFS_CREATE_DIRECTORY, &second, NULL) == ERROR_SUCCESS);
    CloseHandle(second);
    CHECK(winfs_replace_at(file, directory, L"sub") != ERROR_SUCCESS);
    CHECK(winfs_replace_at(file, directory, L"published") == ERROR_SUCCESS);
    CloseHandle(file);
    CHECK(winfs_open_at(directory, L"replacement", WINFS_OPEN_ENTRY, &rejected, NULL) == ERROR_FILE_NOT_FOUND);
    CHECK(winfs_open_at(directory, L"published", WINFS_OPEN_FILE_READ, &file, &reopened) == ERROR_SUCCESS);
    CHECK(same_file(&replacement, &reopened) && !same_file(&published, &reopened));
    CHECK(ReadFile(file, bytes, sizeof(bytes), &count, NULL) && count == sizeof(bytes));
    CHECK(memcmp(bytes, "replace", sizeof(bytes)) == 0);
    CloseHandle(file);

    /* Listing: every name once, no "." or "..", then the end. */
    WCHAR *names = (WCHAR *)HeapAlloc(GetProcessHeap(), 0, WINFS_DIRECTORY_BATCH_UNITS * sizeof(WCHAR));
    CHECK(names != NULL);
    DWORD units = 0;
    CHECK(winfs_read_directory(directory, TRUE, names, 16, &units) == ERROR_INSUFFICIENT_BUFFER);
    CHECK(winfs_read_directory(directory, TRUE, names, WINFS_DIRECTORY_BATCH_UNITS, &units) == ERROR_SUCCESS);
    int seen_payload = 0, seen_published = 0, seen_sub = 0, entries = 0;
    for (DWORD at = 0; at < units; at += (DWORD)wcslen(names + at) + 1) {
        entries++;
        seen_payload += wcscmp(names + at, payload) == 0;
        seen_published += wcscmp(names + at, L"published") == 0;
        seen_sub += wcscmp(names + at, L"sub") == 0;
    }
    CHECK(entries == 3 && seen_payload == 1 && seen_published == 1 && seen_sub == 1);
    CHECK(winfs_read_directory(directory, FALSE, names, WINFS_DIRECTORY_BATCH_UNITS, &units) == ERROR_NO_MORE_FILES);
    CHECK(units == 0);
    HeapFree(GetProcessHeap(), 0, names);

    /* Deletion: an empty directory, a read-only file, and a junction as
     * itself (its target is untouched). */
    CHECK(winfs_open_at(directory, L"sub", WINFS_OPEN_ENTRY_FOR_DELETE, &file, &entry) == ERROR_SUCCESS);
    CHECK(entry.kind == WINFS_KIND_DIRECTORY);
    CHECK(winfs_delete(file) == ERROR_SUCCESS);
    CloseHandle(file);
    CHECK(winfs_open_at(directory, L"sub", WINFS_OPEN_ENTRY, &rejected, NULL) == ERROR_FILE_NOT_FOUND);
    CHECK(winfs_open_at(directory, L"published", WINFS_OPEN_ENTRY_FOR_DELETE, &file, &entry) == ERROR_SUCCESS);
    FILE_BASIC_INFO basic;
    memset(&basic, 0, sizeof basic);
    basic.FileAttributes = FILE_ATTRIBUTE_READONLY;
    CHECK(SetFileInformationByHandle(file, FileBasicInfo, &basic, sizeof basic));
    CHECK(winfs_delete(file) == ERROR_SUCCESS);
    CloseHandle(file);
    CHECK(winfs_open_at(directory, L"published", WINFS_OPEN_ENTRY, &rejected, NULL) == ERROR_FILE_NOT_FOUND);
    CHECK(winfs_open_at(root, L"renamed", WINFS_OPEN_ENTRY_FOR_DELETE, &file, NULL) == ERROR_SUCCESS);
    CHECK(winfs_delete(file) == ERROR_DIR_NOT_EMPTY);
    CloseHandle(file);
    CloseHandle(directory);

    winfs_info target;
    CHECK(winfs_open_at(root, L"escape", WINFS_OPEN_ENTRY_FOR_DELETE, &file, &entry) == ERROR_SUCCESS);
    CHECK(entry.kind == WINFS_KIND_REPARSE_POINT && entry.reparse_tag == IO_REPARSE_TAG_MOUNT_POINT);
    HANDLE followed = CreateFileW(junction, FILE_READ_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                  NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    CHECK(followed != INVALID_HANDLE_VALUE);
    CHECK(winfs_query_info(followed, &target) == ERROR_SUCCESS && target.kind == WINFS_KIND_DIRECTORY);
    CHECK(winfs_delete(file) == ERROR_SUCCESS);
    CloseHandle(file);
    CHECK(winfs_open_at(root, L"escape", WINFS_OPEN_ENTRY, &rejected, NULL) == ERROR_FILE_NOT_FOUND);
    winfs_info still;
    CHECK(winfs_query_info(followed, &still) == ERROR_SUCCESS && same_file(&target, &still) && !still.delete_pending);
    CloseHandle(followed);
    CloseHandle(root);
    puts("WinSys: hard-link identity, Unicode, exclusive create, reparse refusal, anchored open, atomic publish,"
         " replace, listing and delete passed");
    return 0;
}
