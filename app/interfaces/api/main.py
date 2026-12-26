import asyncio
import logging
import os
import re
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import date
from pathlib import Path
from time import monotonic
from typing import Annotated

from dotenv import load_dotenv
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi import (
    Path as RoutePath,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from app.application.budget_commands import BudgetCommands, BudgetConflict, BudgetNotFound
from app.application.budget_service import BudgetReadService, today_in
from app.application.transfer_controller import TransferController
from app.infrastructure.db.uow import Database
from app.interfaces.api.auth import WebAppAuth
from app.interfaces.api.schemas import (
    AccountReconciliation,
    BindingsReplace,
    BudgetPeriodMetadata,
    BudgetPlanMetadata,
    DailyCoverage,
    EnvelopePatch,
    ExpensePatch,
    FundCreate,
    GoalCreate,
    GoalPatch,
    NewExpense,
    Reallocation,
    Reimbursement,
    Reschedule,
    RulePatch,
    YearMonth,
)
from app.telegram_config import telegram_allowed_user_ids, telegram_user_names
from app.worker import ensure_fresh_sync

IdempotencyKey = Annotated[
    str | None, Header(pattern=r"^[A-Za-z0-9_.:-]{1,96}$", alias="Idempotency-Key")
]
Identifier = Annotated[int, RoutePath(gt=0, le=9_007_199_254_740_991)]
EventKey = Annotated[str, RoutePath(max_length=100)]
Days = Annotated[int, Query(ge=1, le=90)]
EnvelopeQueryId = Annotated[int, Query(gt=0, le=9_007_199_254_740_991)]


def _auth_from_env() -> WebAppAuth:
    return WebAppAuth(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        allowed_user_ids=telegram_allowed_user_ids(),
        user_names=telegram_user_names(),
        max_age_seconds=int(os.getenv("TELEGRAM_INIT_DATA_MAX_AGE_SECONDS", "3600")),
        environment=os.getenv("APP_ENV", "production").strip().lower(),
        dev_bypass=os.getenv("DEV_AUTH_BYPASS", "").strip().lower() == "true",
    )


_ENTRY_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}
_HASHED_ASSET = re.compile(r"^.+-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")


class MiniAppFiles(StaticFiles):
    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as error:
            first_segment = Path(path).parts[:1]
            if (
                error.status_code != 404
                or Path(path).suffix
                or first_segment in (("api",), ("assets",))
            ):
                raise
            return await super().get_response("index.html", scope)

    def file_response(self, full_path, stat_result, scope, status_code=200):
        path = Path(full_path)
        if path.suffix == ".html" or path.name == "manifest.webmanifest":
            response = FileResponse(
                full_path,
                headers=_ENTRY_CACHE_HEADERS,
                stat_result=stat_result,
                status_code=status_code,
            )
            del response.headers["ETag"]
            del response.headers["Last-Modified"]
            return response
        response = super().file_response(full_path, stat_result, scope, status_code)
        if path.parent.name == "assets" and _HASHED_ASSET.fullmatch(path.name):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def create_app(
    database: Database | None = None,
    *,
    auth: WebAppAuth | None = None,
    today: Callable[[], date] | None = None,
    static_dir: Path | None = None,
    require_budget_version: bool = False,
) -> FastAPI:
    owned_database = database is None
    if owned_database:
        load_dotenv(".env")
        database_url = os.getenv("DATABASE_URL", "")
        if database_url:
            database = Database(database_url)
    credentials = auth or _auth_from_env()
    timezone = os.getenv("ZENMONEY_TIMEZONE", "Europe/Moscow")

    def accounting_today() -> date:
        return today_in(timezone)

    clock = today or accounting_today

    preview = None

    async def warm_preview():
        nonlocal preview
        service = BudgetReadService(database, today=clock)
        while True:
            try:
                started = monotonic()
                cached = preview if preview and started - preview[0] < 120 else None
                result = await service.preview(cached[2] if cached else None)
                if result:
                    key, plan, timeline = result
                    payload = JSONResponse(
                        jsonable_encoder(
                            {"plan": BudgetPlanMetadata.model_validate(plan), "timeline": timeline}
                        )
                    ).body
                    preview = (started, timeline["as_of"], key, payload)
            except (OSError, SQLAlchemyError, ValueError, TypeError, KeyError) as exc:
                logging.getLogger(__name__).warning(
                    "preview_refresh_failed: %s", type(exc).__name__
                )
            await asyncio.sleep(30)

    @asynccontextmanager
    async def lifespan(_app):
        task = asyncio.create_task(warm_preview()) if database is not None else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if owned_database and database is not None:
                await database.dispose()

    application = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    application.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=3)

    def database_required() -> Database:
        if database is None:
            raise HTTPException(status_code=503, detail="База данных недоступна")
        return database

    async def reader() -> BudgetReadService:
        return BudgetReadService(database_required(), today=clock)

    async def commands(request: Request) -> BudgetCommands:
        version = request.headers.get("X-Budget-Version")
        if (
            require_budget_version
            and not version
            and request.method != "GET"
            and request.url.path not in {"/api/goals", "/api/timeline/expenses"}
        ):
            raise BudgetConflict(
                "Открыта старая версия приложения. Закройте его и откройте заново из Telegram."
            )
        return BudgetCommands(database_required(), clock, expected_version=version)

    Authenticated = Annotated[int, Depends(credentials.authorize)]
    Reads = Annotated[BudgetReadService, Depends(reader)]
    Writes = Annotated[BudgetCommands, Depends(commands)]

    @application.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @application.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error):
        return JSONResponse(status_code=422, content={"detail": "Проверьте поля формы"})

    @application.exception_handler(ValueError)
    async def invalid_operation(_request, error):
        if isinstance(error, BudgetNotFound):
            status_code = 404
        elif isinstance(error, BudgetConflict):
            status_code = 409
        else:
            status_code = 422
        return JSONResponse(status_code=status_code, content={"detail": str(error)})

    @application.get("/api/health")
    async def health():
        db = database_required()
        try:
            async with db.transaction() as repo:
                await repo.session.execute(text("SELECT 1"))
        except (OSError, SQLAlchemyError):
            raise HTTPException(status_code=503, detail="База данных недоступна") from None
        return {"status": "ok"}

    @application.get("/api/preview")
    async def fast_preview(_: Authenticated):
        entry = preview
        if not entry or entry[1] != clock().isoformat() or monotonic() - entry[0] > 180:
            return Response(status_code=204)
        return Response(entry[3], media_type="application/json")

    @application.get("/api/timeline")
    async def timeline(_: Authenticated, service: Reads, days: Days = 45):
        return await service.timeline(days)

    @application.post("/api/timeline/events/{event_id}/reschedule")
    async def reschedule(
        event_id: EventKey,
        data: Reschedule,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        return await service.edit_event(
            event_id, scheduled_date=data.date, request_key=idempotency_key
        )

    @application.post("/api/timeline/events/{event_id}/mark-paid")
    async def mark_paid(
        event_id: EventKey,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        return await service.edit_event(event_id, request_key=idempotency_key)

    @application.post("/api/timeline/expenses", status_code=status.HTTP_201_CREATED)
    async def add_expense(
        data: NewExpense,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        key = f"webapp:expense:{idempotency_key}" if idempotency_key else None
        return await service.create_expense(data.name, data.date, data.amount_minor, key=key)

    @application.patch("/api/timeline/expenses/{event_id}")
    async def edit_expense(
        event_id: EventKey,
        data: ExpensePatch,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        return await service.update_expense(
            event_id, data.model_dump(exclude_unset=True), request_key=idempotency_key
        )

    @application.delete("/api/timeline/expenses/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_expense(
        event_id: EventKey,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        await service.delete_expense(event_id, request_key=idempotency_key)
        return Response(status_code=204)

    @application.get("/api/plan", response_model=BudgetPlanMetadata)
    async def plan(_: Authenticated, service: Reads):
        return await service.plan()

    @application.post(
        "/api/plan/accounts/{account_id}/reconcile", response_model=BudgetPlanMetadata
    )
    async def reconcile_account(
        account_id: Identifier,
        data: AccountReconciliation,
        _: Authenticated,
        commands: Writes,
        service: Reads,
        idempotency_key: IdempotencyKey = None,
        request_key: Annotated[
            str | None, Header(pattern=r"^[A-Za-z0-9_.:-]{1,96}$", alias="X-Idempotency-Key")
        ] = None,
    ):
        if idempotency_key and request_key and idempotency_key != request_key:
            raise BudgetConflict("Ключи запроса различаются")
        amount = await commands.reconcile_account_balance(
            account_id, **data.model_dump(), request_key=idempotency_key or request_key
        )
        return {**await service.plan(), "reconciliation_amount_minor": amount}

    @application.get("/api/snapshot", response_model=BudgetPeriodMetadata)
    async def snapshot(_: Authenticated, service: Reads, year_month: YearMonth | None = None):
        return await service.snapshot(year_month)

    @application.post("/api/plan/sync")
    async def sync_plan(_: Authenticated, request: Request):
        db = database_required()
        today = clock()
        opening = request.headers.get("X-Refresh-Mode") == "opening"
        synced = await ensure_fresh_sync(db, today, max_age_seconds=15 if opening else 0)
        if not synced:
            await TransferController(db).verify(today)
        return {"synced": synced is True}

    @application.patch("/api/envelopes/{envelope_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def edit_envelope(
        envelope_id: Identifier,
        data: EnvelopePatch,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        await service.update_envelope(
            envelope_id, data.model_dump(exclude_unset=True), request_key=idempotency_key
        )
        return Response(status_code=204)

    @application.post("/api/funds", status_code=status.HTTP_201_CREATED)
    async def add_fund(
        data: FundCreate, _: Authenticated, service: Writes, idempotency_key: IdempotencyKey = None
    ):
        return {"id": await service.create_fund(data.model_dump(), key=idempotency_key)}

    @application.post("/api/goals", status_code=status.HTTP_201_CREATED)
    async def add_goal(
        data: GoalCreate, _: Authenticated, service: Writes, idempotency_key: IdempotencyKey = None
    ):
        key = f"webapp:goal:{idempotency_key}" if idempotency_key else None
        if require_budget_version and data.from_fund and not service.expected_version:
            raise BudgetConflict("Обновите бюджет перед переносом из фонда")
        return {
            "id": await service.create_goal(
                data.model_dump(exclude={"from_fund"} if not data.from_fund else set()), key=key
            )
        }

    @application.patch("/api/goals/{goal_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def edit_goal(
        goal_id: Identifier,
        data: GoalPatch,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        await service.update_goal(
            goal_id, data.model_dump(exclude_unset=True), request_key=idempotency_key
        )
        return Response(status_code=204)

    @application.delete("/api/goals/{goal_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def remove_goal(
        goal_id: Identifier,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        await service.update_goal(goal_id, {}, cancel=True, request_key=idempotency_key)
        return Response(status_code=204)

    @application.put("/api/accounts/bindings", status_code=status.HTTP_204_NO_CONTENT)
    async def replace_account_bindings(
        data: BindingsReplace,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        await service.replace_bindings(
            [item.model_dump() for item in data.bindings], request_key=idempotency_key
        )
        return Response(status_code=204)

    @application.patch("/api/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def edit_rule(
        rule_id: Identifier,
        data: RulePatch,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        await service.update_rule(
            rule_id, data.model_dump(exclude_unset=True), request_key=idempotency_key
        )
        return Response(status_code=204)

    @application.delete("/api/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_rule(
        rule_id: Identifier,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        await service.update_rule(rule_id, {}, delete=True, request_key=idempotency_key)
        return Response(status_code=204)

    @application.post("/api/reimbursement/settle")
    async def settle(
        data: Reimbursement,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        amount = await service.settle_reimbursement(
            **data.model_dump(), request_key=idempotency_key
        )
        return {"settled_minor": amount}

    @application.get("/api/reallocate/options")
    async def reallocation_options(
        target_envelope_id: EnvelopeQueryId, _: Authenticated, service: Writes
    ):
        return await service.reallocation_options(target_envelope_id)

    @application.post("/api/reallocate/daily")
    async def cover_daily(
        data: DailyCoverage,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        amount = await service.cover_daily(**data.model_dump(), request_key=idempotency_key)
        return {"amount_minor": amount}

    @application.post("/api/reallocate")
    async def reallocate(
        data: Reallocation,
        _: Authenticated,
        service: Writes,
        idempotency_key: IdempotencyKey = None,
    ):
        amount = await service.reallocate(**data.model_dump(), request_key=idempotency_key)
        return {"amount_minor": amount}

    # Keep unknown API paths out of the static mount.
    @application.get("/api/{_route:path}", include_in_schema=False)
    async def missing_api(_route: str):
        raise HTTPException(status_code=404, detail="Маршрут не найден")

    directory = static_dir or Path(os.getenv("FRONTEND_DIST", "frontend/dist"))
    if (directory / "index.html").is_file():
        application.mount("/", MiniAppFiles(directory=directory, html=True), name="frontend")

    return application


app = create_app(require_budget_version=True)
