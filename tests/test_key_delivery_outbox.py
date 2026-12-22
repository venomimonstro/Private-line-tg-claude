from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
os.environ.setdefault("ADMIN_CHAT_ID", "1")
os.environ.setdefault("ENCRYPTION_KEY", "A" * 43 + "=")
os.environ.setdefault("SECRET_KEY", "test")

from app.services.key_delivery import retry_pending_key_deliveries


class ScalarResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


def delivery(*, attempts=1):
    return SimpleNamespace(
        id=14,
        user_id=7,
        subscription_id=8,
        vpn_key_id=9,
        user=SimpleNamespace(telegram_id=7007),
        attempt_number=attempts,
        next_attempt_at=datetime.utcnow() - timedelta(minutes=1),
        delivered_at=None,
        error_msg="previous Telegram failure",
    )


class KeyDeliveryOutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_marks_existing_key_delivered(self):
        row = delivery()
        keys = [SimpleNamespace(id=9), SimpleNamespace(id=10)]
        session = SimpleNamespace(
            execute=AsyncMock(side_effect=[ScalarResult([row]), ScalarResult(keys)]),
            commit=AsyncMock(),
        )
        send = AsyncMock()

        result = await retry_pending_key_deliveries(session, send_key_callback=send)

        self.assertEqual(result, {"checked": 1, "delivered": 1, "retrying": 0, "terminal": 0})
        send.assert_awaited_once_with(7007, keys)
        self.assertIsNotNone(row.delivered_at)
        self.assertIsNone(row.next_attempt_at)
        self.assertIsNone(row.error_msg)
        session.commit.assert_awaited_once()

    async def test_failure_schedules_retry_without_rotating_key(self):
        row = delivery()
        key = SimpleNamespace(id=9)
        session = SimpleNamespace(
            execute=AsyncMock(side_effect=[ScalarResult([row]), ScalarResult([key])]),
            commit=AsyncMock(),
        )
        send = AsyncMock(side_effect=RuntimeError("Telegram unavailable"))

        result = await retry_pending_key_deliveries(session, send_key_callback=send)

        self.assertEqual(result, {"checked": 1, "delivered": 0, "retrying": 1, "terminal": 0})
        self.assertEqual(row.attempt_number, 2)
        self.assertGreater(row.next_attempt_at, datetime.utcnow())
        self.assertIsNone(row.delivered_at)
        send.assert_awaited_once_with(7007, [key])
        session.commit.assert_awaited_once()

    async def test_repeated_failure_keeps_retrying_and_alerts_admin(self):
        row = delivery(attempts=4)
        key = SimpleNamespace(id=9)
        session = SimpleNamespace(
            execute=AsyncMock(side_effect=[ScalarResult([row]), ScalarResult([key])]),
            commit=AsyncMock(),
        )
        send = AsyncMock(side_effect=RuntimeError("Telegram unavailable"))

        with patch("app.services.key_delivery.notify_admin", new=AsyncMock()) as notify:
            result = await retry_pending_key_deliveries(session, send_key_callback=send)

        self.assertEqual(result, {"checked": 1, "delivered": 0, "retrying": 1, "terminal": 0})
        self.assertEqual(row.attempt_number, 5)
        self.assertGreater(row.next_attempt_at, datetime.utcnow())
        notify.assert_awaited_once()
        session.commit.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
