from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, MenuButtonCommands
from aiogram.fsm.storage.memory import MemoryStorage

from app.bot_instance import set_bot
from app.config import settings
from bot.handlers import access, geo_switch, help, mykey, my_payments, payment, plans, referral, refund, rules, start, support, tickets
from bot.handlers import onboarding, payment_status, portal_link, qr_key, referral_withdraw, speed_test, stars_payment
from bot.middleware.user_activity import UserActivityMiddleware

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


async def main() -> None:
    bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    set_bot(bot)

    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="menu", description="Показать меню"),
            BotCommand(command="my_access", description="Мой доступ"),
            BotCommand(command="mykey", description="Мой VPN-ключ"),
            BotCommand(command="help", description="Помощь"),
        ])
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as exc:
        # Telegram command metadata is convenience UI only. It must never stop
        # polling or payments when Telegram temporarily rejects this request.
        logger.warning("Could not refresh Telegram command menu: %s", exc)

    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)

    dp.message.middleware(UserActivityMiddleware())
    dp.callback_query.middleware(UserActivityMiddleware())

    dp.include_router(start.router)
    dp.include_router(rules.router)
    dp.include_router(plans.router)
    dp.include_router(access.router)
    dp.include_router(mykey.router)
    dp.include_router(geo_switch.router)
    dp.include_router(payment.router)
    dp.include_router(my_payments.router)
    dp.include_router(referral.router)
    dp.include_router(referral_withdraw.router)
    dp.include_router(refund.router)
    dp.include_router(tickets.router)
    dp.include_router(support.router)
    dp.include_router(qr_key.router)
    dp.include_router(help.router)
    dp.include_router(stars_payment.router)
    dp.include_router(portal_link.router)
    dp.include_router(onboarding.router)
    dp.include_router(payment_status.router)
    dp.include_router(speed_test.router)

    async def shutdown(bot: Bot) -> None:
        logger.info("Shutting down...")
        await bot.session.close()
        from app.payments.registry import close_all
        await close_all()

    logger.info("Starting Private Line bot...")
    scheduler = None
    try:
        from scheduler.tasks import create_scheduler
        scheduler = create_scheduler()
        scheduler.start()
        logger.info("Scheduler started")
    except Exception:
        # Payment recovery, VPN-key delivery retries, expiry and pending remote
        # operations are required for a safe service. Do not accept new payments
        # in a bot process that cannot run those durable recovery jobs.
        logger.critical(
            "Scheduler startup failed; refusing degraded bot startup",
            exc_info=True,
        )
        await bot.session.close()
        raise

    logger.info("Starting Telegram polling...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        await shutdown(bot)


if __name__ == "__main__":
    asyncio.run(main())
