from __future__ import annotations

import logging
from html import escape
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot_instance import get_bot
from app.enums import PaymentStatus, SubscriptionStatus, VpnKeyStatus
from app.models.payment import Payment
from app.models.subscription import Subscription
from app.models.tariff import Tariff
from app.models.key_delivery_log import KeyDeliveryLog
from app.models.vpn_key import VpnKey
from app.services.notification import notify_admin

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 5
RETRY_INTERVAL_MINUTES = 15


async def _log_delivery(
    session: AsyncSession,
    user_id: int,
    subscription_id: int,
    vpn_key_id: int | None,
    attempt_number: int,
    delivered_at: datetime | None,
    error_msg: str | None = None,
) -> None:
    """Create a KeyDeliveryLog entry for tracking delivery attempts."""
    log = KeyDeliveryLog(
        user_id=user_id,
        subscription_id=subscription_id,
        vpn_key_id=vpn_key_id,
        delivered_at=delivered_at,
        attempt_number=attempt_number,
        error_msg=error_msg,
        created_at=datetime.utcnow(),
    )
    session.add(log)
    try:
        await session.flush()
    except Exception as exc:
        logger.error("Failed to save KeyDeliveryLog: %s", exc)


async def enqueue_key_delivery(
    session: AsyncSession,
    *,
    user_id: int,
    subscription_id: int,
    vpn_key_id: int,
) -> bool:
    """Atomically queue delivery of the active key set after DB commit."""
    from app.models.user import User

    user = await session.get(User, user_id)
    if user is None or not user.telegram_id:
        logger.error(
            "Cannot queue VPN delivery for subscription %d: Telegram chat is missing",
            subscription_id,
        )
        try:
            await notify_admin(
                f"⚠️ VPN activated for subscription #{subscription_id}, "
                "but Telegram delivery has no user/chat ID."
            )
        except Exception:
            logger.exception("Could not notify admin about missing Telegram recipient")
        return False

    now = datetime.utcnow()
    session.add(KeyDeliveryLog(
        user_id=user_id,
        subscription_id=subscription_id,
        vpn_key_id=vpn_key_id,
        delivered_at=None,
        next_attempt_at=now,
        attempt_number=0,
        error_msg=None,
        created_at=now,
    ))
    await session.flush()
    return True


async def retry_pending_key_deliveries(
    session: AsyncSession,
    send_key_callback: object | None = None,
    *,
    limit: int = 50,
) -> dict[str, int]:
    """Retry Telegram delivery for keys that were already provisioned.

    Delivery is an outbox operation: failures never trigger VPN key rotation or
    repeat payment fulfillment. The delivery row is locked while sending so
    multiple scheduler workers cannot process the same item concurrently.
    """
    if send_key_callback is None:
        from app.services.user_notifications import send_key_to_user
        send_key_callback = send_key_to_user

    now = datetime.utcnow()
    rows = (await session.execute(
        select(KeyDeliveryLog)
        .options(selectinload(KeyDeliveryLog.user))
        .where(
            KeyDeliveryLog.vpn_key_id.is_not(None),
            KeyDeliveryLog.delivered_at.is_(None),
            KeyDeliveryLog.next_attempt_at.is_not(None),
            KeyDeliveryLog.next_attempt_at <= now,
        )
        .order_by(KeyDeliveryLog.next_attempt_at.asc(), KeyDeliveryLog.id.asc())
        .limit(max(1, min(int(limit), 200)))
        .with_for_update(skip_locked=True)
    )).scalars().all()

    result = {"checked": len(rows), "delivered": 0, "retrying": 0, "terminal": 0}

    async def mark_terminal(delivery: KeyDeliveryLog, reason: str) -> None:
        delivery.error_msg = reason[:500]
        delivery.next_attempt_at = None
        result["terminal"] += 1
        try:
            await notify_admin(
                f"⚠️ VPN key delivery for subscription #{delivery.subscription_id} "
                f"stopped: {reason[:180]}. Check the user and active keys.",
                dedupe_key=f"key-delivery-terminal-{delivery.id}",
                cooldown_seconds=86400,
            )
        except Exception:
            logger.exception("Could not notify admin about terminal key delivery %d", delivery.id)

    for delivery in rows:
        user = delivery.user
        if user is None or not user.telegram_id:
            await mark_terminal(delivery, "Telegram user/chat is missing")
            continue

        keys = (await session.execute(
            select(VpnKey)
            .where(
                VpnKey.subscription_id == delivery.subscription_id,
                VpnKey.user_id == delivery.user_id,
                VpnKey.status == VpnKeyStatus.active,
            )
            .order_by(VpnKey.id.asc())
        )).scalars().all()
        if not keys:
            await mark_terminal(delivery, "No active VPN key remains for delivery")
            continue

        try:
            await send_key_callback(user.telegram_id, keys)
        except Exception as exc:
            delivery.attempt_number += 1
            delivery.error_msg = str(exc)[:500]
            # Telegram outages can last longer than any fixed retry budget.
            # Keep the durable item pending indefinitely, with a capped backoff.
            delay_minutes = min(60, 2 ** min(delivery.attempt_number - 1, 6))
            delivery.next_attempt_at = now + timedelta(minutes=delay_minutes)
            result["retrying"] += 1
            if delivery.attempt_number == _MAX_ATTEMPTS:
                try:
                    await notify_admin(
                        f"🔴 VPN key delivery for subscription #{delivery.subscription_id} "
                        f"has failed {_MAX_ATTEMPTS} times; automatic retries continue.",
                        dedupe_key=f"key-delivery-failed-{delivery.id}",
                        cooldown_seconds=86400,
                    )
                except Exception:
                    logger.exception("Could not notify admin about failed key delivery %d", delivery.id)
            logger.warning(
                "VPN key delivery retry failed for subscription %d (attempt %d; retrying): %s",
                delivery.subscription_id, delivery.attempt_number, type(exc).__name__,
            )
        else:
            delivery.delivered_at = datetime.utcnow()
            delivery.next_attempt_at = None
            delivery.error_msg = None
            result["delivered"] += 1

    await session.commit()
    return result


async def retry_failed_activations(
    session: AsyncSession,
    send_key_callback: object | None = None,
) -> None:
    """Retry subscriptions that failed to activate. Called by scheduler."""
    pending_paid_fulfillment = select(Payment.id).where(
        Payment.subscription_id == Subscription.id,
        Payment.status == PaymentStatus.paid,
        Payment.fulfilled_at.is_(None),
    ).exists()
    eligible = (
        Subscription.status == SubscriptionStatus.activation_error,
        Subscription.activation_attempts < _MAX_ATTEMPTS,
        ~pending_paid_fulfillment,
    )
    subscription_ids = (await session.execute(
        select(Subscription.id).where(*eligible)
    )).scalars().all()

    for subscription_id in subscription_ids:
        # Paid-order recovery owns activation and marks fulfillment in the
        # same transaction. Recheck under lock before retrying other sources.
        sub = await session.scalar(
            select(Subscription)
            .options(selectinload(Subscription.tariff))
            .where(Subscription.id == subscription_id, *eligible)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if sub is None:
            continue
        tariff: Tariff | None = sub.tariff
        if tariff is None:
            logger.error("Tariff %d not found for subscription %d", sub.tariff_id, sub.id)
            continue

        from app.services.subscription import activate_subscription
        logger.info(
            "Retrying activation for subscription %d (attempt %d/%d)",
            sub.id, sub.activation_attempts + 1, _MAX_ATTEMPTS,
        )

        vpn_key = await activate_subscription(sub, tariff, session, send_key_callback=send_key_callback)
        if vpn_key is not None:
            logger.info("Subscription %d activated on retry %d", sub.id, sub.activation_attempts)
            bot = get_bot()
            if send_key_callback is None and bot is not None:
                try:
                    from app.services.vpn_key import get_client_access_url
                    from app.config import settings
                    from app.vpn.https_fallback import preferred_client_link
                    url = preferred_client_link(
                        get_client_access_url(vpn_key), settings.CONTROL_PLANE_PUBLIC_URL
                    )
                    from app.models.user import User
                    user = await session.get(User, sub.user_id)
                    if user is None or not user.telegram_id:
                        raise RuntimeError(f"Telegram ID missing for user {sub.user_id}")
                    await bot.send_message(
                        chat_id=user.telegram_id,
                        text=(
                            "✅ Ваш персональный ключ доступа готов!\n\n"
                            f"<code>{escape(url)}</code>\n\n"
                            "Скопируйте ключ и добавьте его в приложение."
                        ),
                        parse_mode="HTML",
                    )
                    await _log_delivery(
                        session=session,
                        user_id=sub.user_id,
                        subscription_id=sub.id,
                        vpn_key_id=vpn_key.id,
                        attempt_number=sub.activation_attempts,
                        delivered_at=datetime.utcnow(),
                    )
                except Exception as exc:
                    logger.error("Failed to send key to user %s: %s", sub.user_id, exc)
                    await _log_delivery(
                        session=session,
                        user_id=sub.user_id,
                        subscription_id=sub.id,
                        vpn_key_id=vpn_key.id,
                        attempt_number=sub.activation_attempts,
                        delivered_at=None,
                        error_msg=str(exc)[:500],
                    )
        else:
            sub.last_activation_error = f"Retry {sub.activation_attempts} failed at {datetime.utcnow().isoformat()}"
            if sub.activation_attempts >= _MAX_ATTEMPTS:
                await notify_admin(
                    f"🔴 Подписка #{sub.id} (пользователь {sub.user_id}) "
                    f"не активирована после {_MAX_ATTEMPTS} попыток. "
                    f"Требуется ручное вмешательство."
                )
            await _log_delivery(
                session=session,
                user_id=sub.user_id,
                subscription_id=sub.id,
                vpn_key_id=None,
                attempt_number=sub.activation_attempts,
                delivered_at=None,
                error_msg=sub.last_activation_error,
            )

    await session.commit()
