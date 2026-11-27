// Extract a local ZIP-format IPSW without using libarchive's path-based writer.
#include <archive.h>
#include <archive_entry.h>
#include <locale.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <wchar.h>

#include "winfs.h"
#include <objbase.h>

static const char *zip_error(struct archive *zip)
{
    const char *detail = archive_error_string(zip);
    return detail != NULL ? detail : "libarchive returned no diagnostic";
}

static DWORD write_member(struct archive *zip, HANDLE file, uint64_t expected)
{
    uint64_t written = 0;
    for (;;) {
        const void *block;
        size_t size;
        la_int64_t offset;
        int status = archive_read_data_block(zip, &block, &size, &offset);
        if (status == ARCHIVE_EOF) {
            return written == expected ? ERROR_SUCCESS : ERROR_INVALID_DATA;
        }
        if (status != ARCHIVE_OK || offset < 0 || (uint64_t)offset != written ||
            size > expected - written) {
            return ERROR_INVALID_DATA;
        }
        const BYTE *bytes = block;
        while (size != 0) {
            DWORD count;
            DWORD request = size > MAXDWORD ? MAXDWORD : (DWORD)size;
            if (!WriteFile(file, bytes, request, &count, NULL)) {
                return GetLastError();
            }
            if (count == 0) {
                return ERROR_WRITE_FAULT;
            }
            bytes += count;
            size -= count;
            written += count;
        }
    }
}

static DWORD extract_member(struct archive *zip, struct archive_entry *entry,
                            const WCHAR *path, HANDLE root)
{
    const BOOL directory = archive_entry_filetype(entry) == AE_IFDIR;
    const la_int64_t size = archive_entry_size(entry);
    if ((!directory && archive_entry_filetype(entry) != AE_IFREG) ||
        archive_entry_hardlink(entry) != NULL || archive_entry_symlink(entry) != NULL ||
        archive_entry_is_encrypted(entry) || size < 0 || (directory && size != 0)) {
        return ERROR_INVALID_DATA;
    }

    HANDLE parent = root;
    DWORD error;
    for (const WCHAR *component = path;;) {
        WCHAR name[256];
        size_t units = 0;
        while (component[units] != L'/' && component[units] != L'\0') {
            if (units == sizeof(name) / sizeof(*name) - 1) {
                error = ERROR_FILENAME_EXCED_RANGE;
                goto done;
            }
            ++units;
        }
        memcpy(name, component, units * sizeof(*name));
        name[units] = L'\0';
        const WCHAR *end = component + units;
        const BOOL leaf = *end == L'\0' || (directory && *end == L'/' && end[1] == L'\0');
        HANDLE child;
        if (leaf && !directory) {
            error = winfs_open_at(parent, name, WINFS_CREATE_FILE, &child, NULL);
        } else {
            error = winfs_open_at(parent, name, WINFS_OPEN_DIRECTORY, &child, NULL);
            if (error == ERROR_FILE_NOT_FOUND) {
                error = winfs_open_at(parent, name, WINFS_CREATE_DIRECTORY, &child, NULL);
            }
        }
        if (error != ERROR_SUCCESS) {
            goto done;
        }
        if (parent != root) {
            CloseHandle(parent);
        }
        parent = child;
        if (leaf) {
            error = write_member(zip, child, (uint64_t)size);
            goto done;
        }
        component = end + 1;
    }

done:
    if (parent != root) {
        CloseHandle(parent);
    }
    return error;
}

static int extract(struct archive *zip, const WCHAR *archive_path, HANDLE parent, const WCHAR *name)
{
    if (archive_read_support_format_zip_seekable(zip) != ARCHIVE_OK ||
        archive_read_open_filename_w(zip, archive_path, 10240) != ARCHIVE_OK) {
        fprintf(stderr, "Cannot open IPSW %ls: %s\n", archive_path, zip_error(zip));
        return 1;
    }

    WCHAR staging_name[64] = L".vphone-ipsw-";
    size_t prefix = wcslen(staging_name);
    GUID guid;
    if (FAILED(CoCreateGuid(&guid)) || !StringFromGUID2(&guid, staging_name + prefix, 39)) {
        fputs("Could not generate an IPSW staging directory name\n", stderr);
        return 1;
    }
    HANDLE staging;
    DWORD error = winfs_open_at(parent, staging_name, WINFS_CREATE_DIRECTORY, &staging, NULL);
    if (error != ERROR_SUCCESS) {
        fprintf(stderr, "Cannot create IPSW staging directory (Windows error %lu)\n", (unsigned long)error);
        return 1;
    }

    size_t members = 0;
    int result = 1;
    for (;;) {
        struct archive_entry *entry;
        int status = archive_read_next_header(zip, &entry);
        if (status == ARCHIVE_EOF) {
            break;
        }
        if (status != ARCHIVE_OK) {
            fprintf(stderr, "Cannot read IPSW member: %s\n", zip_error(zip));
            goto done;
        }
        const WCHAR *path = archive_entry_pathname_w(entry);
        if (path == NULL) {
            fputs("IPSW member has no valid Unicode path\n", stderr);
            goto done;
        }
        error = extract_member(zip, entry, path, staging);
        if (error != ERROR_SUCCESS) {
            const char *reason = archive_error_string(zip);
            fprintf(stderr, "Cannot extract %ls (Windows error %lu)%s%s\n", path,
                    (unsigned long)error, reason ? ": " : "", reason ? reason : "");
            goto done;
        }
        ++members;
    }
    if (archive_read_close(zip) != ARCHIVE_OK) {
        fprintf(stderr, "Cannot finish reading IPSW: %s\n", zip_error(zip));
        goto done;
    }
    error = winfs_publish_at(staging, parent, name);
    if (error != ERROR_SUCCESS) {
        fprintf(stderr, "Cannot publish %ls (Windows error %lu)\n", name, (unsigned long)error);
        goto done;
    }
    printf("Extracted %zu IPSW entries into %ls\n", members, name);
    result = 0;

done:
    CloseHandle(staging);
    if (result != 0) {
        fprintf(stderr, "Unpublished staging directory retained: %ls\n", staging_name);
    }
    return result;
}

int wmain(int argc, WCHAR **argv)
{
    if (argc != 4) {
        fputs("Usage: windows-ipsw-extract.exe IPSW ABSOLUTE-PARENT DESTINATION-NAME\n", stderr);
        return 2;
    }
    if (setlocale(LC_CTYPE, ".UTF-8") == NULL) {
        fputs("Windows UTF-8 locale is unavailable\n", stderr);
        return 1;
    }
    HANDLE parent;
    DWORD error = winfs_open_root(argv[2], &parent, NULL);
    if (error != ERROR_SUCCESS) {
        fprintf(stderr, "Cannot open destination parent %ls (Windows error %lu)\n", argv[2], (unsigned long)error);
        return 1;
    }
    HANDLE existing;
    error = winfs_open_at(parent, argv[3], WINFS_OPEN_DIRECTORY, &existing, NULL);
    if (error != ERROR_FILE_NOT_FOUND) {
        if (error == ERROR_SUCCESS) {
            CloseHandle(existing);
            error = ERROR_ALREADY_EXISTS;
        }
        fprintf(stderr, "Destination unavailable: %ls (Windows error %lu)\n", argv[3], (unsigned long)error);
        CloseHandle(parent);
        return 1;
    }
    struct archive *zip = archive_read_new();
    int result = 1;
    if (zip != NULL) {
        result = extract(zip, argv[1], parent, argv[3]);
        archive_read_free(zip);
    } else {
        fputs("Cannot allocate IPSW reader\n", stderr);
    }
    CloseHandle(parent);
    return result;
}
