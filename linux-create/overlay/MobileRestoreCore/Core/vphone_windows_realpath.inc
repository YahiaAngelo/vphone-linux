/* Included by common.c in the Windows realpath fallback. Match the paths
 * opened by the Windows CRT, and return the actual target of aliases. */
#if defined(_WIN32)
#include <limits.h>

static char *vphone_windows_realpath(const char *filename, char *resolved_name)
{
    HANDLE file = CreateFileA(filename, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (file == INVALID_HANDLE_VALUE) {
        DWORD error = GetLastError();
        if (error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND)
            errno = ENOENT;
        else if (error == ERROR_ACCESS_DENIED || error == ERROR_SHARING_VIOLATION)
            errno = EACCES;
        else
            errno = EIO;
        return NULL;
    }
    DWORD size = GetFinalPathNameByHandleA(file, resolved_name, PATH_MAX + 1,
                                          FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    CloseHandle(file);
    if (size && size <= PATH_MAX)
        return resolved_name;
    errno = size ? ENAMETOOLONG : EIO;
    return NULL;
}
#endif
