import shlex
import sys
from datetime import date

import pytest

from app.domain.classifier import (
    ClassificationPipeline,
    MerchantRule,
    TransactionFacts,
    requires_manual_merchant,
)
from app.infrastructure.zenmoney_mcp.client import McpReadError, _payload, open_tool_client
from app.infrastructure.zenmoney_mcp.gateway import McpZenmoneyGateway
from app.infrastructure.zenmoney_mcp.mapping import account_snapshot, minor, transaction_snapshot


class Connection:
    def __init__(self):
        self.calls = []

    async def read(self, name, arguments):
        self.calls.append((name, arguments))
        return {
            "data": [
                {
                    "id": "tx",
                    "date": "2026-11-28",
                    "expense": {"accountId": "one", "amount": 480.25},
                    "income": {"accountId": "two", "amount": 0},
                    "hold": True,
                    "merchantId": "merchant",
                    "unmapped": {"preserve": True},
                },
            ],
            "references": {"merchants": {"merchant": {"name": "merchant label"}}},
            "nextCursor": None,
        }


@pytest.mark.asyncio
async def test_pages_map_both_transaction_sides_and_preserve_raw_json():
    client = Connection()
    gateway = McpZenmoneyGateway(client)
    first = date(2026, 11, 22)
    last = date(2026, 11, 28)
    result = await gateway.list_transactions(first, last)
    await gateway.list_transactions(first, last, "opaque")
    assert client.calls == [
        ("list_transactions", {"from": str(first), "to": str(last), "order": "asc", "limit": 200}),
        ("list_transactions", {"cursor": "opaque", "limit": 200}),
    ]
    (tx,) = result.data
    assert tx.tx_date == last and tx.tx_timestamp is None
    assert tx.expense_account_id == "one" and tx.expense_minor == 48025
    assert tx.income_account_id == "two" and tx.income_minor == 0
    assert tx.is_hold and tx.payee == "merchant label"
    assert tx.raw["unmapped"] == {"preserve": True}


def test_account_archive_is_independent_of_in_balance():
    snapshot = account_snapshot(
        {
            "id": "opaque",
            "name": "Account",
            "type": "deposit",
            "instrument": "RUB",
            "balance": 6500.50,
            "isArchived": True,
            "isInBalance": True,
            "institution": {"name": "Bank"},
        }
    )
    assert snapshot.is_archived and snapshot.is_in_balance
    assert snapshot.balance_minor == 650050
    assert minor(-300.50) == -30050
    with pytest.raises(ValueError):
        minor("1.001")


@pytest.mark.parametrize(
    "references",
    (
        {"merchants": {"merchant": {"type": "marketplace"}}},
        {
            "categories": {
                "opaque-category-id": {"name": "Покупки", "parentId": "parent-id"},
                "parent-id": {"name": "Маркетплейсы"},
            }
        },
        {"categories": {"tag-id": {"name": "Перевод физлицу"}}},
    ),
)
def test_reference_only_category_or_merchant_metadata_blocks_auto_approval(references):
    source = {
        "id": "tx",
        "date": "2026-11-28",
        "expense": {"accountId": "one", "amount": 32},
        "merchantId": "merchant",
        "originalPayee": "One counterparty",
        "categoryId": "opaque-category-id",
        "tagIds": ["tag-id"],
    }
    tx = transaction_snapshot(source, references)
    assert source == {key: tx.raw[key] for key in source}
    assert tx.category == "opaque-category-id"
    allow_auto = not requires_manual_merchant(source["merchantId"], tx.category, tx.raw)
    rule = MerchantRule(1, "one counterparty", "exact", 1, auto_approve=True)
    facts = TransactionFacts("expense", tx.tx_date, tx.expense_minor, payee=tx.payee)
    assert not ClassificationPipeline().predict(facts, (rule,), allow_auto=allow_auto).auto_approve


def test_tool_errors_do_not_echo_raw_payload():
    with pytest.raises(McpReadError, match="returned an error"):
        _payload({"structuredContent": {"error": {"message": "sensitive"}}}, "list_accounts")


@pytest.mark.asyncio
async def test_sdk_stdio_connects_to_an_mcp_server(monkeypatch):
    server = """
from mcp.server.fastmcp import FastMCP
server = FastMCP("fake-zenmoney")

@server.tool()
def list_accounts() -> dict:
    return {"data": [], "nextCursor": None}

server.run()
"""
    monkeypatch.setenv("ZENMONEY_MCP_TRANSPORT", "stdio")
    monkeypatch.setenv("ZENMONEY_MCP_COMMAND", sys.executable)
    monkeypatch.setenv("ZENMONEY_MCP_ARGS", shlex.join(("-c", server)))
    async with open_tool_client() as client:
        assert await McpZenmoneyGateway(client).list_accounts() == ()
