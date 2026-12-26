import asyncio
import os
import signal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import structlog
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.methods import GetUpdates
from aiogram.types import BotCommand, MenuButtonDefault, MenuButtonWebApp, WebAppInfo
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

from app.application.ai_service import create_ai_service
from app.application.timezone import configured_timezone
from app.infrastructure.db.uow import Database
from app.interfaces.telegram.runtime import COMMANDS, TelegramApplication
from app.interfaces.telegram.transport import AiogramTransport
from app.telegram_config import (
    telegram_allowed_user_ids,
    telegram_user_names,
    versioned_mini_app_url,
)
from app.worker import run_sync

log = structlog.get_logger(__name__)
_UPDATES = [
    "message",
    "edited_message",
    "channel_post",
    "edited_channel_post",
    "business_message",
    "edited_business_message",
    "callback_query",
]


def _enabled(name: str, *, default: str = "true") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


async def register_commands(bot: Bot) -> None:
    try:
        await bot.set_my_commands(
            [BotCommand(command=name, description=text) for name, text in COMMANDS.items()]
        )
    except TelegramAPIError as error:
        log.warning("telegram_command_registration_failed", error_type=type(error).__name__)


async def refresh_mini_app_menu(bot: Bot, url: str, users: frozenset[int]) -> None:
    if not url:
        return
    configured = urlsplit(url)
    default_menu = None
    for chat_id in (None, *sorted(users)):
        try:
            menu = await bot.get_chat_menu_button(chat_id=chat_id)
            inherited = chat_id is not None and isinstance(menu, MenuButtonDefault)
            if chat_id is None:
                default_menu = menu
            elif inherited:
                menu = default_menu
            if not isinstance(menu, MenuButtonWebApp):
                continue
            current = urlsplit(menu.web_app.url)
            if current[:2] != configured[:2] or (current.path or "/") != (configured.path or "/"):
                continue
            updated = versioned_mini_app_url(menu.web_app.url)
            if updated != menu.web_app.url or inherited:
                await bot.set_chat_menu_button(
                    chat_id=chat_id,
                    menu_button=MenuButtonWebApp(text=menu.text, web_app=WebAppInfo(url=updated)),
                )
        except TelegramAPIError as error:
            log.warning("telegram_menu_refresh_failed", error_type=type(error).__name__)


async def poll_updates(bot: Bot, dispatcher: Dispatcher, *, sleep=asyncio.sleep) -> None:
    offset = None
    retry_delay = 1
    ready = False
    failures = 0
    completed = set()
    while True:
        try:
            updates = await bot(GetUpdates(offset=offset, timeout=20, allowed_updates=_UPDATES))
            for update in updates:
                if update.update_id not in completed:
                    try:
                        await dispatcher.feed_update(bot, update)
                    except TelegramRetryAfter:
                        raise
                    except Exception:
                        failures += 1
                        if failures >= 3:
                            for later in updates:
                                if (
                                    later.update_id <= update.update_id
                                    or later.update_id in completed
                                ):
                                    continue
                                try:
                                    await dispatcher.feed_update(bot, later)
                                except TelegramRetryAfter:
                                    raise
                                except Exception as error:  # noqa: BLE001
                                    log.warning(
                                        "telegram_update_deferred", error_type=type(error).__name__
                                    )
                                    continue
                                completed.add(later.update_id)
                        raise
                completed.discard(update.update_id)
                failures = 0
                offset = update.update_id + 1
        except TelegramRetryAfter as error:
            await sleep(max(1, error.retry_after))
        except Exception as error:  # noqa: BLE001
            log.warning("telegram_polling_retry", error_type=type(error).__name__)
            await sleep(retry_delay)
            retry_delay = min(30, retry_delay * 2)
        else:
            retry_delay = 1
            if not ready:
                log.info("telegram_polling_ready")
                ready = True


async def run() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    users = telegram_allowed_user_ids()
    if not (token and users):
        log.info("telegram_polling_disabled", reason="credentials_absent")
        return
    db_url = os.environ["DATABASE_URL"]
    timezone = configured_timezone()
    ZoneInfo(timezone)
    mini_app = os.getenv("TELEGRAM_MINI_APP_URL", "").strip()
    if mini_app and (urlsplit(mini_app).scheme != "https" or not urlsplit(mini_app).hostname):
        raise ValueError("TELEGRAM_MINI_APP_URL must be an HTTPS URL")
    group_seconds = max(0, int(os.getenv("TELEGRAM_INCOME_GROUP_SECONDS", "120")))
    db = Database(db_url)
    assistant = create_ai_service(db)
    log.info("telegram_llm_ready", adapter=type(assistant.llm).__name__)
    stop = asyncio.Event()
    proxy = os.getenv("TELEGRAM_BOT_PROXY", "").strip() or None
    async with Bot(token, session=AiohttpSession(proxy=proxy, timeout=40)) as bot:
        await register_commands(bot)
        await refresh_mini_app_menu(bot, mini_app, users)
        app = TelegramApplication(
            db,
            AiogramTransport(bot),
            allowed_user_ids=users,
            reminder_user_id=int(os.getenv("TELEGRAM_ALLOWED_USER_ID", "").strip() or 0) or None,
            user_names=telegram_user_names(),
            sync=lambda day: run_sync(db, day),
            enrich_after_sync=lambda: assistant.suggest_pending_batch(limit=10),
            assistant=assistant,
            background_answers=True,
            mini_app_url=versioned_mini_app_url(mini_app),
            timezone=timezone,
            cleanup=_enabled("CLEANUP_CONFIRMED_CARDS"),
            group_seconds=group_seconds,
            secrets=(
                token,
                db_url,
                make_url(db_url).password or "",
                os.getenv("LLM_API_KEY", ""),
                os.getenv("ZENMONEY_MCP_BEARER_TOKEN", ""),
            ),
        )
        publisher = asyncio.create_task(app.loop(stop))
        predictions = asyncio.create_task(app.listen_review_predictions())
        polling = asyncio.create_task(poll_updates(bot, app.dispatcher()))
        loop = asyncio.get_running_loop()
        stop_signals = (signal.SIGINT, signal.SIGTERM)

        def request_stop() -> None:
            stop.set()
            polling.cancel()

        for stop_signal in stop_signals:
            loop.add_signal_handler(stop_signal, request_stop)
        try:
            await polling
        except asyncio.CancelledError:
            if not stop.is_set():
                raise
        finally:
            for stop_signal in stop_signals:
                loop.remove_signal_handler(stop_signal)
            stop.set()
            publisher.cancel()
            predictions.cancel()
            await asyncio.gather(publisher, predictions, return_exceptions=True)
            await app.stop_enrichment()
            await assistant.aclose()
            await db.dispose()


def main() -> None:
    load_dotenv(".env")
    try:
        asyncio.run(run())
    except (KeyError, ValueError) as error:
        log.error("telegram_configuration_invalid", error_type=type(error).__name__)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
