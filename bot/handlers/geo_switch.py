"""Customer selection among verified dedicated VPN nodes."""
from __future__ import annotations

import logging
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.database import async_session_maker
from app.enums import VpnKeyStatus, VpnServerStatus
from app.models.vpn_key import VpnKey
from app.models.vpn_server import VpnServer
from app.models.user import User
from app.services.node_selection import node_is_ready, rank_nodes
from app.services.server_access import ServerSelectionError, add_subscription_server_key
from app.services.vpn_key import get_client_access_url
from bot.handlers.access import _client_url, _get_active_subscription

logger = logging.getLogger(__name__)
router = Router(name="geo_switch")


@router.message(Command("servers"))
@router.message(F.text == "🌍 Серверы")
async def cmd_servers(message: Message, db_user: User) -> None:
    text, keyboard = await _server_menu(db_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)


async def _server_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    sub, active_keys, _ = await _get_active_subscription(user_id)
    existing = {key.server_id for key in active_keys}
    async with async_session_maker() as session:
        servers = (await session.execute(
            select(VpnServer)
            .where(
                VpnServer.status != VpnServerStatus.disabled,
                VpnServer.provider != "private-line-primary",
            )
            .order_by(VpnServer.country.asc(), VpnServer.id.asc())
        )).scalars().all()
        servers = [
            server for server in servers
            if server.id in existing or (
                node_is_ready(server)
                and (not server.max_users or server.current_users < server.max_users)
            )
        ]

    if not servers:
        return "Доступных VPN-нод пока нет.", None
    if sub is None:
        countries = sorted({f"{server.flag_emoji or '🌍'} {server.country}" for server in servers})
        return (
            "🌍 <b>Доступные страны</b>\n\n"
            + "\n".join(escape(country) for country in countries)
            + "\n\nПосле покупки подписки здесь можно выбрать сервер.",
            None,
        )

    rows = [[InlineKeyboardButton(
        text=(f"{'✅' if server.id in existing else '➕'} "
              f"{server.flag_emoji or '🌍'} {server.country} · {server.name}"),
        callback_data=f"choose_server:{server.id}",
    )] for server in servers]
    rows.insert(0, [InlineKeyboardButton(text="⚡ Подобрать сервер", callback_data="choose_server:auto")])
    return (
        "🌍 <b>Выберите VPN-сервер</b>\n\n"
        "✅ Ваш ключ  •  ➕ Добавить сервер\n"
        "При добавлении сервера существующие ключи сохраняются.",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data == "geo_switch")
async def on_geo_switch_start(callback: CallbackQuery, db_user: User) -> None:
    text, keyboard = await _server_menu(db_user.id)
    await callback.message.answer(text, parse_mode="HTML", reply_markup=keyboard)
    await callback.answer()


@router.callback_query(F.data.startswith("choose_server:"))
async def on_choose_server(callback: CallbackQuery, db_user: User) -> None:
    try:
        choice = (callback.data or "").split(":", 1)[1]
        server_id = 0 if choice == "auto" else int(choice)
        if choice != "auto" and server_id <= 0:
            raise ValueError()
    except (IndexError, ValueError):
        await callback.answer("Некорректный сервер.", show_alert=True)
        return

    sub, _, _ = await _get_active_subscription(db_user.id)
    if sub is None:
        await callback.answer("Нет активной подписки.", show_alert=True)
        return

    await callback.answer("Подбираем VPN-сервер…" if choice == "auto" else "Получаем ключ…")
    try:
        candidate_ids = (
            await _ranked_server_ids(db_user.id, sub.id)
            if choice == "auto" else [server_id]
        )
        if not candidate_ids:
            raise ServerSelectionError("Нет доступного VPN-сервера. Попробуйте позже.")
        for candidate_id in candidate_ids:
            server_id = candidate_id
            try:
                link, display, created = await _get_server_key(db_user.id, sub.id, server_id)
                break
            except ServerSelectionError:
                if choice != "auto" or server_id == candidate_ids[-1]:
                    raise
                logger.info("Skipping unavailable VPN node %s during automatic selection", server_id)
    except ServerSelectionError as exc:
        await callback.message.answer(escape(str(exc)[:180]), parse_mode="HTML")
        return
    except Exception as exc:
        logger.exception("Node selection failed for user=%s node=%s", db_user.id, server_id)
        await callback.message.answer("Не удалось подключить ноду. Существующие VPN-ключи сохранены.")
        return

    await callback.message.answer(
        f"{'✅ Сервер добавлен' if created else '✅ Ваш существующий ключ'}: <b>{display}</b>\n\n"
        f"<code>{escape(link)}</code>\n\n"
        "Импортируйте ссылку в Hiddify, v2rayNG, Streisand или V2Box.\n"
        "Название профиля: <b>Private Line VPN</b>.",
        parse_mode="HTML",
    )


async def _ranked_server_ids(user_id: int, subscription_id: int) -> list[int]:
    async with async_session_maker() as session:
        candidates = (await session.execute(select(VpnServer).where(
            VpnServer.status == VpnServerStatus.active,
            VpnServer.is_selectable.is_(True),
            VpnServer.provider != "private-line-primary",
        ))).scalars().all()
        owned = set((await session.execute(select(VpnKey.server_id).where(
            VpnKey.user_id == user_id,
            VpnKey.subscription_id == subscription_id,
            VpnKey.status == VpnKeyStatus.active,
        ))).scalars().all())
    ranked = await rank_nodes([
        server for server in candidates
        if server.id in owned or not server.max_users or server.current_users < server.max_users
    ])
    return [server.id for server, latency in ranked if latency is not None]


async def _get_server_key(user_id: int, subscription_id: int, server_id: int) -> tuple[str, str, bool]:
    async with async_session_maker() as session:
        key, created = await add_subscription_server_key(
            session, user_id=user_id, subscription_id=subscription_id, server_id=server_id,
        )
        link = _client_url(get_client_access_url(key))
        server = await session.get(VpnServer, key.server_id)
        display = escape(server.name if server else "VPN")
        await session.commit()
        return link, display, created


@router.callback_query(F.data.startswith("geo_view:"))
async def on_geo_view_key(callback: CallbackQuery, db_user: User) -> None:
    try:
        key_id = int((callback.data or "").split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    _, keys, _ = await _get_active_subscription(db_user.id)
    key = next((k for k in keys if k.id == key_id), None)
    if key is None:
        await callback.answer("Ключ не найден.", show_alert=True)
        return
    try:
        link = _client_url(get_client_access_url(key))
    except Exception:
        await callback.answer("Некорректный VPN-ключ.", show_alert=True)
        return
    await callback.message.answer(
        f"🔑 <b>Private Line VPN</b>\n\n<code>{escape(link)}</code>",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "back_to_access")
async def on_back_to_access(callback: CallbackQuery) -> None:
    await callback.message.delete()
    await callback.answer()
