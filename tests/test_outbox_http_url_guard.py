# FROZEN
"""The built-in outbox HTTP delivery must refuse non-HTTP(S) URLs.

urllib.request.urlopen opens file:// and ftp:// URLs, so before this guard a
crafted or imported outbox payload could read local files during "delivery".
"""
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
from pathlib import Path

from pyInfra import Infra


class OutboxHttpUrlGuardTests(unittest.TestCase):
    def test_enqueue_rejects_non_http_schemes(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            for url in ("file:///etc/passwd", "ftp://host/x", "gopher://host", ""):
                with self.assertRaises(ValueError):
                    infra.outbox.enqueue_http("GET", url)
            infra.close()

    def test_delivery_handler_rejects_non_http_schemes(self):
        """The handler is the security boundary: items can arrive via raw
        enqueue or import_records without going through outbox.http()."""
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.outbox._register_http_worker()
            handler = infra.outbox._workers["__http__"]
            item_id = infra.outbox.enqueue(
                "__http__",
                {"method": "GET", "url": "file:///etc/passwd"},
            )
            item = infra.outbox.get(item_id)
            with self.assertRaises(ValueError):
                handler(item)
            infra.close()

    def test_enqueue_accepts_http_and_https(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            self.assertTrue(infra.outbox.enqueue_http("GET", "https://example.com/hook"))
            self.assertTrue(infra.outbox.enqueue_http("GET", "http://example.com/hook"))
            infra.close()


if __name__ == "__main__":
    unittest.main()
