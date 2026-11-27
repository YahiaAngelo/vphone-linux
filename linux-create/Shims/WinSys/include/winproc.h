// Windows process queries: the native counterparts of the libproc and /proc
// lookups vphone-cli uses to find which processes hold a machine's files and
// what they run.
//
// Contract shared by every function: the return value is a Win32 error code
// (ERROR_SUCCESS or the failure); GetLastError() is not part of the contract.
// Strings are NUL-terminated UTF-16.
#ifndef VPHONE_WINPROC_H
#define VPHONE_WINPROC_H

#if defined(_WIN32)
#include <windows.h>

#ifdef __cplusplus
extern "C" {
#endif

// The processes that have any of `paths` (absolute Win32 paths of existing
// files) open, from the Restart Manager (RmRegisterResources/RmGetList), which
// sees every session's processes. *out_count receives the total; when it
// exceeds `capacity` the result is ERROR_MORE_DATA and the first `capacity`
// IDs are stored. `pids` may be NULL when `capacity` is 0. A path that does
// not exist is held by nobody.
DWORD winproc_holders(const WCHAR *const *paths, DWORD path_count, DWORD *pids, DWORD capacity, DWORD *out_count);

// The command line of process `pid` split into arguments by the Windows rules
// (CommandLineToArgvW), each NUL-terminated, back to back, in `buffer`. The
// text is read with NtQueryInformationProcess(ProcessCommandLineInformation)
// and needs PROCESS_QUERY_LIMITED_INFORMATION access: another account's
// process fails with ERROR_ACCESS_DENIED. *out_units receives the units used,
// or the units needed with ERROR_INSUFFICIENT_BUFFER.
DWORD winproc_arguments(DWORD pid, WCHAR *buffer, DWORD units, DWORD *out_units);

#ifdef __cplusplus
}
#endif

#endif // _WIN32
#endif // VPHONE_WINPROC_H
