"""Regression guard for node capacity after refund revocation."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class RefundCapacityTests(unittest.TestCase):
    def test_refund_does_not_decrement_after_disable_recounts_capacity(self):
        refund = (ROOT / "app" / "services" / "refund.py").read_text(encoding="utf-8")
        vpn_key = (ROOT / "app" / "services" / "vpn_key.py").read_text(encoding="utf-8")
        start = refund.index("async def process_refund")
        block = refund[start:]
        self.assertIn("vpn_key_service.disable_vpn_key(", block)
        self.assertNotIn("server.current_users =", block)
        disable_start = vpn_key.index("async def disable_vpn_key")
        disable_end = vpn_key.index("async def reissue_vpn_key", disable_start)
        disable_block = vpn_key[disable_start:disable_end]
        self.assertIn("server.current_users = int(active_count or 0)", disable_block)


if __name__ == "__main__":
    unittest.main()
