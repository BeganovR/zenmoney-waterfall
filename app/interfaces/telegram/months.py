from datetime import date

from app.application.month_close_service import MonthCloseService
from app.domain.weekly import DAY, month_end, month_key
from app.interfaces.telegram.audit import LoggedTelegram
from app.interfaces.telegram.formatting import html_heading, money
from app.interfaces.telegram.transport import Button


class MonthCloseUI:
    def __init__(self, db, client: LoggedTelegram, *, cleanup: bool = True) -> None:
        self.service = MonthCloseService(db)
        self.client = client
        self.cleanup = cleanup

    async def show(
        self, chat: int, today: date, month: str | None, *, reminder: str | None = None
    ) -> None:
        if month is None:
            month = month_key(today if today == month_end(today) else today.replace(day=1) - DAY)
        try:
            if month_key(date.fromisoformat(f"{month}-01")) != month:
                raise ValueError
        except ValueError:
            raise ValueError("Укажите месяц в формате ГГГГ-ММ") from None
        preview = await self.service.preview(month, as_of=today)
        result = preview.result
        text = []
        if result.transfers:
            text.append("Переводы в банке")
            for transfer in result.transfers:
                origin = preview.account_titles[transfer.account_from_id]
                destination = preview.account_titles[transfer.account_to_id]
                text.extend((f"{origin} → {destination}", money(transfer.amount_minor)))
        else:
            text.append("Переводы в Накопления не нужны")
        if result.uncovered_daily_minor:
            text.append(
                f"В следующий месяц перейдёт перерасход {money(result.uncovered_daily_minor)}"
            )
        await self.client.send(
            chat,
            html_heading(f"Закрыть месяц · {month}", "\n".join(text)),
            ((Button("✓ Закрыть месяц", f"m:{month}:{preview.fingerprint}"),),),
            kind="text",
            context={
                "flow": "month_close",
                "month": month,
                **({"reminder": reminder} if reminder else {}),
            },
        )

    async def confirm(
        self, chat: int, message_id: int, month: str, digest: str, source, today: date
    ):
        await self.service.close(
            month,
            as_of=today,
            idempotency_key=f"telegram:close_month:{month}",
            expected_fingerprint=digest,
        )
        _, _, details = source["text_content"].partition("\n")
        await self.client.finish(
            chat,
            message_id,
            html_heading(f"✓ Закрыт месяц {month}", details),
            cleanup=self.cleanup,
            kind="text",
            context={"flow": "month_closed", "month": month},
        )
