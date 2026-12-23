"""setup/lib/get-firmware.py: the restores and cloudOS images that create-vm.sh downloads."""
import contextlib
import importlib.util
import io
import os
import unittest
from unittest import mock

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "setup", "lib", "get-firmware.py")
spec = importlib.util.spec_from_file_location("get_firmware", PATH)
gf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gf)


def fw(name, url):
    return {"name": name, "url": "https://example.com/" + url}


C264, C272 = fw("cloudOS 26.4", "beta"), fw("cloudOS 27.2 (24B115)", "seed")
C264R, C266 = fw("cloudOS 26.4 (23E244)", "release"), fw("cloudOS 26.6 (23G71)", "266")
IPHONE16 = [
    {"ios": fw("iOS 26.4", "iPhone17,3_26.4_Restore.ipsw"), "recommendedCloudOS": C264, "matchingCloudOS": C264R},
    {"ios": fw("iOS 26.6", "iPhone17,3_26.6_Restore.ipsw"), "recommendedCloudOS": C264, "matchingCloudOS": C266},
    {"ios": fw("iOS 27.0.1", "iPhone17,3_27.0.1_Restore.ipsw"), "recommendedCloudOS": C272},
]
CATALOG = {"device": "iPhone17,3", "pairings": IPHONE16, "devices": [
    {"productType": "iPhone17,3", "pairings": IPHONE16},
    {"productType": "iPhone18,1", "pairings": [
        {"ios": fw("iOS 27.0.1", "iPhone18,1_27.0.1_Restore.ipsw"), "recommendedCloudOS": C272}]},
]}


class Resolve(unittest.TestCase):
    def resolve(self, *args, catalog=CATALOG):
        """(exit status, the iOS file, the cloudOS file and its URL's last part)"""
        out = io.StringIO()
        with mock.patch.object(gf, "catalog", return_value=catalog), \
                mock.patch.object(gf.sys, "argv", ["get-firmware.py", "vphone-cli", *args]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            status = gf.main()
        rows = [line.split("\t") for line in out.getvalue().splitlines()]
        return (status, rows[0][0], rows[1][0], rows[1][1].rsplit("/", 1)[-1]) if rows else (status,)

    def test_the_menus_cloudos_wins_over_the_recommendation(self):         # issue #104
        self.assertEqual(self.resolve("iPhone17,3", "27.0.1", "26.4-23E5207q"),
                         (0, "iPhone17,3_27.0.1_Restore.ipsw", "cloudOS-26.4.ipsw", "beta"))

    def test_builds_of_one_version_are_told_apart(self):
        self.assertEqual(self.resolve("iPhone17,3", "26.4", "26.4-23E244")[2:], ("cloudOS-23E244.ipsw", "release"))
        self.assertEqual(self.resolve("iPhone17,3", "26.4", "26.4-23E5207q")[2:], ("cloudOS-26.4.ipsw", "beta"))
        self.assertEqual(self.resolve("iPhone17,3", "26.6", "26.6-23G71")[2:], ("cloudOS-23G71.ipsw", "266"))

    def test_a_device_gets_its_own_ios(self):
        self.assertEqual(self.resolve("iPhone18,1", "27.0.1", "26.4-23E5207q"),
                         (0, "iPhone18,1_27.0.1_Restore.ipsw", "cloudOS-26.4.ipsw", "beta"))
        self.assertEqual(self.resolve("iPhone18,1", "26.6", "26.4-23E5207q"), (1,))    # not the iPhone 16's

    def test_no_guess_for_an_unknown_cloudos(self):
        self.assertEqual(self.resolve("iPhone17,3", "27.0.1", "26.9-23Z1"), (1,))

    def test_without_a_label_the_recommendation(self):
        self.assertEqual(self.resolve("iPhone17,3", "27.0.1")[2], "cloudOS-24B115.ipsw")

    def test_an_older_catalog_with_one_device(self):
        old = {"device": "iPhone17,3", "pairings": IPHONE16}
        self.assertEqual(self.resolve("iPhone19,4", "27.1", "26.4-23E5207q", catalog=old),
                         (0, "iPhone19,4_27.1_24A94425_Restore.ipsw", "cloudOS-26.4.ipsw", "beta"))
        self.assertEqual(self.resolve("iPhone18,1", "27.0.1", "26.4-23E5207q", catalog=old), (1,))


if __name__ == "__main__":
    unittest.main()
