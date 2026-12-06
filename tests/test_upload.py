"""Tests for sending an export from a browser (upload.Receiver) and Import's dialog for it.

python -m unittest discover tests
"""

import os
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
for name in ("xbmc", "xbmcaddon", "xbmcgui", "xbmcplugin", "xbmcvfs"):
    sys.modules.setdefault(name, mock.MagicMock())

from resources.lib import common, import_ui, upload  # noqa: E402

NETFLIX = b'\xef\xbb\xbfTitle,Date\n"Sahara","11/28/26"\n'


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.receiver = upload.Receiver(port=0, accept=[".csv", ".json", ".zip"], max_bytes=1000).start()
        self.addCleanup(self.receiver.stop)
        self.base = "http://127.0.0.1:{}/".format(self.receiver.port)

    def request(self, path, data=None, name="export.csv"):
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"X-File-Name": urllib.parse.quote(name)} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read()

    def test_page_only_at_its_code(self):
        status, body = self.request(self.receiver.code)
        self.assertEqual(status, 200)
        self.assertIn(b'accept=".csv,.json,.zip"', body)
        self.assertIn(b".csv, .json or .zip file", body)
        self.assertEqual(self.request("")[0], 404)
        self.assertEqual(self.request("wrong1", b"x")[0], 404)
        self.assertIsNone(self.receiver.received)

    def test_receives_the_first_file(self):
        status, _ = self.request(self.receiver.code, NETFLIX, "../My Viewing History.csv")
        self.assertEqual(status, 200)
        self.assertTrue(self.receiver.arrived.is_set())
        self.assertEqual(self.receiver.received, ("My Viewing History.csv", NETFLIX))
        self.assertEqual(self.request(self.receiver.code, b"other")[0], 409)
        self.assertEqual(self.receiver.received[1], NETFLIX)

    def test_too_big(self):
        self.assertEqual(self.request(self.receiver.code, b"x" * 1001)[0], 413)
        self.assertIsNone(self.receiver.received)

    def test_taken_port_falls_back(self):
        other = upload.Receiver(port=self.receiver.port).start()
        self.addCleanup(other.stop)
        self.assertNotEqual(other.port, self.receiver.port)

    def test_codes(self):
        codes = {upload.new_code() for _ in range(50)}
        self.assertEqual(len(codes), 50)
        self.assertTrue(all(len(c) == upload.CODE_LENGTH and set(c) <= set(upload.CODE_LETTERS) for c in codes))


class ImportDialogTest(unittest.TestCase):
    def setUp(self):
        self.kodi, self.gui = mock.MagicMock(), mock.MagicMock()
        self.kodi.getInfoLabel.return_value = "192.168.1.5"
        self.kodi.Monitor.return_value.abortRequested.return_value = False
        self.progress = self.gui.DialogProgress.return_value
        self.progress.iscanceled.return_value = False
        self.address = "192.168.1.5"
        for patch in (mock.patch.object(import_ui, "xbmc", self.kodi),
                      mock.patch.object(common, "network_address", lambda: self.address),
                      mock.patch.object(import_ui, "xbmcgui", self.gui),
                      mock.patch.object(upload, "PORT", 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_sent_from_a_browser(self):
        sent = []

        def send(*args):  # the phone, once the address is shown
            if not sent:
                url = self.progress.create.call_args[0][1].split("[B]")[1].split("[/B]")[0]
                sent.append(url)
                url = url.replace("192.168.1.5", "127.0.0.1")
                req = urllib.request.Request(url, data=NETFLIX, headers={"X-File-Name": "NetflixViewingHistory.csv"})
                threading.Thread(target=lambda: urllib.request.urlopen(req, timeout=5).close()).start()
            return False
        self.kodi.Monitor.return_value.waitForAbort.side_effect = lambda *a: send() or __import__("time").sleep(0.05)
        where, text = import_ui._receive([".csv"])
        self.assertTrue(sent[0].startswith("http://192.168.1.5:"))
        self.assertEqual(where, "sent from a browser: NetflixViewingHistory.csv")
        self.assertTrue(text.startswith("Title,Date"))
        self.progress.close.assert_called_once()

    def test_cancelled(self):
        self.progress.iscanceled.return_value = True
        self.assertIsNone(import_ui._receive([".csv"]))
        self.progress.close.assert_called_once()

    def test_no_network(self):
        self.address = ""
        with self.assertRaises(ValueError):
            import_ui._receive([".csv"])


class NetworkAddressTest(unittest.TestCase):
    def address(self, routed, label):
        with mock.patch.object(common, "_routed_address", lambda: routed), \
                mock.patch.object(common.xbmc, "getInfoLabel", lambda name: label):
            return common.network_address()

    def test_kodi_busy(self):
        self.assertEqual(self.address("192.168.1.239", "Busy"), "192.168.1.239")
        self.assertEqual(self.address("", "Busy"), "")
        self.assertEqual(self.address("", "192.168.1.7"), "192.168.1.7")
        self.assertEqual(self.address("", "127.0.0.1"), "")

    def test_routed(self):
        address = common._routed_address()
        self.assertTrue(address == "" or common._IPV4.match(address))
        self.assertFalse(address.startswith("127."))


if __name__ == "__main__":
    unittest.main()
