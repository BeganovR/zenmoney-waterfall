import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from structlog.testing import capture_logs

from app import worker
from app.application import ai_service
from app.application.sync_service import SyncResult


async def test_slow_enrichment_does_not_delay_next_sync(monkeypatch):
    stop = asyncio.Event()
    started = asyncio.Event()
    cancelled = asyncio.Event()
    polls = 0

    async def sync(db, day):
        nonlocal polls
        polls += 1
        if polls == 2:
            assert started.is_set() and not cancelled.is_set()
            stop.set()
        return SyncResult(0, 0, 0, 0, 0)

    async def enrich(*, limit):
        assert limit == 10
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def close_ai():
        assert cancelled.is_set()

    db = SimpleNamespace(dispose=AsyncMock())
    ai = SimpleNamespace(
        llm=object(),
        classification_timeout=60,
        suggest_pending_batch=AsyncMock(side_effect=enrich),
        aclose=AsyncMock(side_effect=close_ai),
    )

    async def wait_for_sync(stop, zone):
        await asyncio.sleep(0)
        return datetime(2026, 12, 5, 8, 1, tzinfo=zone)

    monkeypatch.setattr(worker, "_wait_for_sync", wait_for_sync)
    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setattr(worker, "is_sync_configured", lambda: True)
    monkeypatch.setattr(worker, "Database", lambda url: db)
    monkeypatch.setattr(worker, "run_sync", sync)
    monkeypatch.setattr(ai_service, "create_ai_service", lambda db: ai)

    await asyncio.wait_for(worker.worker(stop), timeout=4)

    assert polls == 2
    ai.suggest_pending_batch.assert_awaited_once()
    ai.aclose.assert_awaited_once()
    db.dispose.assert_awaited_once()


async def test_worker_uses_the_configured_timezone(monkeypatch):
    stop = asyncio.Event()
    stop.set()
    monkeypatch.setenv("ZENMONEY_TIMEZONE", "Asia/Yekaterinburg")
    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setattr(worker, "is_sync_configured", lambda: True)
    monkeypatch.setattr(worker, "Database", lambda url: SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(
        ai_service,
        "create_ai_service",
        lambda db: SimpleNamespace(llm=object(), aclose=AsyncMock()),
    )

    with capture_logs() as logs:
        await worker.worker(stop)

    assert logs[0]["timezone"] == "Asia/Yekaterinburg"


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2026-12-05T04:12", "2026-12-05T08:01"),
        ("2026-12-05T08:00", "2026-12-05T08:01"),
        ("2026-12-05T08:01", "2026-12-05T08:06"),
        ("2026-12-05T15:24", "2026-12-05T15:26"),
        ("2026-12-05T22:41", "2026-12-05T22:46"),
        ("2026-12-05T23:00", "2026-12-05T23:01"),
        ("2026-12-05T23:01", "2026-12-06T08:01"),
        ("2026-12-05T23:02", "2026-12-06T08:01"),
    ],
)
def test_next_sync_slot(now, expected):
    zone = ZoneInfo("Europe/Moscow")
    instant = datetime.fromisoformat(now).replace(tzinfo=zone)
    assert worker.next_sync_at(instant) == datetime.fromisoformat(expected).replace(tzinfo=zone)
