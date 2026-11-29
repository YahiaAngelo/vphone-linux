#!/usr/bin/env python3
"""Exercise WinCred using only disposable targets, without ipatool or Apple login."""
import ctypes
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ipatool_credentials as credentials


@unittest.skipUnless(os.name == "nt", "Windows Credential Manager required")
class IpatoolCredentialsTest(unittest.TestCase):
    def setUp(self):
        self.target = f"Warwin/test/ipatool-keyring/{uuid4()}"
        self.enterContext(patch.object(credentials, "_TARGET", self.target))
        self.addCleanup(credentials.forget)

    def test_missing_entry(self):
        self.assertIsNone(credentials.load())
        credentials.forget()
        self.assertIsNone(credentials.load())

    def test_save_replace_and_forget(self):
        passphrase = "  café 🔑 keyring  "
        credentials.save(passphrase)
        self.assertEqual(credentials.load(), passphrase)
        self.assertEqual(credentials.load(), passphrase)
        credentials.save("replacement")
        self.assertEqual(credentials.load(), "replacement")
        credentials.forget()
        self.assertIsNone(credentials.load())

    def test_generic_local_persistence_without_account(self):
        credentials.save("disposable keyring passphrase")
        api = credentials._wincred()
        result = credentials._PCredential()
        if not api.CredReadW(self.target, 1, 0, ctypes.byref(result)):  # CRED_TYPE_GENERIC
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = result.contents
            self.assertEqual(entry.Persist, 2)  # CRED_PERSIST_LOCAL_MACHINE
            self.assertFalse(entry.UserName)
        finally:
            try:
                ctypes.memset(entry.CredentialBlob, 0, entry.CredentialBlobSize)
            finally:
                api.CredFree(result)


if __name__ == "__main__":
    unittest.main()
