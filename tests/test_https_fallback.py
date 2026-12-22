"""The reserve profile is only published for paid UUIDs after a real gate."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.vpn import https_fallback as fallback


class HttpsFallbackTests(unittest.TestCase):
    def test_install_and_update_paths_use_main_and_create_relay_bind(self):
        root = Path(__file__).resolve().parents[1]
        updater = (root / "update.sh").read_text(encoding="utf-8")
        installer = (root / "install_main.sh").read_text(encoding="utf-8")
        deploy = (root / "scripts" / "deploy_low_memory.sh").read_text(encoding="utf-8")
        layout = (root / "scripts" / "validate_install_layout.sh").read_text(encoding="utf-8")
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        install_doc = (root / "INSTALL.md").read_text(encoding="utf-8")

        self.assertIn('BRANCH="${PRIVATE_LINE_BRANCH:-main}"', updater)
        self.assertIn("--branch main", install_doc)
        self.assertIn("source: ./data/vpn_relay", compose)
        self.assertIn("data/vpn_relay", installer)
        self.assertIn("mkdir -p data/vpn_relay", deploy)
        self.assertIn("data/vpn_relay", layout)
        self.assertIn("scripts/init_db.py", install_doc)
        self.assertIn("scripts/setup_admin.py", install_doc)

    def test_public_certificate_identity_and_paid_user_gate(self):
        primary = "vless://11111111-2222-4333-8444-555555555555@185.236.25.152:443"
        with tempfile.TemporaryDirectory() as folder, patch.object(fallback, "RELAY_DIR", Path(folder)):
            self.assertIsNone(fallback.published_fallback(primary, "https://194.146.223.104"))
            config = {"inbounds": [{"settings": {"clients": [{
                "id": "11111111-2222-4333-8444-555555555555"}]}}]}
            (Path(folder) / "config.json").write_text(json.dumps(config))
            (Path(folder) / "healthy").touch()
            link = fallback.published_fallback(primary, "https://194.146.223.104")
            self.assertIn("@194.146.223.104:443", link)
            self.assertIn("security=tls", link)
            self.assertIn("type=ws", link)
            self.assertIn("sni=194.146.223.104", link)
            self.assertIn("alpn=http%2F1.1", link)
            self.assertIn("path=%2Fvpn-tunnel", link)
            self.assertNotIn("flow=xtls-rprx-vision", link)
            self.assertIsNone(fallback.published_fallback(
                primary.replace("11111111", "99999999"), "https://194.146.223.104"))
            (Path(folder) / "healthy").unlink()
            self.assertIsNone(fallback.published_fallback(primary, "https://194.146.223.104"))

    def test_preferred_link_never_publishes_two_competing_profiles(self):
        primary = "vless://11111111-2222-4333-8444-555555555555@185.236.25.152:443"
        with tempfile.TemporaryDirectory() as folder, patch.object(fallback, "RELAY_DIR", Path(folder)):
            self.assertEqual(fallback.preferred_client_link(primary, "https://194.146.223.104"), primary)
            config = {"inbounds": [{"settings": {"clients": [{
                "id": "11111111-2222-4333-8444-555555555555"}]}}]}
            (Path(folder) / "config.json").write_text(json.dumps(config))
            (Path(folder) / "healthy").touch()
            preferred = fallback.preferred_client_link(primary, "https://194.146.223.104")
            self.assertIn("@194.146.223.104:443", preferred)
            self.assertNotEqual(preferred, primary)

    def test_stale_e2e_marker_never_advertises_fallback(self):
        primary = "vless://11111111-2222-4333-8444-555555555555@185.236.25.152:443"
        with tempfile.TemporaryDirectory() as folder, patch.object(fallback, "RELAY_DIR", Path(folder)):
            config = {"inbounds": [{"settings": {"clients": [{
                "id": "11111111-2222-4333-8444-555555555555"}]}}]}
            (Path(folder) / "config.json").write_text(json.dumps(config))
            marker = Path(folder) / "healthy"
            marker.touch()
            os.utime(marker, (time.time() - fallback.HEALTH_MAX_AGE_SECONDS - 1,) * 2)
            self.assertIsNone(fallback.published_fallback(primary, "https://194.146.223.104"))

    def test_relay_credential_stable_and_separate_per_node(self):
        a = fallback.relay_uuid("test-secret", 1)
        self.assertEqual(a, fallback.relay_uuid("test-secret", 1))
        self.assertNotEqual(a, fallback.relay_uuid("test-secret", 2))
        self.assertNotEqual(a, "11111111-2222-4333-8444-555555555555")

    def test_invalid_public_url_is_never_advertised(self):
        primary = "vless://11111111-2222-4333-8444-555555555555@185.236.25.152:443"
        with self.assertRaises(ValueError):
            fallback.fallback_link(primary, "http://194.146.223.104")


if __name__ == "__main__":
    unittest.main()

