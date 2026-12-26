import asyncio
import os
import signal
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import structlog
from dotenv import load_dotenv
from sqlalchemy import func, select

from app.application.ports import ZenmoneyGateway
from app.application.sync_service import SyncResult, SyncService
from app.infrastructure.db.models import sync_state
from app.infrastructure.db.uow import Database
from app.infrastructure.zenmoney_mcp.client import open_tool_client
from app.infrastructure.zenmoney_mcp.gateway import McpZenmoneyGateway
from app.infrastructure.zenmoney_mcp.oauth import signed_in

log = structlog.get_logger(__name__)
_FRESH_SYNC_LOCK = 0x5A4D4652
_FRESH_SYNC_TIMEOUT_SECONDS = 12
_FIRST_SYNC = time(8, 1)
_LAST_SYNC = time(23, 1)
_SYNC_STEP = timedelta(minutes=5)
REVIEW_PREDICTIONS_CHANNEL = "waterfall_review_predictions"


class SyncUnavailable(RuntimeError):
    pass


def next_sync_at(now: datetime) -> datetime:
    first = datetime.combine(now.date(), _FIRST_SYNC, now.tzinfo)
    if now < first:
        return first
    last = datetime.combine(now.date(), _LAST_SYNC, now.tzinfo)
    if now >= last:
        return datetime.combine(now.date() + timedelta(days=1), _FIRST_SYNC, now.tzinfo)
    return first + ((now - first) // _SYNC_STEP + 1) * _SYNC_STEP


async def _wait_for_sync(stop: asyncio.Event, zone: ZoneInfo) -> datetime | None:
    now = datetime.now(zone)
    slot = next_sync_at(now)
    delay = (slot.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    log.info("zenmoney_next_poll", scheduled_at=slot.isoformat())
    try:
        await asyncio.wait_for(stop.wait(), delay)
    except TimeoutError:
        return slot
    return None


def is_sync_configured() -> bool:
    transport = os.getenv("ZENMONEY_MCP_TRANSPORT", "http")
    if transport == "http":
        return bool(os.getenv("ZENMONEY_MCP_BEARER_TOKEN")) or signed_in()
    if transport == "stdio":
        return bool(os.getenv("ZENMONEY_MCP_COMMAND"))
    return transport == "codex"


async def run_sync(
    db: Database, end: date, *, gateway: ZenmoneyGateway | None = None
) -> SyncResult:
    if gateway is None and not is_sync_configured():
        raise SyncUnavailable("Zenmoney MCP access is unconfigured")
    started_at = datetime.now(UTC)
    try:
        async with asyncio.timeout(210):
            if gateway is not None:
                return await SyncService(db, gateway).sync(end)
            async with open_tool_client() as client:
                return await SyncService(db, McpZenmoneyGateway(client)).sync(end)
    except Exception:
        try:
            async with asyncio.timeout(5), db.transaction() as repo:
                state = await repo.lock_sync()
                if state["last_sync_at"] is None or state["last_sync_at"] <= started_at:
                    await repo.update(sync_state, sync_state.c.id == 1, last_sync_status="error")
        except Exception as exc:  # noqa: BLE001
            log.warning("sync_status_unavailable", error=type(exc).__name__)
        raise


async def ensure_fresh_sync(db: Database, today: date, max_age_seconds: int = 15) -> bool | None:
    if not is_sync_configured():
        return None
    try:
        async with asyncio.timeout(_FRESH_SYNC_TIMEOUT_SECONDS):
            while True:
                async with db.transaction() as repo:
                    acquired = await repo.session.scalar(
                        select(func.pg_try_advisory_xact_lock(_FRESH_SYNC_LOCK))
                    )
                    if acquired:
                        state = await repo.get(sync_state, id=1)
                        cutoff = datetime.now(UTC) - timedelta(seconds=max_age_seconds)
                        if state is not None:
                            last_sync = state["last_sync_at"]
                            if (
                                state["last_sync_status"] == "error"
                                and state["updated_at"] >= cutoff
                            ):
                                return False
                            if (
                                max_age_seconds > 0
                                and state["last_sync_status"] == "ok"
                                and last_sync is not None
                                and last_sync >= cutoff
                                and last_sync.astimezone(ZoneInfo(state["timezone"])).date()
                                == today
                            ):
                                return True
                        await run_sync(db, today)
                        return True
                await asyncio.sleep(0.2)
    except Exception as exc:  # noqa: BLE001
        log.warning("zenmoney_auto_sync_failed", error=type(exc).__name__)
        return False


async def worker(stop: asyncio.Event) -> None:
    if not is_sync_configured():
        log.info("zenmoney_polling_disabled")
        await stop.wait()
        return

    from app.application.ai_service import create_ai_service

    zone = ZoneInfo(os.getenv("ZENMONEY_TIMEZONE", "Europe/Moscow"))
    db = Database(os.environ["DATABASE_URL"])
    ai = create_ai_service(db)
    log.info("worker_llm_ready", adapter=type(ai.llm).__name__, timezone=zone.key)
    enrichment: asyncio.Task[None] | None = None

    async def enrich_pending() -> None:
        try:
            async with asyncio.timeout(max(300, ai.classification_timeout * 3)):
                enriched = await ai.suggest_pending_batch(limit=10)
                if enriched:
                    async with db.transaction() as repo:
                        await repo.session.execute(
                            select(func.pg_notify(REVIEW_PREDICTIONS_CHANNEL, ""))
                        )
                    log.info("worker_review_predictions_updated", count=enriched)
        except Exception as exc:  # noqa: BLE001
            log.warning("worker_enrichment_failed", error=type(exc).__name__)

    try:
        while not stop.is_set() and (slot := await _wait_for_sync(stop, zone)) is not None:
            try:
                result = await run_sync(db, slot.date())
                log.info("zenmoney_poll", **asdict(result))
                if not stop.is_set() and (enrichment is None or enrichment.done()):
                    enrichment = asyncio.create_task(enrich_pending())
            except Exception as exc:  # noqa: BLE001
                log.warning("worker_cycle_failed", error=type(exc).__name__)
    finally:
        if enrichment is not None:
            enrichment.cancel()
            await asyncio.gather(enrichment, return_exceptions=True)
        try:
            await ai.aclose()
        finally:
            await db.dispose()


async def serve() -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(worker(asyncio.Event()))
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


if __name__ == "__main__":
    load_dotenv(".env")
    asyncio.run(serve())
