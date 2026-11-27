// vphone-windows: the POSIX identity calls vphone-cli makes, with the same
// Windows meaning as FirmwarePatcher's Support/WindowsPrivilege.swift.
// vphone-cli asks `geteuid() == 0` only to decide whether root-only host work
// may run (mounting APFS images, `cfw install`, recording for a sudo user). A
// Windows process can do none of that, so it is never the POSIX superuser:
// the IDs below are a fixed non-zero value, and every ownership change fails
// with ENOSYS instead of pretending.
#if os(Windows)
import VLDarwin

/// Not 0, and not an ID any POSIX system hands out (it is `(uid_t)-2`'s
/// neighbour, below the `-1` "no change" value chown reserves).
let windowsNonSuperuserID: uid_t = 0xFFFF_FFFD

func geteuid() -> uid_t { windowsNonSuperuserID }
func getuid() -> uid_t { windowsNonSuperuserID }
func getgid() -> gid_t { windowsNonSuperuserID }

func chown(_ path: UnsafePointer<CChar>, _ owner: uid_t, _ group: gid_t) -> Int32 {
    _set_errno(ENOSYS)
    return -1
}

func lchown(_ path: UnsafePointer<CChar>, _ owner: uid_t, _ group: gid_t) -> Int32 {
    _set_errno(ENOSYS)
    return -1
}
#endif
