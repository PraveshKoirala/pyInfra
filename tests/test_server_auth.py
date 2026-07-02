# FROZEN
"""Bearer-token auth for the admin and metrics HTTP servers."""
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pyInfra import Infra
from pyInfra.admin_server import bearer_authorized


def _get(url: str, token: str | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(url)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


class BearerHelperTests(unittest.TestCase):
    def test_bearer_authorized(self):
        self.assertTrue(bearer_authorized("Bearer s3cret", "s3cret"))
        self.assertTrue(bearer_authorized("bearer s3cret", "s3cret"))
        self.assertFalse(bearer_authorized("Bearer wrong", "s3cret"))
        self.assertFalse(bearer_authorized("Basic s3cret", "s3cret"))
        self.assertFalse(bearer_authorized("Bearer", "s3cret"))
        self.assertFalse(bearer_authorized("", "s3cret"))
        self.assertFalse(bearer_authorized(None, "s3cret"))


class AdminServerAuthTests(unittest.TestCase):
    def test_token_enforced_on_all_routes(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.start_admin_server(host="127.0.0.1", port=0, token="s3cret")
            port = infra._admin_server._port
            base = f"http://127.0.0.1:{port}"

            for path in ("/", "/health", "/snapshot", "/queues"):
                status, _ = _get(base + path)
                self.assertEqual(status, 401, f"{path} served without token")

            status, body = _get(base + "/health", token="s3cret")
            self.assertEqual(status, 200)
            self.assertIn(b"status", body)

            status, _ = _get(base + "/health", token="wrong")
            self.assertEqual(status, 401)
            infra.close()

    def test_no_token_preserves_open_access(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.start_admin_server(host="127.0.0.1", port=0)
            port = infra._admin_server._port
            status, _ = _get(f"http://127.0.0.1:{port}/health")
            self.assertEqual(status, 200)
            infra.close()


class MetricsServerAuthTests(unittest.TestCase):
    def test_token_enforced(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.start_metrics_server(host="127.0.0.1", port=0, token="s3cret")
            port = infra._metrics_server._port
            base = f"http://127.0.0.1:{port}"

            status, _ = _get(base + "/metrics")
            self.assertEqual(status, 401)

            status, body = _get(base + "/metrics", token="s3cret")
            self.assertEqual(status, 200)
            self.assertIn(b"pyinfra", body)
            infra.close()


if __name__ == "__main__":
    unittest.main()
