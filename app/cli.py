import argparse
import asyncio
import json
import os
from dataclasses import asdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from dotenv import load_dotenv

from app.application.baseline_service import BaselineService
from app.application.sync_service import SyncService
from app.infrastructure.db.historical_replay import run_historical_replay
from app.infrastructure.db.seed import seed_configuration
from app.infrastructure.db.uow import Database
from app.infrastructure.zenmoney_mcp.client import McpReadError, open_tool_client
from app.infrastructure.zenmoney_mcp.gateway import McpZenmoneyGateway
from app.infrastructure.zenmoney_mcp.oauth import login


async def telegram_ids() -> list[int]:
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.exceptions import TelegramAPIError
    from aiogram.utils.token import TokenValidationError

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    proxy = os.getenv("TELEGRAM_BOT_PROXY", "").strip() or None
    if not token:
        raise ValueError("Укажите TELEGRAM_BOT_TOKEN в .env")
    try:
        async with Bot(token, session=AiohttpSession(proxy=proxy, timeout=15)) as bot:
            updates = await bot.get_updates(timeout=0)
    except (TelegramAPIError, TokenValidationError, TimeoutError, ValueError):
        raise ValueError(
            "Проверьте токен и сеть. Остановите другие экземпляры бота и webhook."
        ) from None
    return sorted(
        {
            msg.from_user.id
            for update in updates
            if (msg := update.message)
            and msg.chat.type == "private"
            and msg.from_user
            and not msg.from_user.is_bot
            and msg.text == "/start"
        }
    )


async def run(args: argparse.Namespace) -> dict:
    if args.command == "telegram-ids":
        return {"private_start_ids": await telegram_ids()}
    if args.command == "login":
        await asyncio.to_thread(login)
        return {"authorized": True}
    if args.command == "discover":
        async with open_tool_client() as client:
            gateway = McpZenmoneyGateway(client)
            accounts = await gateway.list_accounts()
            categories = await gateway.list_categories()
        return {
            "accounts": len(accounts),
            "active_accounts": sum(not account.is_archived for account in accounts),
            "categories": len(categories),
        }

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise ValueError("Set DATABASE_URL")
    db = Database(database_url)
    try:
        if args.command == "seed":
            return await seed_configuration(db)
        if args.command == "backtest":
            return await run_historical_replay(db, args.start, args.end)
        if args.command == "start-baseline":
            async with asyncio.timeout(210), open_tool_client() as client:
                await SyncService(db, McpZenmoneyGateway(client)).sync(
                    args.current_day, require_full_accounts=True
                )
            return asdict(
                await BaselineService(db).apply(
                    from_tx=args.from_tx,
                    as_of=args.current_day if args.today else args.as_of,
                    today=args.current_day,
                )
            )
        async with open_tool_client() as client:
            service = SyncService(db, McpZenmoneyGateway(client))
            if args.command == "accounts":
                return {"accounts": await service.discover_accounts()}
            if args.command == "backfill":
                result = await service.backfill(args.start, args.end)
            else:
                result = await service.sync(args.end)
        result = asdict(result)
        if isinstance(result.get("categories"), dict):
            result["categories"] = len(result["categories"])
        return result
    finally:
        await db.dispose()


def main() -> None:
    load_dotenv(".env")
    zone = ZoneInfo(os.getenv("ZENMONEY_TIMEZONE", "Europe/Moscow"))
    today = datetime.now(zone).date()
    parser = argparse.ArgumentParser(prog="zenmoney-waterfall")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in (
        "login",
        "telegram-ids",
        "discover",
        "accounts",
        "seed",
        "backfill",
        "sync",
        "backtest",
    ):
        command = commands.add_parser(name)
        if name in {"backfill", "backtest"}:
            command.add_argument(
                "--start", type=date.fromisoformat, default=today - timedelta(days=364)
            )
        if name in {"backfill", "sync", "backtest"}:
            command.add_argument("--end", type=date.fromisoformat, default=today)
    baseline = commands.add_parser("start-baseline", help="Зафиксировать начало бюджета")
    cutoff = baseline.add_mutually_exclusive_group(required=True)
    cutoff.add_argument("--from-tx", type=int, metavar="RAW_TX_ID")
    cutoff.add_argument("--as-of", type=date.fromisoformat, metavar="YYYY-MM-DD")
    cutoff.add_argument("--today", action="store_true", help="Начать с сегодняшнего дня")
    baseline.set_defaults(current_day=today)
    args = parser.parse_args()
    if hasattr(args, "start") and args.start > args.end:
        parser.error("Start must be on or before end")
    if args.command == "start-baseline" and args.from_tx is not None and args.from_tx < 1:
        baseline.error("RAW_TX_ID должен быть положительным числом")
    structlog.configure(processors=[structlog.processors.JSONRenderer()])
    log = structlog.get_logger()
    try:
        result = asyncio.run(run(args))
        if args.command == "accounts":
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            log.info(args.command, **result)
    except (McpReadError, ValueError, TimeoutError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
