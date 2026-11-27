// Windows process queries. The contract is in winproc.h.
#if defined(_WIN32)

#if !defined(_WIN32_WINNT) || _WIN32_WINNT < 0x0A00
#undef _WIN32_WINNT
#define _WIN32_WINNT 0x0A00
#endif

#include "winproc.h"
#include <restartmanager.h>
#include <shellapi.h>
#include <string.h>
#include <winternl.h>

#pragma comment(lib, "rstrtmgr.lib")
#pragma comment(lib, "shell32.lib")

// PROCESSINFOCLASS ProcessCommandLineInformation (Windows 8.1+); winternl.h
// does not name it.
#define WINPROC_PROCESS_COMMAND_LINE_INFORMATION ((PROCESSINFOCLASS)60)

DWORD winproc_holders(const WCHAR *const *paths, DWORD path_count, DWORD *pids, DWORD capacity, DWORD *out_count)
{
    if (out_count == NULL || (paths == NULL && path_count > 0) || (pids == NULL && capacity > 0)) {
        return ERROR_INVALID_PARAMETER;
    }
    *out_count = 0;
    if (path_count == 0) {
        return ERROR_SUCCESS;
    }
    DWORD session;
    WCHAR key[CCH_RM_SESSION_KEY + 1];
    DWORD result = RmStartSession(&session, 0, key);
    if (result != ERROR_SUCCESS) {
        return result;
    }
    RM_PROCESS_INFO *infos = NULL;
    result = RmRegisterResources(session, path_count, (LPCWSTR *)paths, 0, NULL, 0, NULL);
    if (result == ERROR_SUCCESS) {
        UINT needed = 0;
        UINT count = 0;
        DWORD reasons = 0;
        for (;;) {
            result = RmGetList(session, &needed, &count, infos, &reasons);
            if (result != ERROR_MORE_DATA) {
                break;
            }
            if (infos != NULL) {
                HeapFree(GetProcessHeap(), 0, infos);
            }
            count = needed;
            infos = (RM_PROCESS_INFO *)HeapAlloc(GetProcessHeap(), 0, (SIZE_T)needed * sizeof(RM_PROCESS_INFO));
            if (infos == NULL) {
                result = ERROR_NOT_ENOUGH_MEMORY;
                break;
            }
        }
        if (result == ERROR_SUCCESS) {
            for (UINT i = 0; i < count; i++) {
                if (*out_count < capacity) {
                    pids[*out_count] = infos[i].Process.dwProcessId;
                }
                (*out_count)++;
            }
            if (*out_count > capacity) {
                result = ERROR_MORE_DATA;
            }
        }
    }
    if (infos != NULL) {
        HeapFree(GetProcessHeap(), 0, infos);
    }
    RmEndSession(session);
    return result;
}

DWORD winproc_arguments(DWORD pid, WCHAR *buffer, DWORD units, DWORD *out_units)
{
    if (out_units == NULL || (buffer == NULL && units > 0)) {
        return ERROR_INVALID_PARAMETER;
    }
    *out_units = 0;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (process == NULL) {
        DWORD error = GetLastError();
        return error != ERROR_SUCCESS ? error : ERROR_GEN_FAILURE;
    }
    DWORD result = ERROR_SUCCESS;
    BYTE *text = NULL;
    WCHAR **argv = NULL;
    ULONG size = 4096;
    for (;;) {
        text = (BYTE *)HeapAlloc(GetProcessHeap(), 0, size);
        if (text == NULL) {
            result = ERROR_NOT_ENOUGH_MEMORY;
            goto done;
        }
        ULONG returned = 0;
        NTSTATUS status = NtQueryInformationProcess(process, WINPROC_PROCESS_COMMAND_LINE_INFORMATION, text, size, &returned);
        if (status >= 0) {
            break;
        }
        HeapFree(GetProcessHeap(), 0, text);
        text = NULL;
        // STATUS_INFO_LENGTH_MISMATCH: grow to the size the kernel reported.
        if ((ULONG)status == 0xC0000004UL && returned > size && returned < (1UL << 20)) {
            size = returned;
            continue;
        }
        result = RtlNtStatusToDosError(status);
        if (result == ERROR_SUCCESS) {
            result = ERROR_GEN_FAILURE;
        }
        goto done;
    }
    {
        const UNICODE_STRING *line = (const UNICODE_STRING *)text;
        size_t length = line->Length / sizeof(WCHAR);
        // CommandLineToArgvW needs a NUL-terminated copy.
        WCHAR *copy = (WCHAR *)HeapAlloc(GetProcessHeap(), 0, (length + 1) * sizeof(WCHAR));
        if (copy == NULL) {
            result = ERROR_NOT_ENOUGH_MEMORY;
            goto done;
        }
        memcpy(copy, line->Buffer, length * sizeof(WCHAR));
        copy[length] = 0;
        int argc = 0;
        // An empty command line would make CommandLineToArgvW report this
        // process's own image name instead.
        argv = length == 0 ? NULL : CommandLineToArgvW(copy, &argc);
        DWORD error = length == 0 ? ERROR_SUCCESS : GetLastError();
        HeapFree(GetProcessHeap(), 0, copy);
        if (length > 0 && argv == NULL) {
            result = error != ERROR_SUCCESS ? error : ERROR_GEN_FAILURE;
            goto done;
        }
        DWORD needed = 0;
        for (int i = 0; i < argc; i++) {
            needed += (DWORD)wcslen(argv[i]) + 1;
        }
        *out_units = needed;
        if (needed > units) {
            result = ERROR_INSUFFICIENT_BUFFER;
            goto done;
        }
        DWORD used = 0;
        for (int i = 0; i < argc; i++) {
            size_t n = wcslen(argv[i]) + 1;
            memcpy(buffer + used, argv[i], n * sizeof(WCHAR));
            used += (DWORD)n;
        }
    }

done:
    if (argv != NULL) {
        LocalFree(argv);
    }
    if (text != NULL) {
        HeapFree(GetProcessHeap(), 0, text);
    }
    CloseHandle(process);
    return result;
}

#else
// WinSys is Windows-only; other platforms compile an empty unit.
typedef int winproc_requires_windows;
#endif
