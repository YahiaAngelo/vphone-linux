// vphone-windows: the POSIX stat view `cfw install` reads off a confined
// directory. On Windows, VPhoneConfinedDirectory.status()/metadata() return
// VPhoneWindowsFileStatus; a remote (SFTP) entry carries the guest's real
// st_mode, owner and group in `posix`, and a local one has only its kind and
// Win32 attributes. These members give the installer's `st_*` reads their
// meaning on both.
#if os(Windows)
import VLDarwin
import VPhoneCoreKit

typealias nlink_t = UInt32

// The POSIX file type bits as mode_t. The Universal CRT's S_IF* macros are
// Int32 and it has no S_IFLNK; these shadow them in this module.
let S_IFMT: mode_t = 0o170000
let S_IFDIR: mode_t = 0o040000
let S_IFREG: mode_t = 0o100000
let S_IFLNK: mode_t = 0o120000

extension VPhoneWindowsFileStatus {
    /// The guest's full st_mode for a remote entry; for a local one, the type
    /// from `kind` and 0o755/0o644 (0o555/0o444 when read-only).
    var st_mode: mode_t {
        if let permissions = posix?.permissions {
            return permissions
        }
        let readOnly = attributes & 0x1 != 0 // FILE_ATTRIBUTE_READONLY
        switch kind {
        case .directory:
            return S_IFDIR | (readOnly ? 0o555 : 0o755)
        case .regular:
            return S_IFREG | (readOnly ? 0o444 : 0o644)
        case .reparsePoint:
            return S_IFLNK | 0o777
        case let .special(type):
            return type & S_IFMT
        }
    }

    /// The owner for a remote entry; a local file belongs to this user, who
    /// is never the POSIX superuser (Support/WindowsPrivilege.swift).
    var st_uid: uid_t { posix?.uid ?? windowsNonSuperuserID }
    var st_gid: gid_t { posix?.gid ?? windowsNonSuperuserID }

    /// SFTP v3 reports no link count, so a remote entry counts as one link.
    var st_nlink: nlink_t { posix != nil ? 1 : linkCount }
}
#endif
