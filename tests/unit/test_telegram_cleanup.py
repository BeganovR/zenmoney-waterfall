from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest

from app.interfaces.telegram.reviews import ReviewUI


@pytest.mark.parametrize("queue_day", [None, date(2026, 12, 4)])
async def test_cleanup_never_offers_an_auto_rule_after_confirmation(queue_day):
    client = Mock(finish=AsyncMock(), edit=AsyncMock())
    review = ReviewUI(None, client, cleanup=True)
    review.hide_review_cards = AsyncMock()
    review.pending = AsyncMock(return_value=[])

    await review.finish_review(1, 21, 2598, auto_rule=42, queue_day=queue_day)

    client.finish.assert_awaited_once()
    assert client.finish.await_args.args[:2] == (1, 21)
    assert client.finish.await_args.kwargs["cleanup"] is True
    client.edit.assert_not_awaited()
