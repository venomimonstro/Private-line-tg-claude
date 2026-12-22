from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import PaymentStatus, SubscriptionStatus
from app.models.payment import Payment
from app.models.subscription import Subscription
from app.models.tariff import Tariff
from app.models.user import User

logger = logging.getLogger(__name__)


async def auto_renew_subscriptions(session: AsyncSession) -> None:
    """Create renewal payments for subscriptions with auto_renew=True expiring in < 24 h."""
    threshold = datetime.utcnow() + timedelta(hours=24)
    result = await session.execute(
        select(Subscription).where(
            Subscription.auto_renew == True,  # noqa: E712
            Subscription.status.in_([SubscriptionStatus.active, SubscriptionStatus.expires_soon]),
            Subscription.expires_at <= threshold,
        )
    )
    # Keep identifiers instead of ORM objects: each per-subscription commit or
    # rollback expires loaded instances and would otherwise leave stale state.
    subscription_ids = [sub.id for sub in result.scalars().all()]

    renewed = 0
    for subscription_id in subscription_ids:
        # Serialize overlapping scheduler instances on the subscription row.
        # The pending-order check below then sees the first worker's committed
        # order before another worker can create a duplicate charge.
        sub = (await session.execute(
            select(Subscription)
            .where(Subscription.id == subscription_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if sub is None:
            continue
        sub_id = sub.id
        user_id = sub.user_id
        tariff_id = sub.tariff_id

        # A pending order for a different subscription (for example a gift)
        # must not suppress this subscription's auto-renewal.
        existing = await session.execute(
            select(Payment).where(
                Payment.user_id == user_id,
                Payment.subscription_id == sub_id,
                Payment.status == PaymentStatus.pending,
            )
        )
        if existing.scalars().first() is not None:
            continue

        tariff = await session.get(Tariff, tariff_id)
        if tariff is None:
            logger.warning("Tariff %d not found for subscription %d", tariff_id, sub_id)
            continue
        user = await session.get(User, user_id)
        if user is None or not user.telegram_id:
            logger.error("Telegram recipient missing for subscription %d", sub_id)
            continue
        telegram_id = user.telegram_id
        tariff_name = tariff.name

        try:
            from app.payments.services import create_payment
            payment, payment_result = await create_payment(user_id, tariff.slug, session)
            payment_id = payment.id
            payment_amount = float(payment.amount)
            # Persist the order before exposing a payment link or invoice.
            # Telegram Stars can be paid immediately, and the payment callback
            # must be able to find this row in its own DB session.
            await session.commit()
            renewed += 1

            # Notify user about the renewal payment
            from app.bot_instance import get_bot
            bot = get_bot()
            if bot is not None:
                text = (
                    "🔄 <b>Автопродление подписки</b>\n\n"
                    f"Тариф: {tariff_name}\n"
                    f"Сумма: {int(payment_amount)} RUB\n\n"
                )
                if payment_result.payment_url:
                    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
                    markup = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="💳 Оплатить", url=payment_result.payment_url)
                    ]])
                    text += "Оплатите для продления доступа:"
                    try:
                        await bot.send_message(
                            chat_id=telegram_id, text=text,
                            parse_mode="HTML", reply_markup=markup,
                        )
                    except Exception as exc:
                        logger.error("Failed to notify user %d about renewal: %s", user_id, exc)
                elif payment_result.display_data.get("stars_flow"):
                    from bot.handlers.stars_payment import send_stars_invoice
                    try:
                        await send_stars_invoice(
                            bot, telegram_id, payment_id, payment_amount,
                            f"Private Line — {tariff_name} (автопродление)",
                        )
                    except Exception as exc:
                        logger.error("Failed to send Stars invoice to user %d: %s", user_id, exc)
        except Exception as exc:
            await session.rollback()
            logger.error("Auto-renewal failed for subscription %d: %s", sub_id, exc)

    logger.info("Auto-renewal: created %d payment(s) for %d candidate(s)", renewed, len(subscription_ids))

