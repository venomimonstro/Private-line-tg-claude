"""Regression checks for durable auto-renewal orders."""

import ast
import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "app/services/subscription_renewal.py"


class SubscriptionRenewalOrderingTests(unittest.TestCase):
    def test_order_is_committed_before_payment_is_exposed(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "auto_renew_subscriptions"
        )
        calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
        ]
        create_line = next(
            node.lineno for node in calls
            if isinstance(node.value.func, ast.Name)
            and node.value.func.id == "create_payment"
        )
        commit_lines = [
            node.lineno for node in calls
            if isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "commit"
        ]
        exposed_lines = [
            node.lineno for node in calls
            if (
                isinstance(node.value.func, ast.Name)
                and node.value.func.id == "send_stars_invoice"
            ) or (
                isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == "send_message"
            )
        ]
        self.assertTrue(commit_lines)
        self.assertTrue(exposed_lines)
        self.assertLess(create_line, min(commit_lines))
        self.assertLess(min(commit_lines), min(exposed_lines))

    def test_pending_order_check_is_subscription_scoped(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("Payment.subscription_id == sub_id", source)

    def test_overlapping_workers_lock_subscription_before_check(self):
        source = SOURCE.read_text(encoding="utf-8")
        lock_at = source.index(".with_for_update()")
        pending_check_at = source.index("Payment.subscription_id == sub_id")
        self.assertLess(lock_at, pending_check_at)


if __name__ == "__main__":
    unittest.main()
