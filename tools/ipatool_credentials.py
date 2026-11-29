"""Windows Credential Manager storage for the ipatool file-keyring passphrase only."""
import ctypes
from ctypes import wintypes
from functools import cache
import os

_TARGET = "Warwin/ipatool/file-keyring-passphrase"
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2   # Same Windows user and PC, across logon sessions.
_ERROR_NOT_FOUND = 1168
_MAX_BLOB_SIZE = 5 * 512
_WCHAR_SIZE = ctypes.sizeof(ctypes.c_wchar)


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_PCredential = ctypes.POINTER(_Credential)


@cache
def _wincred():
    if os.name != "nt":
        raise OSError("Windows Credential Manager is only available on Windows")
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredReadW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_PCredential),
    )
    api.CredReadW.restype = wintypes.BOOL
    api.CredWriteW.argtypes = (_PCredential, wintypes.DWORD)
    api.CredWriteW.restype = wintypes.BOOL
    api.CredDeleteW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
    api.CredDeleteW.restype = wintypes.BOOL
    api.CredFree.argtypes = (ctypes.c_void_p,)
    api.CredFree.restype = None
    return api


def load() -> str | None:
    """Read the saved passphrase, or return None if it was not saved."""
    api = _wincred()
    result = _PCredential()
    if not api.CredReadW(_TARGET, _CRED_TYPE_GENERIC, 0, ctypes.byref(result)):
        error = ctypes.get_last_error()
        if error == _ERROR_NOT_FOUND:
            return None
        raise ctypes.WinError(error)

    try:
        credential = result.contents
        blob = credential.CredentialBlob
        size = credential.CredentialBlobSize
        if not size:
            return ""
        if not blob:
            raise OSError("Invalid ipatool keyring credential data")
        try:
            if size % _WCHAR_SIZE:
                raise OSError("Invalid ipatool keyring credential data")
            return ctypes.wstring_at(blob, size // _WCHAR_SIZE)
        finally:
            ctypes.memset(blob, 0, size)
    finally:
        api.CredFree(result)


def save(passphrase: str) -> None:
    """Store only the local keyring passphrase, for this Windows user and PC."""
    api = _wincred()
    # Store UTF-16 without its terminator, in a mutable buffer we can clear.
    units = sum(2 if ord(char) > 0xFFFF else 1 for char in passphrase)
    size = units * _WCHAR_SIZE
    if size > _MAX_BLOB_SIZE:
        raise OSError("ipatool keyring passphrase exceeds the Windows Credential Manager limit")
    buffer = (ctypes.c_wchar * (units + 1))()
    address = ctypes.addressof(buffer)
    try:
        buffer.value = passphrase
        credential = _Credential(
            Type=_CRED_TYPE_GENERIC,
            TargetName=_TARGET,
            CredentialBlobSize=size,
            CredentialBlob=address,
            Persist=_CRED_PERSIST_LOCAL_MACHINE,
        )
        if not api.CredWriteW(ctypes.byref(credential), 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        ctypes.memset(address, 0, ctypes.sizeof(buffer))


def forget() -> None:
    """Remove the saved passphrase if present."""
    if not _wincred().CredDeleteW(_TARGET, _CRED_TYPE_GENERIC, 0):
        error = ctypes.get_last_error()
        if error != _ERROR_NOT_FOUND:
            raise ctypes.WinError(error)
