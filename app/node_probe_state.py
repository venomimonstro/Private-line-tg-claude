"""Persist the result of an external VPN tunnel probe.

This module is intentionally tiny: shell acceptance gates perform the real
Xray/HTTPS probe, while this command only changes admission state. Existing
customer credentials are never deleted or rotated.

Failure => stop assigning NEW subscriptions to the node, but keep the node
record available so existing customers can still retrieve their already-issued
profiles while an operator repairs it.
Success => publish the node again only after the external acceptance gate has
completed.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

from sqlalchemy import select

from app.database import async_session_maker
from app.enums import VpnServerStatus
from app.models.vpn_server import VpnServer
from app.services.vpn_key import _server_protocol


async def run(server_id: int, state: str, reason: str | None) -> int:
    async with async_session_maker() as session:
        server = await session.scalar(
            select(VpnServer).where(VpnServer.id == server_id).with_for_update()
        )
        if (
            server is None
            or server.provider == "private-line-primary"
            or _server_protocol(server) not in ("marzban", "direct_xray")
        ):
            print("STOP: dedicated VPN node not found")
            return 2

        if server.status == VpnServerStatus.disabled:
            print(f"STOP: node {server.id} was manually disabled")
            return 2

        if state == "maintenance":
            server.is_selectable = False
            server.status = VpnServerStatus.maintenance
            server.last_e2e_success_at = None
            server.last_hot_add_success_at = None
            server.last_error = "Planned direct Xray rollout; external acceptance pending"
            await session.commit()
            print(f"MAINTENANCE: node {server.id}; existing credentials preserved")
            return 0

        if state == "failure":
            server.is_selectable = False
            server.status = VpnServerStatus.unreachable
            server.failure_count = max(1, int(server.failure_count or 0) + 1)
            server.last_error = (reason or "real VPN tunnel probe failed")[:500]
            server.last_error_at = datetime.utcnow()
            await session.commit()
            print(
                f"QUARANTINED: node {server.id}; new VPN assignments disabled; "
                "existing credentials preserved"
            )
            return 0

        if state == "hot-add-success":
            server.last_hot_add_success_at = datetime.utcnow()
            await session.commit()
            print(f"HOT-ADD HEALTHY: node {server.id}; fresh-user live provisioning passed")
            return 0

        if state == "success" and _server_protocol(server) != "direct_xray":
            print(
                "STOP: Marzban node cannot be published for paid provisioning; "
                "configure SSH access and run update.sh to migrate and verify direct Xray"
            )
            return 2

        if state == "success":
            server.status = VpnServerStatus.active
            server.is_selectable = True
            server.failure_count = 0
            server.last_error = None
            server.last_error_at = None
            server.last_e2e_success_at = datetime.utcnow()
            await session.commit()
            print(f"HEALTHY: node {server.id}; external VPN tunnel acceptance passed")
            return 0

        print("STOP: invalid probe state")
        return 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", type=int, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--success", action="store_true")
    group.add_argument("--hot-add-success", action="store_true")
    group.add_argument("--failure", action="store_true")
    group.add_argument("--maintenance", action="store_true")
    parser.add_argument("--reason", default="")
    args = parser.parse_args()
    if args.server <= 0:
        parser.error("--server must be positive")
    if args.maintenance:
        state = "maintenance"
    elif args.hot_add_success:
        state = "hot-add-success"
    else:
        state = "success" if args.success else "failure"
    raise SystemExit(asyncio.run(run(args.server, state, args.reason)))
