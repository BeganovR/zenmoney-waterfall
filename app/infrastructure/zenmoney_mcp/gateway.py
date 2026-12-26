from datetime import date

from app.application.ports import AccountSnapshot, TransactionPage

from .client import McpReadError, ToolClient
from .mapping import account_snapshot, transaction_snapshot


class McpZenmoneyGateway:
    def __init__(self, client: ToolClient):
        self._client = client

    async def list_accounts(self) -> tuple[AccountSnapshot, ...]:
        result = await self._client.read("list_accounts", {})
        if result.get("nextCursor"):
            raise McpReadError("Unexpected account list continuation")
        return tuple(account_snapshot(row) for row in result["data"])

    async def list_categories(self) -> dict[str, dict]:
        result = await self._client.read("list_categories", {})
        if result.get("nextCursor"):
            raise McpReadError("Unexpected category list continuation")
        return {row["id"]: row for row in result["data"]}

    async def list_transactions(
        self, start: date, end: date, cursor: str | None = None
    ) -> TransactionPage:
        if cursor is None:
            arguments = {"from": start.isoformat(), "to": end.isoformat(), "order": "asc"}
        else:
            arguments = {"cursor": cursor}
        result = await self._client.read("list_transactions", {**arguments, "limit": 200})
        references = result.get("references", {})
        return TransactionPage(
            data=tuple(transaction_snapshot(row, references) for row in result["data"]),
            next_cursor=result["nextCursor"],
        )
