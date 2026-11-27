// Handle-anchored Windows filesystem primitives. The contract is in winfs.h.
#if defined(_WIN32)

#if !defined(_WIN32_WINNT) || _WIN32_WINNT < 0x0A00
#undef _WIN32_WINNT
#define _WIN32_WINNT 0x0A00
#endif

#include "winfs.h"
#include <stddef.h>
#include <string.h>
#include <winternl.h>

// The user-mode SDK does not declare this ntdll entry point.
#if !defined(__MINGW32__)
__declspec(dllimport) NTSTATUS NTAPI NtSetInformationFile(
    HANDLE, PIO_STATUS_BLOCK, PVOID, ULONG, FILE_INFORMATION_CLASS);
#endif
#define WINFS_FILE_RENAME_INFORMATION ((FILE_INFORMATION_CLASS)10)

// NtCreateFile values from the DDK; winternl.h does not carry all of them in
// every SDK.
#ifndef FILE_OPEN
#define FILE_OPEN 0x00000001
#endif
#ifndef FILE_CREATE
#define FILE_CREATE 0x00000002
#endif
#ifndef FILE_DIRECTORY_FILE
#define FILE_DIRECTORY_FILE 0x00000001
#endif
#ifndef FILE_SYNCHRONOUS_IO_NONALERT
#define FILE_SYNCHRONOUS_IO_NONALERT 0x00000020
#endif
#ifndef FILE_NON_DIRECTORY_FILE
#define FILE_NON_DIRECTORY_FILE 0x00000040
#endif
#ifndef FILE_OPEN_REPARSE_POINT
#define FILE_OPEN_REPARSE_POINT 0x00200000
#endif
#ifndef OBJ_CASE_INSENSITIVE
#define OBJ_CASE_INSENSITIVE 0x00000040L
#endif
#ifndef ERROR_DIRECTORY_NOT_SUPPORTED
#define ERROR_DIRECTORY_NOT_SUPPORTED 336L
#endif
#ifndef ERROR_REPARSE_POINT_ENCOUNTERED
#define ERROR_REPARSE_POINT_ENCOUNTERED 4395L
#endif

#define WINFS_NT_SUCCESS(status) ((NTSTATUS)(status) >= 0)
#define WINFS_STATUS_OBJECT_NAME_COLLISION ((NTSTATUS)0xC0000035L)
#define WINFS_STATUS_FILE_IS_A_DIRECTORY ((NTSTATUS)0xC00000BAL)
#define WINFS_STATUS_NOT_A_DIRECTORY ((NTSTATUS)0xC0000103L)

// FILE_INFO_BY_HANDLE_CLASS FileNormalizedNameInfo; older MinGW headers lack
// the enumerator.
#define WINFS_FILE_NORMALIZED_NAME_INFO ((FILE_INFO_BY_HANDLE_CLASS)24)

#define WINFS_MAX_COMPONENT_UNITS 255
#define WINFS_MAX_NT_PATH_UNITS 32767 // UNICODE_STRING.Length is a USHORT of bytes

#define WINFS_SHARE_ALL (FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
#define WINFS_DIRECTORY_ACCESS (FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | SYNCHRONIZE)
#define WINFS_FILE_READ_ACCESS (GENERIC_READ | FILE_READ_ATTRIBUTES | SYNCHRONIZE)
#define WINFS_FILE_READ_WRITE_ACCESS (GENERIC_READ | GENERIC_WRITE | FILE_READ_ATTRIBUTES | SYNCHRONIZE)

static DWORD winfs_last_error(void)
{
    DWORD error = GetLastError();
    return error != ERROR_SUCCESS ? error : ERROR_GEN_FAILURE;
}

static DWORD winfs_error_from_status(NTSTATUS status)
{
    switch (status) {
    case WINFS_STATUS_NOT_A_DIRECTORY:
        return ERROR_DIRECTORY;
    case WINFS_STATUS_FILE_IS_A_DIRECTORY:
        return ERROR_DIRECTORY_NOT_SUPPORTED;
    case WINFS_STATUS_OBJECT_NAME_COLLISION:
        return ERROR_ALREADY_EXISTS;
    default:
        break;
    }
    ULONG error = RtlNtStatusToDosError(status);
    return error != ERROR_SUCCESS ? (DWORD)error : ERROR_GEN_FAILURE;
}

// One NtCreateFile that never follows a reparse point at the named object.
// `name` is relative to `root` when root is non-NULL, else an NT path.
static NTSTATUS winfs_nt_open(HANDLE root, const WCHAR *name, size_t units, ACCESS_MASK access,
                              ULONG attributes, ULONG disposition, ULONG options, HANDLE *out)
{
    UNICODE_STRING object_name;
    object_name.Buffer = (PWSTR)name;
    object_name.Length = (USHORT)(units * sizeof(WCHAR));
    object_name.MaximumLength = object_name.Length;

    OBJECT_ATTRIBUTES object;
    memset(&object, 0, sizeof object);
    object.Length = sizeof object;
    object.RootDirectory = root;
    object.ObjectName = &object_name;
    object.Attributes = OBJ_CASE_INSENSITIVE;
    object.SecurityDescriptor = NULL; // inherit the parent's ACL
    object.SecurityQualityOfService = NULL;

    IO_STATUS_BLOCK io;
    memset(&io, 0, sizeof io);
    HANDLE handle = NULL;
    NTSTATUS status = NtCreateFile(&handle, access, &object, &io, NULL, attributes, WINFS_SHARE_ALL, disposition,
                                   options | FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT, NULL, 0);
    if (WINFS_NT_SUCCESS(status) && (handle == NULL || handle == INVALID_HANDLE_VALUE)) {
        status = (NTSTATUS)0xC0000001L; // STATUS_UNSUCCESSFUL
    }
    *out = WINFS_NT_SUCCESS(status) ? handle : NULL;
    return status;
}

// A type-constrained open failed because the entry has the other type. Say
// "reparse point" when that is what the entry is (a file symbolic link opened
// as a directory, a directory junction opened as a file); the probe only reads
// attributes and its result only picks the error code.
static DWORD winfs_classify_type_mismatch(HANDLE root, const WCHAR *name, size_t units, NTSTATUS status)
{
    HANDLE probe;
    if (WINFS_NT_SUCCESS(winfs_nt_open(root, name, units, FILE_READ_ATTRIBUTES | SYNCHRONIZE, 0, FILE_OPEN, 0, &probe))) {
        FILE_ATTRIBUTE_TAG_INFO tag;
        BOOL reparse = GetFileInformationByHandleEx(probe, FileAttributeTagInfo, &tag, sizeof tag)
            && (tag.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
        CloseHandle(probe);
        if (reparse) {
            return ERROR_REPARSE_POINT_ENCOUNTERED;
        }
    }
    return winfs_error_from_status(status);
}

// MARK: - Names

static WCHAR winfs_ascii_upper(WCHAR c)
{
    return (c >= L'a' && c <= L'z') ? (WCHAR)(c - (L'a' - L'A')) : c;
}

static BOOL winfs_ascii_equal(const WCHAR *s, size_t units, const char *literal)
{
    size_t length = strlen(literal);
    if (units != length) {
        return FALSE;
    }
    for (size_t i = 0; i < length; i++) {
        if (winfs_ascii_upper(s[i]) != (WCHAR)(unsigned char)literal[i]) {
            return FALSE;
        }
    }
    return TRUE;
}

static BOOL winfs_is_device_digit(WCHAR c)
{
    // Win32 also treats superscript one, two and three as port digits.
    return (c >= L'0' && c <= L'9') || c == 0x00B9 || c == 0x00B2 || c == 0x00B3;
}

// The Win32 rule: the part before the first '.', with trailing spaces removed.
static BOOL winfs_is_dos_device(const WCHAR *s, size_t units)
{
    size_t base = 0;
    while (base < units && s[base] != L'.') {
        base++;
    }
    while (base > 0 && s[base - 1] == L' ') {
        base--;
    }
    switch (base) {
    case 3:
        return winfs_ascii_equal(s, 3, "CON") || winfs_ascii_equal(s, 3, "PRN") || winfs_ascii_equal(s, 3, "AUX")
            || winfs_ascii_equal(s, 3, "NUL");
    case 4:
        return (winfs_ascii_equal(s, 3, "COM") || winfs_ascii_equal(s, 3, "LPT")) && winfs_is_device_digit(s[3]);
    case 6:
        return winfs_ascii_equal(s, 6, "CONIN$");
    case 7:
        return winfs_ascii_equal(s, 7, "CONOUT$");
    default:
        return FALSE;
    }
}

static DWORD winfs_check_component(const WCHAR *s, size_t units)
{
    if (units == 0) {
        return ERROR_INVALID_NAME;
    }
    if (units > WINFS_MAX_COMPONENT_UNITS) {
        return ERROR_FILENAME_EXCED_RANGE;
    }
    for (size_t i = 0; i < units; i++) {
        WCHAR c = s[i];
        if (c < 0x20) {
            return ERROR_INVALID_NAME;
        }
        switch (c) {
        case L'\\':
        case L'/':
        case L':':
        case L'*':
        case L'?':
        case L'"':
        case L'<':
        case L'>':
        case L'|':
            return ERROR_INVALID_NAME;
        default:
            break;
        }
        if (c >= 0xD800 && c <= 0xDBFF) {
            if (i + 1 >= units || s[i + 1] < 0xDC00 || s[i + 1] > 0xDFFF) {
                return ERROR_INVALID_NAME;
            }
            i++;
        } else if (c >= 0xDC00 && c <= 0xDFFF) {
            return ERROR_INVALID_NAME;
        }
    }
    // Covers "." and ".." as well.
    if (s[units - 1] == L'.' || s[units - 1] == L' ') {
        return ERROR_INVALID_NAME;
    }
    if (winfs_is_dos_device(s, units)) {
        return ERROR_INVALID_NAME;
    }
    return ERROR_SUCCESS;
}

static DWORD winfs_component_units(const WCHAR *name, size_t *units)
{
    *units = 0;
    while (name[*units] != 0) {
        if (++*units > WINFS_MAX_COMPONENT_UNITS) {
            return ERROR_FILENAME_EXCED_RANGE;
        }
    }
    return winfs_check_component(name, *units);
}

DWORD winfs_validate_name(const WCHAR *name)
{
    size_t units;
    return name == NULL ? ERROR_INVALID_PARAMETER : winfs_component_units(name, &units);
}

// The entry behind `handle` must have been reached by its own name, not by an
// 8.3 alias: its normalized (long) final component must equal `name`.
static DWORD winfs_verify_leaf_name(HANDLE handle, const WCHAR *name, size_t units)
{
    union {
        FILE_NAME_INFO info;
        BYTE bytes[sizeof(FILE_NAME_INFO) + 1024 * sizeof(WCHAR)];
    } inline_buffer;
    FILE_NAME_INFO *info = &inline_buffer.info;
    void *heap = NULL;
    DWORD size = sizeof inline_buffer;
    DWORD result = ERROR_SUCCESS;
    const DWORD header = (DWORD)offsetof(FILE_NAME_INFO, FileName);
    const DWORD limit = header + WINFS_MAX_NT_PATH_UNITS * sizeof(WCHAR);

    for (;;) {
        info->FileNameLength = 0;
        if (GetFileInformationByHandleEx(handle, WINFS_FILE_NORMALIZED_NAME_INFO, info, size)) {
            break;
        }
        DWORD error = winfs_last_error();
        if (error != ERROR_MORE_DATA && error != ERROR_INSUFFICIENT_BUFFER) {
            result = error;
            goto done;
        }
        if (info->FileNameLength > limit - header || size == limit) {
            result = ERROR_FILENAME_EXCED_RANGE;
            goto done;
        }
        DWORD wanted = header + info->FileNameLength;
        if (wanted <= size) {
            wanted = size > limit / 2 ? limit : size * 2;
        }
        if (heap != NULL) {
            HeapFree(GetProcessHeap(), 0, heap);
        }
        heap = HeapAlloc(GetProcessHeap(), 0, wanted);
        if (heap == NULL) {
            result = ERROR_NOT_ENOUGH_MEMORY;
            goto done;
        }
        info = (FILE_NAME_INFO *)heap;
        size = wanted;
    }
    if (info->FileNameLength > size - header || info->FileNameLength % sizeof(WCHAR) != 0) {
        result = ERROR_INVALID_DATA;
        goto done;
    }

    {
        size_t total = info->FileNameLength / sizeof(WCHAR);
        size_t leaf = total;
        while (leaf > 0 && info->FileName[leaf - 1] != L'\\') {
            leaf--;
        }
        size_t leaf_units = total - leaf;
        if (leaf_units != units
            || CompareStringOrdinal(info->FileName + leaf, (int)leaf_units, name, (int)units, TRUE) != CSTR_EQUAL) {
            result = ERROR_INVALID_NAME;
        }
    }

done:
    if (heap != NULL) {
        HeapFree(GetProcessHeap(), 0, heap);
    }
    return result;
}

// MARK: - Information

DWORD winfs_query_info(HANDLE handle, winfs_info *out_info)
{
    if (out_info == NULL) {
        return ERROR_INVALID_PARAMETER;
    }
    if (handle == NULL || handle == INVALID_HANDLE_VALUE) {
        return ERROR_INVALID_HANDLE;
    }
    FILE_ID_INFO id;
    FILE_STANDARD_INFO standard;
    FILE_ATTRIBUTE_TAG_INFO tag;
    if (!GetFileInformationByHandleEx(handle, FileIdInfo, &id, sizeof id)
        || !GetFileInformationByHandleEx(handle, FileStandardInfo, &standard, sizeof standard)
        || !GetFileInformationByHandleEx(handle, FileAttributeTagInfo, &tag, sizeof tag)) {
        return winfs_last_error();
    }
    BOOL reparse = (tag.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
    winfs_info info;
    memset(&info, 0, sizeof info);
    info.volume_serial = id.VolumeSerialNumber;
    memcpy(info.file_id, id.FileId.Identifier, sizeof info.file_id);
    info.size = (ULONGLONG)standard.EndOfFile.QuadPart;
    info.allocation_size = (ULONGLONG)standard.AllocationSize.QuadPart;
    info.link_count = standard.NumberOfLinks;
    info.attributes = tag.FileAttributes;
    info.reparse_tag = reparse ? tag.ReparseTag : 0;
    info.delete_pending = standard.DeletePending ? TRUE : FALSE;
    if (reparse) {
        info.kind = WINFS_KIND_REPARSE_POINT;
    } else if (standard.Directory || (tag.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
        info.kind = WINFS_KIND_DIRECTORY;
    } else {
        info.kind = WINFS_KIND_REGULAR;
    }
    *out_info = info;
    return ERROR_SUCCESS;
}

static DWORD winfs_check_kind(const winfs_info *info, BOOL directory)
{
    if (info->kind == WINFS_KIND_REPARSE_POINT) {
        return ERROR_REPARSE_POINT_ENCOUNTERED;
    }
    if (directory) {
        return info->kind == WINFS_KIND_DIRECTORY ? ERROR_SUCCESS : ERROR_DIRECTORY;
    }
    return info->kind == WINFS_KIND_REGULAR ? ERROR_SUCCESS : ERROR_DIRECTORY_NOT_SUPPORTED;
}

// MARK: - Root

static BOOL winfs_is_separator(WCHAR c)
{
    return c == L'\\' || c == L'/';
}

static void winfs_append(WCHAR *buffer, size_t *length, const WCHAR *s, size_t units)
{
    memcpy(buffer + *length, s, units * sizeof(WCHAR));
    *length += units;
}

DWORD winfs_open_root(const WCHAR *path, HANDLE *out_handle, winfs_info *out_info)
{
    if (out_handle == NULL) {
        return ERROR_INVALID_PARAMETER;
    }
    *out_handle = INVALID_HANDLE_VALUE;
    if (path == NULL) {
        return ERROR_INVALID_PARAMETER;
    }
    size_t units = 0;
    while (path[units] != 0) {
        if (++units > WINFS_MAX_NT_PATH_UNITS) {
            return ERROR_FILENAME_EXCED_RANGE;
        }
    }

    BOOL unc;
    size_t start;
    if (units >= 3 && winfs_ascii_upper(path[0]) >= L'A' && winfs_ascii_upper(path[0]) <= L'Z' && path[1] == L':'
        && winfs_is_separator(path[2])) {
        unc = FALSE;
        start = 3;
    } else if (units >= 2 && winfs_is_separator(path[0]) && winfs_is_separator(path[1])) {
        unc = TRUE;
        start = 2;
    } else {
        return ERROR_INVALID_NAME;
    }

    // "\??\" + "UNC" or "X:" + one '\' per component + components + root '\'.
    size_t capacity = 4 + 3 + (units - start) + 2;
    WCHAR inline_path[512];
    WCHAR *nt_path = capacity <= 512 ? inline_path :
        (WCHAR *)HeapAlloc(GetProcessHeap(), 0, capacity * sizeof(WCHAR));
    if (nt_path == NULL) {
        return ERROR_NOT_ENOUGH_MEMORY;
    }
    size_t length = 0;
    winfs_append(nt_path, &length, L"\\??\\", 4);
    if (unc) {
        winfs_append(nt_path, &length, L"UNC", 3);
    } else {
        winfs_append(nt_path, &length, path, 2);
    }

    DWORD result = ERROR_SUCCESS;
    size_t components = 0;
    size_t i = start;
    while (i < units) {
        size_t end = i;
        while (end < units && !winfs_is_separator(path[end])) {
            end++;
        }
        if (end == i) {
            result = ERROR_INVALID_NAME; // empty component: "a\\b", or more than one trailing separator
            goto done;
        }
        result = winfs_check_component(path + i, end - i);
        if (result != ERROR_SUCCESS) {
            goto done;
        }
        nt_path[length++] = L'\\';
        winfs_append(nt_path, &length, path + i, end - i);
        components++;
        i = end + 1; // a single trailing separator ends the loop here
    }
    if (unc && components < 2) {
        result = ERROR_INVALID_NAME; // needs \\server\share
        goto done;
    }
    if ((unc && components == 2) || (!unc && components == 0)) {
        nt_path[length++] = L'\\'; // the root directory, not the volume or share object
    }
    if (length > WINFS_MAX_NT_PATH_UNITS) {
        result = ERROR_FILENAME_EXCED_RANGE;
        goto done;
    }

    {
        HANDLE handle;
        NTSTATUS status
            = winfs_nt_open(NULL, nt_path, length, WINFS_DIRECTORY_ACCESS, 0, FILE_OPEN, FILE_DIRECTORY_FILE, &handle);
        if (!WINFS_NT_SUCCESS(status)) {
            result = status == WINFS_STATUS_NOT_A_DIRECTORY
                ? winfs_classify_type_mismatch(NULL, nt_path, length, status)
                : winfs_error_from_status(status);
            goto done;
        }
        winfs_info info;
        result = winfs_query_info(handle, &info);
        if (result == ERROR_SUCCESS) {
            result = winfs_check_kind(&info, TRUE);
        }
        if (result != ERROR_SUCCESS) {
            CloseHandle(handle);
            goto done;
        }
        *out_handle = handle;
        if (out_info != NULL) {
            *out_info = info;
        }
    }

done:
    if (nt_path != inline_path) {
        HeapFree(GetProcessHeap(), 0, nt_path);
    }
    return result;
}

// MARK: - Relative opens

DWORD winfs_open_at(HANDLE directory, const WCHAR *name, winfs_open_mode mode, HANDLE *out_handle,
                    winfs_info *out_info)
{
    if (out_handle == NULL) {
        return ERROR_INVALID_PARAMETER;
    }
    *out_handle = INVALID_HANDLE_VALUE;
    if (name == NULL) {
        return ERROR_INVALID_PARAMETER;
    }
    if (directory == NULL || directory == INVALID_HANDLE_VALUE) {
        return ERROR_INVALID_HANDLE;
    }

    ACCESS_MASK access;
    ULONG disposition;
    ULONG options;
    ULONG attributes = 0;
    BOOL wants_directory = FALSE;
    BOOL any_kind = FALSE;
    switch (mode) {
    case WINFS_OPEN_DIRECTORY:
    case WINFS_OPEN_DIRECTORY_FOR_RENAME:
        access = WINFS_DIRECTORY_ACCESS | (mode == WINFS_OPEN_DIRECTORY_FOR_RENAME ? DELETE : 0);
        disposition = FILE_OPEN;
        wants_directory = TRUE;
        break;
    case WINFS_OPEN_FILE_READ:
        access = WINFS_FILE_READ_ACCESS;
        disposition = FILE_OPEN;
        wants_directory = FALSE;
        break;
    case WINFS_OPEN_FILE_READ_WRITE:
        access = WINFS_FILE_READ_WRITE_ACCESS;
        disposition = FILE_OPEN;
        wants_directory = FALSE;
        break;
    case WINFS_CREATE_DIRECTORY:
        access = WINFS_DIRECTORY_ACCESS | DELETE;
        disposition = FILE_CREATE;
        attributes = FILE_ATTRIBUTE_NORMAL;
        wants_directory = TRUE;
        break;
    case WINFS_CREATE_FILE:
        access = WINFS_FILE_READ_WRITE_ACCESS | DELETE;
        disposition = FILE_CREATE;
        attributes = FILE_ATTRIBUTE_NORMAL;
        wants_directory = FALSE;
        break;
    case WINFS_OPEN_ENTRY:
    case WINFS_OPEN_ENTRY_FOR_DELETE:
    case WINFS_OPEN_ENTRY_FOR_ATTRIBUTES:
        access = FILE_READ_ATTRIBUTES | SYNCHRONIZE
            | (mode == WINFS_OPEN_ENTRY_FOR_DELETE ? DELETE | FILE_WRITE_ATTRIBUTES : 0)
            | (mode == WINFS_OPEN_ENTRY_FOR_ATTRIBUTES ? FILE_WRITE_ATTRIBUTES : 0);
        disposition = FILE_OPEN;
        any_kind = TRUE;
        break;
    default:
        return ERROR_INVALID_PARAMETER;
    }
    options = any_kind ? 0 : wants_directory ? FILE_DIRECTORY_FILE : FILE_NON_DIRECTORY_FILE;
    BOOL creates = disposition == FILE_CREATE;

    size_t units;
    DWORD result = winfs_component_units(name, &units);
    if (result != ERROR_SUCCESS) {
        return result;
    }

    HANDLE handle;
    NTSTATUS status = winfs_nt_open(directory, name, units, access, attributes, disposition, options, &handle);
    if (!WINFS_NT_SUCCESS(status)) {
        if (!creates && (status == WINFS_STATUS_NOT_A_DIRECTORY || status == WINFS_STATUS_FILE_IS_A_DIRECTORY)) {
            return winfs_classify_type_mismatch(directory, name, units, status);
        }
        return winfs_error_from_status(status);
    }

    winfs_info info;
    result = winfs_query_info(handle, &info);
    if (result == ERROR_SUCCESS && !any_kind) {
        result = winfs_check_kind(&info, wants_directory);
    }
    if (result == ERROR_SUCCESS && !creates) {
        result = winfs_verify_leaf_name(handle, name, units);
    }
    if (result != ERROR_SUCCESS) {
        CloseHandle(handle);
        return result;
    }
    *out_handle = handle;
    if (out_info != NULL) {
        *out_info = info;
    }
    return ERROR_SUCCESS;
}

// FILE_RENAME_INFO and the native FILE_RENAME_INFORMATION share this layout.
// FILE_LINK_INFORMATION has the same layout; `info_class` picks rename or link.
static DWORD winfs_rename_at(HANDLE source, HANDLE directory, const WCHAR *name, BOOLEAN replace,
                             FILE_INFORMATION_CLASS info_class)
{
    if (name == NULL) {
        return ERROR_INVALID_PARAMETER;
    }
    if (source == NULL || source == INVALID_HANDLE_VALUE ||
        directory == NULL || directory == INVALID_HANDLE_VALUE) {
        return ERROR_INVALID_HANDLE;
    }
    size_t units;
    DWORD result = winfs_component_units(name, &units);
    if (result != ERROR_SUCCESS) {
        return result;
    }

    struct winfs_rename_buffer {
        BOOLEAN replace;
        HANDLE directory;
        ULONG name_bytes;
        WCHAR name[WINFS_MAX_COMPONENT_UNITS + 2];
    } rename;
    _Static_assert(offsetof(struct winfs_rename_buffer, name) ==
                   offsetof(FILE_RENAME_INFO, FileName), "unexpected rename ABI");
    const ULONG header = (ULONG)offsetof(FILE_RENAME_INFO, FileName);
    const ULONG name_bytes = (ULONG)(units * sizeof(WCHAR));
    const ULONG length = (ULONG)sizeof(FILE_RENAME_INFO) + name_bytes;
    memset(&rename, 0, header);
    rename.replace = replace;
    rename.directory = directory;
    rename.name_bytes = name_bytes;
    memcpy(rename.name, name, name_bytes);
    memset((BYTE *)rename.name + name_bytes, 0, length - header - name_bytes);
    IO_STATUS_BLOCK io;
    NTSTATUS status = NtSetInformationFile(source, &io, &rename, length, info_class);
    return WINFS_NT_SUCCESS(status) ? ERROR_SUCCESS : winfs_error_from_status(status);
}

DWORD winfs_publish_at(HANDLE source, HANDLE directory, const WCHAR *name)
{
    return winfs_rename_at(source, directory, name, FALSE, WINFS_FILE_RENAME_INFORMATION);
}

DWORD winfs_replace_at(HANDLE source, HANDLE directory, const WCHAR *name)
{
    return winfs_rename_at(source, directory, name, TRUE, WINFS_FILE_RENAME_INFORMATION);
}

DWORD winfs_link_at(HANDLE source, HANDLE directory, const WCHAR *name)
{
    return winfs_rename_at(source, directory, name, FALSE, (FILE_INFORMATION_CLASS)11); // FileLinkInformation
}

// MARK: - Deletion and listing

// FILE_DISPOSITION_INFO_EX flags (Windows 10 1709+); older SDKs lack them.
#define WINFS_DISPOSITION_DELETE 0x00000001
#define WINFS_DISPOSITION_POSIX_SEMANTICS 0x00000002
#define WINFS_DISPOSITION_IGNORE_READONLY_ATTRIBUTE 0x00000010
#define WINFS_FILE_DISPOSITION_INFO_EX ((FILE_INFO_BY_HANDLE_CLASS)21)

DWORD winfs_delete(HANDLE handle)
{
    if (handle == NULL || handle == INVALID_HANDLE_VALUE) {
        return ERROR_INVALID_HANDLE;
    }
    ULONG flags = WINFS_DISPOSITION_DELETE | WINFS_DISPOSITION_POSIX_SEMANTICS
        | WINFS_DISPOSITION_IGNORE_READONLY_ATTRIBUTE;
    if (SetFileInformationByHandle(handle, WINFS_FILE_DISPOSITION_INFO_EX, &flags, sizeof flags)) {
        return ERROR_SUCCESS;
    }
    DWORD error = winfs_last_error();
    // Ignoring the read-only attribute needs FILE_WRITE_ATTRIBUTES on some
    // file systems; a handle without it still deletes an ordinary entry.
    if (error == ERROR_ACCESS_DENIED) {
        flags = WINFS_DISPOSITION_DELETE | WINFS_DISPOSITION_POSIX_SEMANTICS;
        if (SetFileInformationByHandle(handle, WINFS_FILE_DISPOSITION_INFO_EX, &flags, sizeof flags)) {
            return ERROR_SUCCESS;
        }
        return winfs_last_error();
    }
    // File systems without the extended class (FAT, some network
    // redirectors) reject it as an unknown request; anything else is the
    // real answer.
    if (error != ERROR_INVALID_PARAMETER && error != ERROR_NOT_SUPPORTED && error != ERROR_INVALID_FUNCTION) {
        return error;
    }
    FILE_DISPOSITION_INFO disposition;
    disposition.DeleteFile = TRUE;
    return SetFileInformationByHandle(handle, FileDispositionInfo, &disposition, sizeof disposition)
        ? ERROR_SUCCESS : winfs_last_error();
}

DWORD winfs_read_directory(HANDLE directory, BOOL restart, WCHAR *buffer, DWORD units, DWORD *out_units)
{
    if (buffer == NULL || out_units == NULL) {
        return ERROR_INVALID_PARAMETER;
    }
    *out_units = 0;
    if (directory == NULL || directory == INVALID_HANDLE_VALUE) {
        return ERROR_INVALID_HANDLE;
    }
    if (units < WINFS_DIRECTORY_BATCH_UNITS) {
        return ERROR_INSUFFICIENT_BUFFER;
    }
    // The kernel batch is no larger than the caller's buffer in bytes, and
    // every record holds its name plus a header, so all names of one batch
    // always fit with their NULs.
    const DWORD batch_bytes = WINFS_DIRECTORY_BATCH_UNITS * sizeof(WCHAR);
    BYTE *batch = (BYTE *)HeapAlloc(GetProcessHeap(), 0, batch_bytes);
    if (batch == NULL) {
        return ERROR_NOT_ENOUGH_MEMORY;
    }
    DWORD result = ERROR_SUCCESS;
    DWORD used = 0;
    BOOL first = restart;
    // A batch may hold only "." and ".."; keep reading until a name remains.
    while (used == 0) {
        if (!GetFileInformationByHandleEx(directory, first ? FileFullDirectoryRestartInfo : FileFullDirectoryInfo,
                                          batch, batch_bytes)) {
            result = winfs_last_error();
            break;
        }
        first = FALSE;
        DWORD offset = 0;
        for (;;) {
            const FILE_FULL_DIR_INFO *entry = (const FILE_FULL_DIR_INFO *)(batch + offset);
            const DWORD header = (DWORD)offsetof(FILE_FULL_DIR_INFO, FileName);
            if (offset + header > batch_bytes || entry->FileNameLength > batch_bytes - offset - header
                || entry->FileNameLength % sizeof(WCHAR) != 0) {
                result = ERROR_INVALID_DATA;
                break;
            }
            DWORD name_units = entry->FileNameLength / sizeof(WCHAR);
            BOOL dots = (name_units == 1 && entry->FileName[0] == L'.')
                || (name_units == 2 && entry->FileName[0] == L'.' && entry->FileName[1] == L'.');
            if (!dots) {
                if (name_units == 0 || used + name_units + 1 > units) {
                    result = ERROR_INVALID_DATA;
                    break;
                }
                memcpy(buffer + used, entry->FileName, name_units * sizeof(WCHAR));
                used += name_units;
                buffer[used++] = 0;
            }
            if (entry->NextEntryOffset == 0) {
                break;
            }
            offset += entry->NextEntryOffset;
        }
        if (result != ERROR_SUCCESS) {
            break;
        }
    }
    HeapFree(GetProcessHeap(), 0, batch);
    if (result != ERROR_SUCCESS) {
        return result;
    }
    *out_units = used;
    return ERROR_SUCCESS;
}

#else
// WinSys is Windows-only; other platforms compile an empty unit.
typedef int winfs_requires_windows;
#endif
