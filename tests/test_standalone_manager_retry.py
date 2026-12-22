"""Regression checks for the SSH node manager used in production."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from scripts import direct_xray_node as manager


class StandaloneManagerRetryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data = Path(directory.name)
        state = data / "state.json"
        state.write_text(json.dumps({
            "host": "vpn.example.test", "port": 443, "sni": "example.test",
            "target": "example.test:443", "private_key": "test-private",
            "public_key": "test-public", "short_id": "1234", "users": {},
        }))
        applier = patch.object(
            manager, "apply_state",
            side_effect=lambda old, new: manager.atomic(state, json.dumps(new)),
        )
        self.addCleanup(applier.stop)
        applier.start()
        paths = patch.multiple(manager, DATA=data, STATE=state, LOCK=data / "lock")
        self.addCleanup(paths.stop)
        paths.start()

    def call(self, *args):
        output = io.StringIO()
        with patch("sys.argv", ["manage.py", *args]), redirect_stdout(output):
            manager.main()
        return json.loads(output.getvalue())

    def test_retry_after_lost_ssh_response_preserves_the_live_uuid(self):
        first_uuid = str(uuid4())
        self.call("add", "u1s2", first_uuid)
        retried = self.call("add", "u1s2", str(uuid4()))
        self.assertEqual(retried["uuid"], first_uuid)
        self.assertEqual(urlsplit(retried["url"]).username, first_uuid)

    def test_delayed_remove_of_old_name_keeps_replacement(self):
        self.call("add", "u1s2", str(uuid4()))
        new_uuid = str(uuid4())
        self.call("add", "u1s2-k8", new_uuid)
        self.call("remove", "u1s2")
        self.call("remove", "u1s2")
        self.assertEqual(self.call("get", "u1s2-k8")["uuid"], new_uuid)
